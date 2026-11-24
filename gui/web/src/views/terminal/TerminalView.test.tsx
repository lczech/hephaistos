import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { KEYS } from "../../api/queries";
import { useLook } from "../../look";
import { noticeAtom } from "../../notice";
import { info, json, renderWithQueries, secondsAgo, serve, setting } from "../../test/server";
import { FakeStreamSocket } from "../../test/terminal";
import { expectSettled, InPanel } from "../../test/view";
import { forgetToken, takeTokenFromUrl } from "../../token";
import { droppedPaths, quoted, scrollbackFor, TerminalView } from "./TerminalView";

type Answer = (request: Request) => Response | Promise<Response>;

interface Clipboard {
  writeText(selection: string, text: string): void;
}

/** What the fake xterm.js was shown, and the keys it can be given. */
const xterm = vi.hoisted(() => ({
  options: {} as Record<string, unknown>, // of the last one made
  textarea: null as HTMLTextAreaElement | null, // where its keys go, as in xterm.js
  clipboard: null as Clipboard | null, // what programs write to by OSC 52
  fits: { cols: 100, rows: 30 }, // the size of the Panel, in its cells
  keys: (_event: KeyboardEvent): boolean => true,
  selection: "",
  selectedAll: false,
  pasted: [] as string[],
  written: [] as string[],
  kept: [] as unknown[], // the rows above the screen as each write came
  sizes: [] as string[],
  type: (_data: string) => {},
  disposed: false,
}));

vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    unicode = { activeVersion: "6" };
    options: Record<string, unknown> = {};
    textarea = document.createElement("textarea");
    constructor(options: Record<string, unknown>) {
      Object.assign(this.options, options);
      xterm.options = this.options;
      xterm.textarea = this.textarea;
    }
    parser = {
      registerCsiHandler: () => ({ dispose() {} }),
      registerDcsHandler: () => ({ dispose() {} }),
      registerOscHandler: () => ({ dispose() {} }),
    };
    loadAddon() {}
    attachCustomKeyEventHandler(handler: (event: KeyboardEvent) => boolean) {
      xterm.keys = handler;
    }
    onTitleChange() {
      return { dispose() {} };
    }
    hasSelection() {
      return xterm.selection !== "";
    }
    getSelection() {
      return xterm.selection;
    }
    selectAll() {
      xterm.selectedAll = true;
    }
    paste(text: string) {
      xterm.pasted.push(text);
    }
    open(element: HTMLElement) {
      element.append(this.textarea);
    }
    reset() {
      xterm.written.push("(reset)");
    }
    resize(columns: number, rows: number) {
      xterm.sizes.push(`${columns}x${rows}`);
    }
    write(data: Uint8Array, done: () => void) {
      xterm.written.push(new TextDecoder().decode(data));
      xterm.kept.push(this.options.scrollback);
      done();
    }
    onData(typed: (data: string) => void) {
      xterm.type = typed;
      return { dispose() {} };
    }
    onBinary() {
      return { dispose() {} };
    }
    dispose() {
      xterm.disposed = true;
    }
  },
}));
vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    proposeDimensions() {
      return xterm.fits;
    }
  },
}));
vi.mock("@xterm/addon-webgl", () => ({
  WebglAddon: class {
    onContextLoss() {}
  },
}));
vi.mock("@xterm/addon-unicode11", () => ({ Unicode11Addon: class {} }));
vi.mock("@xterm/addon-clipboard", () => ({
  ClipboardAddon: class {
    constructor(_base64: unknown, provider: Clipboard) {
      xterm.clipboard = provider;
    }
  },
}));
vi.mock("@xterm/addon-web-links", () => ({ WebLinksAddon: class {} }));

const ID = "0199e000-0000-7000-8000-00000000aaaa";
const last = () => FakeStreamSocket.opened.at(-1) as FakeStreamSocket;

/** Until the View connects, which it says, once the settings came. */
async function connecting(): Promise<void> {
  expect(await screen.findByText("connecting…")).toBeInTheDocument();
  await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(1));
}

/** The Server of the Terminal; `settings` are those of the system theme unless given, and
 * `answers` replace those by route. */
