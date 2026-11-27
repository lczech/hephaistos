// Drives the Desktop (Electron, headless) through the DevTools protocol, started as
// `hephaistos desktop open` starts it for HEPHAISTOS_HOME: runs the steps of a module, as cdp.mjs.
//
// usage: HEPHAISTOS_HOME=<home> .venv/bin/node scripts/gui_check/desktop.mjs <steps.mjs> <outdir>
//   HEPHAISTOS_HOME  a scratch home whose Daemon runs (scripts/scratch_daemon.sh)
//   <steps.mjs>      a module whose default export takes the desktop below
//   <outdir>         where screenshots (<name>.png) and the log go
// It runs the Electron and the hephaistos of the checkout it lies in, outside Claude Code's
// sandbox, which gives Electron no user namespaces.
// The steps get { eval, shot, key, windowKey, inMain, send, sleep, log, electron, start }:
// `windowKey` sends a key as the window receives it, before the page, which `key` (the DevTools
// key events) skips (`before-input-event`); `inMain` evaluates in the main process, with
// `electron` in scope; `start(port)` starts another instance, e.g. to test a second launch.
import { spawn } from "node:child_process";
import { mkdirSync, readdirSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const [stepsFile, out] = process.argv.slice(2);
const home = process.env.HEPHAISTOS_HOME;
if (!stepsFile || !out || !home) {
  console.error("usage: HEPHAISTOS_HOME=<home> desktop.mjs <steps.mjs> <outdir>");
  process.exit(2);
}
const checkout = fileURLToPath(new URL("../..", import.meta.url));
mkdirSync(out, { recursive: true });
const key = readdirSync(join(home, "data"))[0]; // the directory of this Machine
const env = { ...process.env };
delete env.ELECTRON_RUN_AS_NODE; // which VS Code sets, making Electron a plain Node
Object.assign(env, {
  HEPHAISTOS_EXECUTABLE: join(checkout, ".venv/bin/hephaistos"),
  HEPHAISTOS_DESKTOP_PROFILE: join(home, "state", key, "desktop"),
  HEPHAISTOS_TOKEN_FILE: join(home, "data", key, "server.token"),
});
mkdirSync(env.HEPHAISTOS_DESKTOP_PROFILE, { recursive: true });
const electronPath = join(checkout, "gui/node_modules/electron/dist/electron");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const logs = [];

function start(port) {
  const args = [join(checkout, "gui"), "--ozone-platform=headless", "--disable-gpu"];
  if (port) args.push(`--remote-debugging-port=${port}`, `--inspect=${port + 1}`);
  const child = spawn(electronPath, args, { env, stdio: ["ignore", "pipe", "pipe"] });
  const output = [];
  child.stdout.on("data", (d) => output.push(String(d)));
  child.stderr.on("data", (d) => output.push(String(d)));
  child.output = output;
  return child;
}

const port = 9300 + Math.floor(Math.random() * 500);
const electron = start(port);
let page;
for (let i = 0; i < 100 && !page; i++) {
  try {
    const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    page = targets.find((t) => t.type === "page");
  } catch {}
  if (!page) await sleep(200);
}
if (!page) {
  console.error(`error: Electron showed no window; its output:\n${electron.output.join("")}`);
  electron.kill();
  process.exit(1);
}
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => ws.addEventListener("open", r));
let next = 0;
const pending = new Map();
ws.addEventListener("message", ({ data }) => {
  const msg = JSON.parse(data);
  if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg);
    pending.delete(msg.id);
    return;
  }
  if (msg.method === "Runtime.exceptionThrown")
    logs.push(
      `exception: ${msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text}`,
    );
  if (msg.method === "Page.frameNavigated" && !msg.params.frame.parentId)
    logs.push(`navigated: ${msg.params.frame.url.slice(0, 60)}`);
});
const send = (method, params = {}) =>
  new Promise((resolve) => {
    const id = ++next;
    pending.set(id, resolve);
    ws.send(JSON.stringify({ id, method, params }));
  });
