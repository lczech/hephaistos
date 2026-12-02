import {
  appendFileSync,
  globSync,
  linkSync,
  readFileSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { playwright } from "@vitest/browser-playwright";
import { configDefaults, defineConfig } from "vitest/config";

// One run at a time in a checkout: two clash, on the cache of the browser tests below, which each
// empties, and they would share the cores of the laptop besides. A second waits for the first,
// whose process ID is in the lock until it ends; the lock of a run that ended without removing
// it, e.g. killed, is taken over.
const LOCK = new URL("node_modules/.vitest-run.lock", import.meta.url);

function running(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM"; // alive, of another user
  }
}

async function oneRunAtATime(): Promise<void> {
  const own = String(process.pid);
  const mine = new URL(`node_modules/.vitest-run.${own}`, import.meta.url);
  let said = false;
  for (;;) {
    // Made whole, then linked in its place: one finding it there finds the ID in it too.
    writeFileSync(mine, own);
    try {
      linkSync(mine, LOCK);
      process.on("exit", () => {
        if (holderOf() === own) unlinkSync(LOCK);
      });
      return;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
    } finally {
      unlinkSync(mine);
    }
    const holder = holderOf();
    if (holder === undefined) continue; // removed meanwhile
    if (holder === own) return; // this config loaded again in the same run
    if (!running(Number(holder))) {
      if (holderOf() === holder) unlinkSync(LOCK);
      continue;
    }
    if (!said) say(`Waiting for the test run ${holder} in this checkout to end…`);
    said = true;
    await sleep(1000);
  }
}

/** Says so on the terminal too, where the output is kept, e.g. by a script until the run
 * fails: else it would wait without saying why. */
function say(message: string): void {
  console.error(message);
  if (process.stderr.isTTY) return;
  try {
    appendFileSync("/dev/tty", `${message}\n`);
  } catch {
    // No terminal, e.g. in CI or an editor.
  }
}

function holderOf(): string | undefined {
  try {
    return readFileSync(LOCK, "utf8");
  } catch {
    return undefined;
  }
}

await oneRunAtATime();

// What a browser shows that a simulated one cannot, e.g. sizes, scrolling and what the diff
// renderer draws: tested in real ones, by Playwright's own builds (`npm run fetch-browsers`,
// which names the system libraries missing, e.g. those for WebKit).
const BROWSER_TESTS = "src/**/*.browser.test.tsx";
const browsers = ["chromium", "firefox", "webkit"] as const;
// Also at a device scale of 1.25, the user's, the tests of layout at device pixels: there, a
// fraction of a pixel apart may show as a line, e.g. between a row stuck and the row below.
const SCALE = 1.25;
const SCALED_TESTS = ["src/components/list/List.browser.test.tsx"];

// Vitest passes a run in which one project finds no tests, as long as others do: the browser
// tests, found by a pattern that no longer matches, would stop guarding without a word.
if (globSync(BROWSER_TESTS, { cwd: fileURLToPath(new URL("web", import.meta.url)) }).length === 0) {
  throw new Error(`The browser tests are gone: no file in gui/web matches ${BROWSER_TESTS}.`);
}
// The seed of a fuzzed run (`src/test/fuzz.ts`), given to the tests of the GUI; none by default.
const fuzz = process.env.TEST_FUZZ_SEED ?? "";

// The GUI with its Vite config: in a simulated browser, and those of its tests that need a real
// one in real ones; the Desktop's main process in Node.
export default defineConfig({
  test: {
    projects: [
      {
        extends: "web/vite.config.ts",
        test: {
          name: "web",
          root: "web",
          environment: "jsdom",
          setupFiles: ["src/test/setup.ts"],
          exclude: [...configDefaults.exclude, BROWSER_TESTS],
          provide: { fuzz },
        },
      },
      {
        extends: "web/vite.config.ts",
        // Its packages bundled anew each run, as in CI: found later, e.g. by a new test, they
        // would reload the page under the tests running. In a cache of its own, as that empties
        // it: a shared one, the other projects' files would be compiled anew too, slowly.
        optimizeDeps: { force: true },
        cacheDir: "../node_modules/.vite/browser",
        test: {
          name: "browser",
          root: "web",
          include: [BROWSER_TESTS],
          setupFiles: ["src/test/setup.ts", "src/test/browser.ts"],
          // After the others, not beside them: sharing the cores, each side's waits time out.
          sequence: { groupOrder: 1 },
          // In browser mode, also the pages open at once, shared by the browsers' instances: by
          // default one per core, so many, each drawing, that their waits time out. As many as
          // there are browsers.
          maxWorkers: browsers.length,
          browser: {
            enabled: true,
            provider: playwright(),
            headless: true,
            // In CI, where a failure seen once may not come again: the page as it failed, in
            // `.vitest/attachments/failure-screenshots/`, which the workflow keeps. Named by the
            // file and the test only, so a test failed in several browsers keeps the last. Not
            // elsewhere, as no one looks at them there.
            screenshotFailures: Boolean(process.env.CI),
            // Also in CI only, a Playwright trace of each failed test: its actions, with snapshots
            // of the page, and its requests. As `<project>-<test>-0-0.trace.zip`, named by the
            // browser and the test, not the file, in `.vitest/attachments/traces/`, beside the
            // files that Playwright records each test into; the workflow keeps only the traces.
            // Recording every test makes the browser tests about a fifth slower.
            trace: {
              mode: process.env.CI ? "retain-on-failure" : "off",
              tracesDir: fileURLToPath(new URL(".vitest/attachments/traces", import.meta.url)),
            },
            viewport: { width: 1280, height: 800 },
            instances: [
              ...browsers.map((browser) => ({ browser, provide: { fuzz } })),
              ...browsers.map((browser) => ({
                browser,
                name: `browser (${browser}, ${SCALE})`,
                include: SCALED_TESTS,
                provider: playwright({ contextOptions: { deviceScaleFactor: SCALE } }),
                provide: { fuzz },
              })),
            ],
          },
        },
      },
      {
        test: { name: "desktop", root: "desktop", environment: "node" },
        // The Desktop imports what `gui/shared/` builds (`tsc -b`); its tests take the source.
        resolve: {
          alias: [{ find: /^(.*)\/shared\/dist\/(.*)\.js$/, replacement: "$1/shared/$2.ts" }],
        },
      },
      // What both the GUI and the Desktop import.
      { test: { name: "shared", root: "shared", environment: "node" } },
    ],
  },
});
