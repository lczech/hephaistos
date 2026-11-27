// Drives headless Chrome through the DevTools protocol, against a running Server: runs the steps
// of a module, collecting the console, exceptions and log entries of the page.
//
// usage: .venv/bin/node scripts/gui_check/cdp.mjs <url> <steps.mjs> <outdir> [light|dark]
//   <url>        the GUI with its token, e.g. from `HEPHAISTOS_HOME=<home> hephaistos daemon token --url`
//   <steps.mjs>  a module whose default export takes the browser below, e.g. steps_align.mjs
//   <outdir>     where screenshots (<name>-<scheme>.png), the log and Chrome's profile go
//   light|dark   the colour scheme the page is told to prefer (default light)
// WIDTH sets the width of the window (default 1100).
// The steps get { go, eval, shot, sleep, send, url, log }: `send` sends any DevTools command.
// It needs google-chrome, and the Node of the venv, for its WebSocket.
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [url, stepsFile, out, scheme = "light"] = process.argv.slice(2);
if (!url || !stepsFile || !out || !["light", "dark"].includes(scheme)) {
  console.error("usage: cdp.mjs <url> <steps.mjs> <outdir> [light|dark]");
  process.exit(2);
}
mkdirSync(out, { recursive: true });
const port = 9300 + Math.floor(Math.random() * 500);
const chrome = spawn(
  "google-chrome",
  [
    "--headless=new",
    "--no-sandbox",
    "--disable-gpu",
    // A mouse, as headless Chrome otherwise matches `hover: none`.
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4",
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${resolve(out)}/profile-${scheme}`,
    `--window-size=${process.env.WIDTH ?? 1100},600`,
    "about:blank",
  ],
  { env: { ...process.env, HOME: resolve(out) }, stdio: "ignore" },
);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let targets;
for (let i = 0; i < 50 && !targets; i++) {
  try {
    targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  } catch {
    await sleep(200);
  }
}
const page = targets?.find((t) => t.type === "page");
if (!page) {
  console.error("error: Chrome showed no page; is google-chrome installed?");
  chrome.kill();
  process.exit(1);
}
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => ws.addEventListener("open", r));
let next = 0;
const pending = new Map();
const logs = [];
ws.addEventListener("message", ({ data }) => {
  const msg = JSON.parse(data);
  if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg);
    pending.delete(msg.id);
    return;
  }
  if (msg.method === "Runtime.consoleAPICalled")
    logs.push(
      `console.${msg.params.type}: ${msg.params.args.map((a) => a.value ?? a.description).join(" ")}`,
    );
  if (msg.method === "Runtime.exceptionThrown")
    logs.push(
      `exception: ${msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text}`,
    );
  if (msg.method === "Log.entryAdded")
    logs.push(
      `log.${msg.params.entry.level} (${msg.params.entry.source}): ${msg.params.entry.text}`,
    );
});
const send = (method, params = {}) =>
  new Promise((resolve) => {
    const id = ++next;
    pending.set(id, resolve);
    ws.send(JSON.stringify({ id, method, params }));
  });
await send("Runtime.enable");
await send("Log.enable");
await send("Page.enable");
await send("Emulation.setEmulatedMedia", {
  features: [{ name: "prefers-color-scheme", value: scheme }],
});

const browser = {
  /** Navigates; to a URL that differs only after `#`, use `eval("location.reload()")`. */
  async go(target = url) {
    await send("Page.navigate", { url: target });
    await sleep(1500);
  },
  async eval(expression) {
    const r = await send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails)
      logs.push(`eval failed: ${r.result.exceptionDetails.exception?.description}`);
    return r.result?.result?.value;
  },
  async shot(name) {
    const r = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(`${out}/${name}-${scheme}.png`, Buffer.from(r.result.data, "base64"));
  },
  sleep,
  send,
  url,
  log: (line) => logs.push(`step: ${line}`),
};
const { default: steps } = await import(pathToFileURL(resolve(stepsFile)).href);
try {
  await steps(browser);
} catch (error) {
  logs.push(`steps failed: ${error.stack}`);
}
writeFileSync(`${out}/log-${scheme}.txt`, `${logs.join("\n")}\n`);
console.log(logs.join("\n"));
ws.close();
chrome.kill();
process.exit(0);
