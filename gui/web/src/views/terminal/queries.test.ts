import type { Terminal } from "@xterm/xterm";
import { describe, expect, it } from "vitest";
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
    expect(handled('csi {"final":"t"}', [14])).toBe(true); // a report of the size
    expect(handled('csi {"final":"t"}', [22, 0])).toBe(false); // the title pushed: an action
    expect(handled('csi {"final":"t"}', [8, 24, 80])).toBe(false); // not a report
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
