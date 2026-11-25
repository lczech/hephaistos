import type { IWindowOptions, Terminal } from "@xterm/xterm";
import { describe, expect, it, vi } from "vitest";
import { dropQueries } from "./queries";

type Handler = (argument: never) => boolean;

/** A parser that keeps the handlers registered, by what they are for. */
function parsing() {
  const handlers = new Map<string, Handler>();
  let disposed = 0;
  const register = (kind: string) => (id: object | number, handler: Handler) => {
    handlers.set(`${kind} ${JSON.stringify(id)}`, handler);
    return { dispose: () => void disposed++ };
  };
  const terminal = {
    parser: {
      registerCsiHandler: register("csi"),
      registerDcsHandler: register("dcs"),
      registerOscHandler: register("osc"),
    },
  } as unknown as Terminal;
  const handled = (key: string, argument: unknown) =>
    (handlers.get(key) as ((argument: unknown) => boolean) | undefined)?.(argument);
  return { terminal, handled, disposed: () => disposed, count: () => handlers.size };
}

describe("queries of programs", () => {
  it("are answered by tmux alone: xterm.js drops them, but sets colours and acts", () => {
    const { terminal, handled, disposed, count } = parsing();
    const undo = dropQueries(terminal);
    expect(handled('csi {"final":"c"}', [])).toBe(true); // DA1
    expect(handled('csi {"prefix":">","final":"c"}', [])).toBe(true); // DA2
    expect(handled('csi {"final":"n"}', [6])).toBe(true); // the cursor's position
    expect(handled('dcs {"intermediates":"$","final":"q"}', "m")).toBe(true); // DECRQSS
    expect(handled("osc 11", "?")).toBe(true); // the background asked for
    expect(handled("osc 11", "rgb:1e/20/24")).toBe(false); // set: xterm.js takes it
    expect(handled("osc 4", "1;?")).toBe(true);
    expect(handled("osc 52", "c;?")).toBe(true); // the clipboard, never read
    expect(handled("osc 52", "c;aGk=")).toBe(false); // written, which step 7 decides
    undo.dispose();
    expect(disposed()).toBe(count());
  });
});

describe("queries of programs, with xterm.js itself", () => {
  /** What xterm.js answers to `written`, as typed into the program: nothing, once dropped. */
  async function answers(
    written: string,
    dropping: boolean,
    windowOptions: IWindowOptions = {},
  ): Promise<string> {
    const { Terminal } = await import("@xterm/xterm");
    // jsdom has none; xterm.js asks it of the device's pixel ratio, once opened.
    const media = {
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    };
    vi.stubGlobal("matchMedia", () => media);
    const terminal = new Terminal({ allowProposedApi: true, windowOptions });
    const element = document.createElement("div");
    document.body.append(element);
    terminal.open(element);
    if (dropping) dropQueries(terminal);
    let answered = "";
    terminal.onData((data) => {
      answered += data;
    });
    await new Promise<void>((done) => terminal.write(written, done));
    terminal.dispose();
    element.remove();
    return answered;
  }

  const QUERIES = [
    "\x1b[c", // DA1
    "\x1b[>c", // DA2
    "\x1b[5n", // status
    "\x1b[6n", // the cursor
    "\x1b[?6n",
    "\x1b[4$p", // a mode
    "\x1b[?25$p",
    "\x1bP$qm\x1b\\", // a setting
    "\x1b]11;?\x1b\\", // the background
  ];

  it("are answered by xterm.js alone, so the check below checks something", async () => {
    for (const query of QUERIES) {
      expect(await answers(query, false), JSON.stringify(query)).not.toBe("");
    }
  });

  it("leave window reports to xterm.js, which answers none by default", async () => {
    expect(await answers("\x1b[18t", false, { getWinSizeChars: true })).not.toBe(""); // if allowed
    for (const report of ["\x1b[14t", "\x1b[16t", "\x1b[18t", "\x1b[21t"]) {
      expect(await answers(report, false), JSON.stringify(report)).toBe("");
    }
  });

  it("are answered by tmux alone: xterm.js, dropping them, answers none", async () => {
    for (const query of QUERIES) {
      expect(await answers(query, true), JSON.stringify(query)).toBe("");
    }
  });
});