await send("Runtime.enable");
await send("Page.enable");

// The main process, through the inspector of Node.
let mainWs;
for (let i = 0; i < 50 && !mainWs; i++) {
  try {
    const [target] = await (await fetch(`http://127.0.0.1:${port + 1}/json/list`)).json();
    mainWs = new WebSocket(target.webSocketDebuggerUrl);
  } catch {
    await sleep(200);
  }
}
await new Promise((r) => mainWs.addEventListener("open", r));
const mainPending = new Map();
mainWs.addEventListener("message", ({ data }) => {
  const msg = JSON.parse(data);
  if (msg.id && mainPending.has(msg.id)) {
    mainPending.get(msg.id)(msg);
    mainPending.delete(msg.id);
  }
});
// The main process is an ES module, where the inspector cannot import: `electron` comes by require.
const inMain = (code) =>
  new Promise((resolve) => {
    const expression = `(() => { const electron = process.mainModule.require("electron"); return ${code}; })()`;
    const id = ++next;
    mainPending.set(id, (msg) =>
      resolve(
        msg.result?.exceptionDetails
          ? JSON.stringify(msg.result.exceptionDetails).slice(0, 300)
          : (msg.result?.result?.value ?? JSON.stringify(msg).slice(0, 300)),
      ),
    );
    mainWs.send(
      JSON.stringify({
        id,
        method: "Runtime.evaluate",
        params: { expression, awaitPromise: true, returnByValue: true },
      }),
    );
  });

const desktop = {
  inMain,
  /** A key as the window receives it, before the page: the keyCode names of Electron, e.g. "R", "=". */
  async windowKey(keyCode, modifiers = []) {
    return inMain(
      `(() => { const [c] = electron.webContents.getAllWebContents(); for (const type of ["keyDown", "keyUp"]) c.sendInputEvent({ type, keyCode: ${JSON.stringify(keyCode)}, modifiers: ${JSON.stringify(modifiers)} }); return "sent"; })()`,
    );
  },
  send,
  sleep,
  electron,
  start,
  log: (line) => logs.push(`step: ${line}`),
  async eval(expression) {
    const r = await send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails)
      return `eval failed: ${r.result.exceptionDetails.exception?.description}`;
    return r.result?.result?.value;
  },
  async shot(name) {
    // A headless window has no size of its own to capture.
    await send("Emulation.setDeviceMetricsOverride", {
      width: 1100,
      height: 650,
      deviceScaleFactor: 1,
      mobile: false,
    });
    const r = await send("Page.captureScreenshot", { format: "png" });
    await send("Emulation.clearDeviceMetricsOverride");
    if (r.result?.data) writeFileSync(`${out}/${name}.png`, Buffer.from(r.result.data, "base64"));
    else logs.push(`shot ${name} failed: ${JSON.stringify(r.error)}`);
  },
  /** A key through the DevTools protocol, to the page. */
  async key(key, { control = false, shift = false } = {}) {
    const modifiers = (control ? 2 : 0) | (shift ? 8 : 0);
    const code = key.length === 1 ? `Key${key.toUpperCase()}` : key;
    for (const type of ["rawKeyDown", "keyUp"]) {
      await send("Input.dispatchKeyEvent", {
        type,
        key,
        code,
        modifiers,
        windowsVirtualKeyCode: key.length === 1 ? key.toUpperCase().charCodeAt(0) : 0,
      });
    }
  },
};
const { default: steps } = await import(pathToFileURL(resolve(stepsFile)).href);
try {
  await steps(desktop);
} catch (error) {
  logs.push(`steps failed: ${error.stack}`);
}
ws.close();
electron.kill();
await sleep(500);
const output = electron.output.join("").split("\n");
logs.push(`electron output:\n${output.filter((l) => !/EGL|gpu|viz|GL/i.test(l)).join("\n")}`);
writeFileSync(`${out}/log.txt`, `${logs.join("\n")}\n`);
console.log(logs.join("\n"));
process.exit(0);