function serveTerminal({
  refusing = false,
  settings = () => [],
  answers = {},
}: {
  refusing?: boolean;
  settings?: () => Schemas["SettingJson"][];
  answers?: Record<string, Answer>;
} = {}): Request[] {
  const terminal = {
    id: ID,
    name: "api",
    status: "open",
    command: null,
    program: "bash",
    program_pid: 4242,
    at_prompt: true,
    still_running: [],
    active_at: secondsAgo(1),
  };
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json([terminal]),
    "GET /api/config": () => json({ settings: settings() }),
    [`POST /api/terminals/${ID}/close`]: () => new Response(null, { status: 204 }),
    [`POST /api/terminals/${ID}/kill`]: () => new Response(null, { status: 204 }),
    [`POST /api/terminals/${ID}/restore`]: () =>
      refusing ? json({ error: "tmux is gone" }, 400) : json(terminal),
    ...answers,
  });
}

beforeEach(() => {
  FakeStreamSocket.opened = [];
  xterm.written = [];
  xterm.kept = [];
  xterm.sizes = [];
  xterm.disposed = false;
  xterm.fits = { cols: 100, rows: 30 };
  vi.stubGlobal("WebSocket", FakeStreamSocket);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  takeTokenFromUrl({ hash: "#token=secret", pathname: "/", search: "" } as Location);
});

afterEach(() => forgetToken());

describe("the Terminal View", () => {
  it("shows the stream of its Terminal, at the size of its Panel, and passes keys", async () => {
    serveTerminal();
    const { unmount } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    expect(last().messages).toEqual([{ token: "secret", columns: 100, rows: 30 }]);
    act(() => {
      last().json({ screen: { columns: 100, rows: 30, history: 10_000 } });
      last().bytes("$ ");
      last().bytes("ls\r\n");
    });
    await waitFor(() => expect(xterm.written).toEqual(["(reset)", "$ ", "ls\r\n"]));
    expect(xterm.sizes).toEqual(["100x30"]);
    expect(screen.queryByText("connecting…")).not.toBeInTheDocument();
    act(() => xterm.type("x"));
    expect(new TextDecoder().decode(last().sent.at(-1) as Uint8Array)).toBe("x");
    unmount();
    expect(last().closed).toBe(true); // closing the Panel only detaches
    expect(xterm.disposed).toBe(true);
  });

  it("closes an ended Terminal on Ctrl+D, and its Panel", async () => {
    const requests = serveTerminal();
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    act(() => last().json({ ended: { status: 3, signal: null, at: null } }));
    expect(
      await screen.findByText("Its program ended with status 3; Ctrl+D closes it."),
    ).toBeInTheDocument();
    act(() => xterm.type("\x04"));
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
    expect(requests.some((request) => request.url.endsWith(`/${ID}/close`))).toBe(true);
  });

  it("says so when Ctrl+D could not close it, and keeps its Panel", async () => {
    serveTerminal({
      answers: { [`POST /api/terminals/${ID}/close`]: () => json({ error: "tmux failed" }, 500) },
    });
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    act(() => last().json({ ended: { status: 0, signal: null, at: null } }));
    await screen.findByText(/Ctrl\+D closes it/);
    act(() => xterm.type("\x04"));
    await waitFor(() => expect(noticeAtom.get()).toBe("Could not close it: tmux failed"));
    expect(closed).not.toHaveBeenCalled();
  });

  it("connects at once as the user types or clicks in it while it waits to", async () => {
    serveTerminal();
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    act(() => last().drop());
    await screen.findByText("reconnecting…");
    act(() => xterm.type("x")); // lost, as no stream is open
    expect(FakeStreamSocket.opened).toHaveLength(2);
    act(() => xterm.type("y")); // connecting already: no other
    expect(FakeStreamSocket.opened).toHaveLength(2);
    act(() => last().drop());
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    act(() => {
      box.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    });
    expect(FakeStreamSocket.opened).toHaveLength(3);
    expect(FakeStreamSocket.opened.flatMap((socket) => socket.sent)).toEqual([
      expect.any(String), // the token, by the first one only
    ]);
  });

  it("keeps its Panel when its Terminal goes otherwise", async () => {
    serveTerminal();
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    act(() => {
      last().json({ gone: "closed" });
      last().drop(1000);
    });
    expect(await screen.findByText("This terminal is closed.")).toBeInTheDocument();
    expect(closed).not.toHaveBeenCalled();
  });

  it("says when its Terminal is lost, and restores it to show it, by one stream", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      still_running: [],
    };
    let listed: object = { ...open, status: "lost", active_at: secondsAgo(1) };
    const requests = serveTerminal({
      answers: {
        "GET /api/terminals": () => json([listed]),
        [`POST /api/terminals/${ID}/restore`]: () => {
          listed = { ...open, program_pid: 4242, at_prompt: true, active_at: secondsAgo(0) };
          return json(listed);
        },
      },
    });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    expect(await screen.findByText(/This terminal is lost/)).toBeInTheDocument();
    act(() => screen.getByRole("button", { name: "Restore" }).click());
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2)); // shown again
    expect(requests.some((request) => request.url.endsWith(`/${ID}/restore`))).toBe(true);
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2); // its row open again too: no other
  });

  it("says why a Restore failed", async () => {
    serveTerminal({ refusing: true });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    act(() => {
      screen.getByRole("button", { name: "Restore" }).click();
    });
    await waitFor(() => expect(noticeAtom.get()).toBe("Could not restore it: tmux is gone"));
    expect(await screen.findByRole("button", { name: "Restore" })).toBeInTheDocument(); // again
    expect(FakeStreamSocket.opened).toHaveLength(1);
  });

  it("shows its Terminal again once restored otherwise, as the Terminals say", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      program_pid: 4242,
      at_prompt: true,
      still_running: [],
      active_at: secondsAgo(1),
    };
    let listed: object = open;
    serveTerminal({ answers: { "GET /api/terminals": () => json([listed]) } });
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" }); // before the Terminals say so
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    listed = { ...open, status: "lost", program_pid: null, at_prompt: false };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await expectSettled(); // drawn with it, as a live hint would come a while before the next
    expect(FakeStreamSocket.opened).toHaveLength(1); // still lost
    // Restored from the Terminals View, the CLI or another GUI, which a live hint tells.
    listed = { ...open, program_pid: 4343 };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    expect(screen.queryByText(/This terminal is lost/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
    act(() => last().open());
    act(() => {
      last().json({ screen: { columns: 100, rows: 30, history: 10_000 } });
      last().bytes("$ ");
    });
    await waitFor(() => expect(xterm.written.at(-1)).toBe("$ "));
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2); // one stream, however often it is told
  });

  it("closes its Terminal from its bar, then shows it closing as the Core says, and Kill", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      still_running: [],
    };
    let listed: object | null = {
      ...open,
      program_pid: 4242,
      at_prompt: true,
      active_at: secondsAgo(1),
    };
    const requests = serveTerminal({
      answers: {
        "GET /api/terminals": () => json(listed ? [listed] : []),
        [`POST /api/terminals/${ID}/close`]: () => {
          // python3 ignores SIGHUP: its session went, the Terminal stays, closing.
          listed = { ...open, status: "closing", still_running: [], active_at: secondsAgo(1) };
          return new Response(null, { status: 204 });
        },
        [`POST /api/terminals/${ID}/kill`]: () => {
          listed = null; // nothing of it is left
          return new Response(null, { status: 204 });
        },
      },
    });
    const closed = vi.fn();
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    (await screen.findByRole("button", { name: "Close terminal" })).click();
    act(() => last().json({ gone: "closed" })); // its session ended
    expect(await screen.findByText("closing…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Kill" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Close terminal" })).toBeNull();
    // Once `terminals.kill_after_seconds` passed, the Core names it, which a live hint brings.
    listed = { ...listed, still_running: ["python3"] };
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("python3 is still running")).toBeInTheDocument();
    (await screen.findByRole("button", { name: "Kill" })).click();
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/kill`))).toBe(true),
    );
    await act(() => client.invalidateQueries()); // as the live hint of its row going brings
    expect(await screen.findByText("This terminal is closed.")).toBeInTheDocument();
    expect(screen.queryByText("python3 is still running")).toBeNull();
    expect(closed).not.toHaveBeenCalled(); // its Panel stays, saying what became of it
  });

  it("offers Kill for what is left of it once lost with its tmux server, then says it is closed", async () => {
    const lost = { id: ID, name: "api", status: "lost", command: null, program: "bash" };
    let listed: object | null = {
      ...lost,
      lost_because: "server",
      still_running: ["python3"], // which ignored the SIGHUP of the server
      active_at: secondsAgo(1),
    };
    const requests = serveTerminal({
      answers: {
        "GET /api/terminals": () => json(listed ? [listed] : []),
        [`POST /api/terminals/${ID}/kill`]: () => {
          listed = null; // nothing of it is left
          return new Response(null, { status: 204 });
        },
      },
    });
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    expect(
      await screen.findByText(
        "This terminal is lost: its session went, e.g. with a restart; python3 is still running.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore" })).toBeInTheDocument();
    const kill = await screen.findByRole("button", { name: "Kill" });
    expect(kill).toHaveAttribute(
      "title",
      "python3 is still running after its tmux server ended; kill it",
    );
    expect(screen.queryByRole("button", { name: "Close terminal" })).toBeNull();
    kill.click();
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/kill`))).toBe(true),
    );
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    expect(await screen.findByText("This terminal is closed.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull(); // nothing to restore
    expect(FakeStreamSocket.opened).toHaveLength(1);
  });

  it("closes its Terminal only at its prompt, else asks, as the Core finds it", async () => {
    const running = { error: "vim is running in api", checkout: null };
    const requests = serveTerminal({
      answers: {
        // The list says it is at its prompt; the Core, asked right then, finds vim.
        [`POST /api/terminals/${ID}/close`]: async (request) =>
          (await request.clone().json()).only_at_prompt
            ? json(running, 409)
            : new Response(null, { status: 204 }),
      },
    });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await userEvent.click(await screen.findByRole("button", { name: "Close terminal" }));
    const dialog = await screen.findByRole("alertdialog", { name: "Close api?" });
    expect(dialog).toHaveTextContent("vim is running in api; closing ends it.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Close terminal" }));
    const closes = requests.filter((request) => request.url.endsWith(`/${ID}/close`));
    await waitFor(() => expect(closes).toHaveLength(2));
    const asked = await Promise.all(closes.map(async (request) => request.clone().json()));
    expect(asked).toEqual([{ only_at_prompt: true }, { only_at_prompt: false }]);
  });

  it("asks nothing and offers no kill after a close that failed", async () => {
    const requests = serveTerminal({
      answers: { [`POST /api/terminals/${ID}/close`]: () => json({ error: "tmux is gone" }, 400) },
    });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await userEvent.click(await screen.findByRole("button", { name: "Close terminal" }));
    await waitFor(() => expect(noticeAtom.get()).toBe("Could not close it: tmux is gone"));
    const [close] = requests.filter((request) => request.url.endsWith(`/${ID}/close`));
    expect(await close?.clone().json()).toEqual({ only_at_prompt: true });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("button", { name: "Kill" })).toBeNull();
    expect(screen.getByRole("button", { name: "Close terminal" })).toBeInTheDocument();
  });

  it("lets programs write to the clipboard only while it has focus", async () => {
    serveTerminal();
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    const clipboard = xterm.clipboard as Clipboard;
    const pageFocused = vi.spyOn(document, "hasFocus").mockReturnValue(true);
    clipboard.writeText("c", "unfocused");
    act(() => xterm.textarea?.focus());
    clipboard.writeText("c", "focused");
    clipboard.writeText("p", "the selection clipboard"); // never
    pageFocused.mockReturnValue(false); // e.g. another window has it
    clipboard.writeText("c", "in a page without focus");
    expect(writeText.mock.calls).toEqual([["focused"]]);
    pageFocused.mockRestore();
  });

  it("follows the theme and the font of code as they change", async () => {
    let settings = [setting("gui.code.size", 13)];
    serveTerminal({ settings: () => settings });
    const { container, client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    // What the App shows for the settings once they change, which the View reads from the page.
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    box.style.setProperty("--background", "#1e2024");
    box.style.setProperty("--text", "#d0d0d0");
    box.style.setProperty("--font-mono", "Iosevka");
    box.style.setProperty("--code-size", "15px");
    xterm.fits = { cols: 90, rows: 26 }; // larger cells
    settings = [setting("gui.code.size", 15), setting("gui.theme", "dark")];
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(xterm.options.fontSize).toBe(15));
    expect(xterm.options).toMatchObject({
      fontFamily: "Iosevka",
      theme: { background: "#1e2024", foreground: "#d0d0d0" },
    });
    expect(last().messages).toContainEqual({
      colours: { foreground: "#d0d0d0", background: "#1e2024" },
    });
    expect(last().messages).toContainEqual({ resize: { columns: 90, rows: 26 } });
  });

  it("connects without the settings, keeping the rows above the screen each Screen says", async () => {
    serveTerminal({ answers: { "GET /api/config": () => new Promise<Response>(() => {}) } });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(1));
    act(() => last().open());
    act(() => {
      last().json({ screen: { columns: 100, rows: 30, history: 500 } });
      last().bytes("$ ");
      last().bytes("ls\r\n");
      last().json({ screen: { columns: 100, rows: 30, history: 50 } }); // e.g. after a drop
      last().bytes("$ ");
    });
    await waitFor(() =>
      expect(xterm.written).toEqual(["(reset)", "$ ", "ls\r\n", "(reset)", "$ "]),
    );
    expect(xterm.kept).toEqual([550, 550, 55]); // before its rows came
  });

  it("restores a lost Terminal with the font of code shown now", async () => {
    serveTerminal();
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    box.style.setProperty("--font-mono", "Iosevka");
    box.style.setProperty("--code-size", "15px");
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    const before = xterm.options;
    act(() => screen.getByRole("button", { name: "Restore" }).click());
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    expect(xterm.options).not.toBe(before);
    expect(xterm.options).toMatchObject({ fontFamily: "Iosevka", fontSize: 15 });
  });

  it("takes the font of code the App applies to the page as it changes", async () => {
    let settings = [setting("gui.code.font", "Iosevka")];
    serveTerminal({ settings: () => settings });
    function Looked() {
      useLook();
      return <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />;
    }
    const { client } = renderWithQueries(<Looked />);
    await waitFor(() => expect(xterm.options.fontFamily).toBe("Iosevka"));
    settings = [setting("gui.code.font", "Fira Code")];
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(xterm.options.fontFamily).toBe("Fira Code"));
  });

  it("gives every key to the program but Ctrl+Shift+W, C and V; Ctrl+Shift+C copies", async () => {
    serveTerminal();
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    const key = (key: string, shiftKey = false) =>
      xterm.keys(new KeyboardEvent("keydown", { key, ctrlKey: true, shiftKey }));
    expect([key("w"), key("f"), key("c")]).toEqual([true, true, true]); // to the program
    xterm.selection = "copied text";
    expect([key("W", true), key("V", true), key("C", true)]).toEqual([false, false, false]);
    const cyrillic = new KeyboardEvent("keydown", {
      key: "Ц",
      code: "KeyW",
      ctrlKey: true,
      shiftKey: true,
    });
    expect(xterm.keys(cyrillic)).toBe(false); // by its place, where the letter is not Latin
    expect(writeText).toHaveBeenCalledWith("copied text");
  });

  it("offers copy, paste and select all on a right click", async () => {
    serveTerminal();
    xterm.selection = "";
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    act(() => {
      box.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, clientX: 5, clientY: 5 }));
    });
    const menu = await screen.findByRole("menu", { name: "Terminal" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Paste", "Select all"]);
    act(() => within(menu).getByRole("menuitem", { name: "Select all" }).click());
    expect(xterm.selectedAll).toBe(true);
  });

  it("pastes the paths of files dropped on it, quoted", async () => {
    serveTerminal();
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    const data = {
      getData: () => "file:///home/me/a%20b.txt\r\nfile:///tmp/x",
      types: ["text/uri-list"],
    };
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(drop, "dataTransfer", { value: data });
    act(() => {
      box.dispatchEvent(drop);
    });
    expect(xterm.pasted.at(-1)).toBe("'/home/me/a b.txt' /tmp/x ");
  });
});

describe("files dropped", () => {
  it("are not pasted where their names hold control characters", () => {
    expect(droppedPaths("file:///tmp/a%1B%5B201~%15touch%20x%0Db\nfile:///tmp/ok")).toEqual([
      "/tmp/ok",
    ]);
  });

  it("are their paths, from file:// URIs only, decoded", () => {
    expect(droppedPaths("# a comment\nfile:///a/%C3%A4%20b\r\nhttps://example.org/c\n")).toEqual([
      "/a/ä b",
    ]);
  });

  it("are quoted for a shell where they need it", () => {
    expect(quoted("/home/me/notes.md")).toBe("/home/me/notes.md");
    expect(quoted("/home/me/my notes")).toBe("'/home/me/my notes'");
    expect(quoted("/tmp/o'clock")).toBe("'/tmp/o'\\''clock'");
  });
});

describe("the rows above the screen", () => {
  it("are those of the history of tmux and a tenth more", () => {
    expect(scrollbackFor(500)).toBe(550);
    expect(scrollbackFor(0)).toBe(0);
    expect(scrollbackFor(10_000)).toBe(11_000);
  });
});
