import { focusManager, onlineManager, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { KEYS } from "../../api/queries";
import { LookContext, usePageLook } from "../../look";
import { noticeAtom } from "../../notice";
import { info, json, renderWithQueries, secondsAgo, serve, setting } from "../../test/server";
import { FakeStreamSocket } from "../../test/terminal";
import { expectSettled, InPanel } from "../../test/view";
import { forgetToken, takeTokenFromUrl } from "../../token";
import type { Loss, Lost } from "../index";
import {
  droppedPaths,
  quoted,
  scrollbackFor,
  seenThrough,
  TerminalView,
  UnshownTerminalView,
} from "./TerminalView";

type Answer = (request: Request) => Response | Promise<Response>;

interface Clipboard {
  writeText(selection: string, text: string): void;
}

/** What the fake xterm.js was shown, and the keys it can be given. */
const xterm = vi.hoisted(() => ({
  options: {} as Record<string, unknown>, // of the last one made, as they are now
  made: {} as Record<string, unknown>, // what the last one was made with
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

/** What the Core says as it refuses a Restore. */
const STILL_RUNNING =
  "'make' is still running in terminal api; kill it first, or open a new terminal";

/** Options that refuse an undefined value, or a theme holding one: xterm.js would take it as the
 * value of the option. */
function refusingUndefined(): Record<string, unknown> {
  return new Proxy<Record<string, unknown>>(
    {},
    {
      set(options, name, value) {
        const values = name === "theme" ? Object.values(Object(value)) : [value];
        if (values.includes(undefined)) throw new Error(`undefined for ${String(name)}`);
        options[String(name)] = value;
        return true;
      },
    },
  );
}

vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    unicode = { activeVersion: "6" };
    options = refusingUndefined();
    textarea = document.createElement("textarea");
    constructor(options: Record<string, unknown>) {
      xterm.made = { ...options };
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

/** Until the Terminals came, which name its Panel: those as its stream was asked, before it says
 * why it shows nothing, also where the stand-in for the Server answers late (fuzzed). */
async function listedFirst(): Promise<void> {
  await screen.findByRole("heading", { name: "api" });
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
    tpgid: 4242,
    at_prompt: true,
    still_running: [],
    active_at: secondsAgo(1),
  };
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json([terminal]),
    "GET /api/config": () => json({ settings: settings() }),
    [`POST /api/terminals/${ID}/close`]: () => json({ became: "closed" }),
    [`POST /api/terminals/${ID}/kill`]: () => new Response(null, { status: 204 }),
    [`POST /api/terminals/${ID}/restore`]: () =>
      refusing ? json({ error: STILL_RUNNING }, 400) : json(terminal),
    ...answers,
  });
}

/** The colours of `theme.css` that the View reads, which tests do not load; without spaces, as
 * jsdom gives them back so. */
const LIGHT = { background: "#ffffff", text: "#1f1f1f", selection: "rgba(0,0,0,0.3)" };
const DARK = { background: "#1e2024", text: "#d0d0d0", selection: "rgba(255,255,255,0.3)" };
const themed = (selector: string, { background, text, selection }: typeof LIGHT) =>
  `${selector} { --background: ${background}; --text: ${text}; --terminal-selection: ${selection}; }`;
const THEMES = `${themed(":root", LIGHT)}\n${themed(':root[data-theme="dark"]', DARK)}`;

/** The colours of the themes, for this test. */
function showThemes(): void {
  const themes = document.createElement("style");
  themes.textContent = THEMES;
  document.head.append(themes);
  onTestFinished(() => themes.remove());
}

/** The View in the App, which applies the look and gives it to its Views; none if not `shown`. */
function Looked({ shown = true }: { shown?: boolean }) {
  return (
    <LookContext value={usePageLook()}>
      {shown && <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />}
    </LookContext>
  );
}

beforeEach(() => {
  FakeStreamSocket.opened = [];
  xterm.made = {};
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
      last().screen({ columns: 100, rows: 30, history_limit: 10_000 }, "$ ");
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

  it("passes Ctrl+D in an ended Terminal to its stream, then closes its Panel as it says", async () => {
    const requests = serveTerminal();
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() =>
      last().json({
        ended: { exit_status: 3, exit_signal: null, exit_signal_name: null, ended_at: null },
      }),
    );
    expect(
      await screen.findByText("Its program exited with status 3; Ctrl+D closes it."),
    ).toBeInTheDocument();
    act(() => xterm.type("\x04"));
    expect(new TextDecoder().decode(last().sent.at(-1) as Uint8Array)).toBe("\x04");
    expect(closed).not.toHaveBeenCalled(); // the Core closes it, as tmux does when attached
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
    expect(requests.some((request) => request.url.endsWith(`/${ID}/close`))).toBe(false);
  });

  it("shows no bar while its Terminal is open, closing with its Panel", async () => {
    serveTerminal();
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() =>
      last().json({
        ended: { exit_status: 0, exit_signal: null, exit_signal_name: null, ended_at: null },
      }),
    );
    await screen.findByText(/Ctrl\+D closes it/);
    expect(container.querySelector("header")).toBeNull();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("names the signal that ended its program, and says that its last screen went", async () => {
    serveTerminal();
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    act(() => last().open());
    await listedFirst();
    // SIGUSR1 as macOS numbers it, where Linux has SIGPWR: as the Machine of the Terminal names it.
    const killed = { exit_status: null, exit_signal: 30, exit_signal_name: "SIGUSR1" };
    act(() => last().json({ ended: { ...killed, ended_at: null } }));
    expect(
      await screen.findByText("Its program was killed by signal 30 (SIGUSR1); Ctrl+D closes it."),
    ).toBeInTheDocument();
    act(() => {
      last().json({ gone: "ended", gone_because: "server" }); // its tmux server went
      last().drop(1000);
    });
    expect(
      await screen.findByText("Its program ended, and its last screen was lost."),
    ).toBeInTheDocument();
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

  it("closes its Panel once its stream says its Terminal closed, e.g. elsewhere", async () => {
    serveTerminal();
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
    expect(FakeStreamSocket.opened).toHaveLength(1);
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
          listed = { ...open, tpgid: 4242, at_prompt: true, active_at: secondsAgo(0) };
          return json(listed);
        },
      },
    });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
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
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    act(() => {
      screen.getByRole("button", { name: "Restore" }).click();
    });
    await waitFor(() => expect(noticeAtom.get()).toBe(`Could not restore it: ${STILL_RUNNING}`));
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
      tpgid: 4242,
      at_prompt: true,
      still_running: [],
      started_at: secondsAgo(60),
      active_at: secondsAgo(1),
    };
    let listed: object = open;
    serveTerminal({ answers: { "GET /api/terminals": () => json([listed]) } });
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" }); // before the Terminals say so
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    // The Terminals follow: changed, so its stream is asked again, which says the same.
    listed = { ...open, status: "lost", tpgid: null, at_prompt: false };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    // Drawn with it, as a live invalidation would come a while before the next.
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2); // unchanged: not asked again
    // Restored from the Terminals View, the CLI or another GUI, which a live invalidation tells.
    listed = { ...open, tpgid: 4343, started_at: secondsAgo(0) };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(3));
    expect(screen.queryByText(/This terminal is lost/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
    act(() => last().open());
    act(() => {
      last().screen({ columns: 100, rows: 30, history_limit: 10_000 }, "$ ");
    });
    await waitFor(() => expect(xterm.written.at(-1)).toBe("$ "));
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(3); // one stream, however often it is told
  });

  it("shows its Terminal again once open in a new session, though never listed otherwise", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      tpgid: 4242,
      at_prompt: true,
      still_running: [],
      started_at: secondsAgo(60),
      active_at: secondsAgo(1),
    };
    let listed: object = open;
    serveTerminal({ answers: { "GET /api/terminals": () => json([listed]) } });
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" }); // its tmux server went, which the Terminals do not say yet
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    // Listed again as last observed, open in the session that went: still lost.
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(1);
    // Restored meanwhile, e.g. as the GUI opened, before the Terminals said it was lost.
    listed = { ...open, tpgid: 4343, started_at: secondsAgo(0) };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    expect(screen.queryByText(/This terminal is lost/)).toBeNull();
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2);
  });

  it("asks its stream again once the Terminals changed while it was asked", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      tpgid: 4242,
      at_prompt: true,
      still_running: [],
      started_at: secondsAgo(60),
      active_at: secondsAgo(1),
    };
    let listed: object = open;
    serveTerminal({ answers: { "GET /api/terminals": () => json([listed]) } });
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    // Lost as the Server looked, then restored elsewhere, which the Terminals say before the
    // stream does.
    listed = { ...open, tpgid: 4343, started_at: secondsAgo(0) };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await expectSettled();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
      last().drop(1000);
    });
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2); // unchanged since: once
  });

  it("closes its Panel once it ended, though its row went before its stream said so", async () => {
    let listed: object[] = [
      {
        id: ID,
        name: "api",
        status: "ended",
        command: null,
        program: "bash",
        exit_status: null,
        exit_signal: null,
        ending_known: false,
        gone_because: "closed",
        still_running: ["make"],
        active_at: secondsAgo(1),
      },
    ];
    serveTerminal({ answers: { "GET /api/terminals": () => json(listed) } });
    const closed = vi.fn();
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    listed = []; // make ended, and its row went
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await expectSettled();
    act(() => {
      last().json({ gone: "ended", gone_because: "closed" });
      last().drop(1000);
    });
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    act(() => last().open());
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
  });

  it("closes its Terminal over its stream as its Panel closes, at its prompt without asking", async () => {
    const requests = serveTerminal();
    const closed = vi.fn();
    const told: (Loss | null)[] = [];
    renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onClose={closed}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    const loss = told.at(-1);
    expect(loss).toBeTruthy();
    let found: unknown;
    act(() => void loss?.closing().then((answer) => (found = answer)));
    expect(last().messages.at(-1)).toEqual({ close: { only_at_prompt: true } });
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(found).toBe("closed"));
    await expectSettled();
    expect(closed).not.toHaveBeenCalled(); // what holds it closes its Panel, as it asked
    expect(FakeStreamSocket.opened).toHaveLength(1);
    expect(requests.some((request) => request.url.endsWith(`/${ID}/close`))).toBe(false);
  });

  it("keeps its Panel as its close leaves its Terminal closing, until nothing of it is left", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      still_running: [],
      tpgid: 4242,
      at_prompt: true,
      started_at: secondsAgo(60),
      active_at: secondsAgo(1),
    };
    let listed: object | null = open;
    serveTerminal({ answers: { "GET /api/terminals": () => json(listed ? [listed] : []) } });
    const closed = vi.fn();
    const told: (Loss | null)[] = [];
    const { client } = renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onClose={closed}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    let found: unknown;
    act(
      () =>
        void told
          .at(-1)
          ?.closing()
          .then((answer) => (found = answer)),
    );
    // python3 ignores SIGHUP: its session went, the Terminal stays, closing.
    listed = { ...open, status: "closing", tpgid: null, still_running: ["python3"] };
    act(() => {
      last().json({ gone: "closing", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(found).toBe("kept")); // its Panel stays, showing what is left
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals })); // an invalidation
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    act(() => last().open());
    act(() => {
      last().json({ gone: "closing", gone_because: null });
      last().drop(1000);
    });
    expect(await screen.findByText("'python3' is still running")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Kill processes" })).toBeInTheDocument();
    expect(closed).not.toHaveBeenCalled();
    listed = null; // python3 ended: nothing of it is left
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(3));
    act(() => last().open());
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
  });

  it("only detaches as its Panel closes while another client shows its Terminal", async () => {
    serveTerminal();
    const told: (Loss | null)[] = [];
    renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    let found: unknown;
    act(
      () =>
        void told
          .at(-1)
          ?.closing()
          .then((answer) => (found = answer)),
    );
    act(() => {
      last().json({ detached: true });
      last().drop(1000);
    });
    await waitFor(() => expect(found).toBe("closed"));
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(1); // the Terminal stays for the other client
  });

  it("closes by the Server as its Panel closes while the connection goes before the answer", async () => {
    const requests = serveTerminal();
    const told: (Loss | null)[] = [];
    renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    let found: unknown;
    act(
      () =>
        void told
          .at(-1)
          ?.closing()
          .then((answer) => (found = answer)),
    );
    act(() => last().drop());
    await waitFor(() => expect(found).toBe("closed"));
    const [close] = requests.filter((request) => request.url.endsWith(`/${ID}/close`));
    expect(await close?.clone().json()).toEqual({ only_at_prompt: true, only_detached: true });
  });

  describe("closes its Terminal by the Server as its Panel closes while not connected", () => {
    /** What closing its Panel found while it connects, the Server answering the close so; and
     * what each close asked. */
    async function closedWhileConnecting(answer: Answer): Promise<{
      found: "closed" | "kept" | Lost;
      asked: () => Promise<unknown[]>;
    }> {
      const requests = serveTerminal({ answers: { [`POST /api/terminals/${ID}/close`]: answer } });
      const told: (Loss | null)[] = [];
      renderWithQueries(
        <InPanel
          view={TerminalView}
          kind="terminal"
          params={{ id: ID }}
          onLoss={(loss) => told.push(loss)}
        />,
      );
      await connecting();
      await listedFirst();
      const loss = told.at(-1);
      expect(loss).toBeTruthy(); // also while not connected
      const found = await act(async () => (loss as Loss).closing());
      const asked = () =>
        Promise.all(
          requests
            .filter((request) => request.url.endsWith(`/${ID}/close`))
            .map((request) => request.clone().json()),
        );
      return { found, asked };
    }

    it.each([
      ["at its prompt", "closed"],
      ["left to another client that shows it", "attached"],
    ])("%s", async (_, became) => {
      const { found, asked } = await closedWhileConnecting(() => json({ became }));
      expect(found).toBe("closed");
      expect(await asked()).toEqual([{ only_at_prompt: true, only_detached: true }]);
    });

    it("keeping its Panel where it is left closing", async () => {
      const { found } = await closedWhileConnecting(() => json({ became: "closing" }));
      expect(found).toBe("kept"); // it shows what is left, with Kill, once its stream says so
    });

    it("keeping its Panel where the close failed, saying why", async () => {
      const { found } = await closedWhileConnecting(() =>
        json({ error: "tmux is gone", checkout: null }, 503),
      );
      expect(found).toBe("kept");
      expect(noticeAtom.get()).toBe("Could not close it: tmux is gone");
    });

    it("asking where a program runs", async () => {
      const { found, asked } = await closedWhileConnecting(async (request) =>
        (await request.clone().json()).only_at_prompt
          ? json({ error: "'vim' is running in api", checkout: null }, 409)
          : json({ became: "closed" }),
      );
      const lost = found as Lost;
      expect(lost).toMatchObject({ key: ID, label: "api", detail: "'vim' is running in api" });
      expect(await act(() => lost.answer("close"))).toBe(true);
      expect(await asked()).toEqual([
        { only_at_prompt: true, only_detached: true },
        { only_at_prompt: false, only_detached: true },
      ]);
    });

    it("connecting no more meanwhile, so that it is not a client that shows its Terminal", async () => {
      // Set once the close reaches the Server, which a fuzzed run delays after the request.
      let answer: ((response: Response) => void) | null = null;
      serveTerminal({
        answers: {
          [`POST /api/terminals/${ID}/close`]: () =>
            new Promise<Response>((done) => {
              answer = done;
            }),
        },
      });
      const told: (Loss | null)[] = [];
      renderWithQueries(
        <InPanel
          view={TerminalView}
          kind="terminal"
          params={{ id: ID }}
          onLoss={(loss) => told.push(loss)}
        />,
      );
      await connecting();
      await listedFirst();
      const connection = last();
      let found: unknown;
      act(
        () =>
          void told
            .at(-1)
            ?.closing()
            .then((was) => (found = was)),
      );
      await waitFor(() => expect(answer).not.toBeNull());
      // The connection it was opening is dropped before it gave its token, which would have
      // the Server attach a client of it; focus and the network do not connect it again.
      expect(connection.closed).toBe(true);
      act(() => connection.open());
      expect(connection.sent).toEqual([]);
      onTestFinished(() => {
        focusManager.setFocused(undefined);
        onlineManager.setOnline(true);
      });
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
        onlineManager.setOnline(false);
        onlineManager.setOnline(true);
      });
      expect(FakeStreamSocket.opened).toHaveLength(1);
      // Left closing, its Panel stays, and it connects again, to show what is left.
      act(() => answer?.(json({ became: "closing" })));
      await waitFor(() => expect(found).toBe("kept"));
      expect(FakeStreamSocket.opened).toHaveLength(2);
    });

    it("closing its Panel, saying so, where the Daemon cannot be reached", async () => {
      const { found } = await closedWhileConnecting(() => {
        throw new TypeError("Failed to fetch");
      });
      expect(found).toBe("closed");
      expect(noticeAtom.get()).toBe("Could not reach the daemon; terminal api was left running");
    });
  });

  describe("never shown, closes its Terminal by the Server as its Panel closes", () => {
    it("asking where a program runs, and showing its Panel where it is left closing", async () => {
      let program = true;
      const requests = serveTerminal({
        answers: {
          [`POST /api/terminals/${ID}/close`]: async (request) =>
            program && (await request.clone().json()).only_at_prompt
              ? json({ error: "'vim' is running in api", checkout: null }, 409)
              : json({ became: "closing" }),
        },
      });
      const told: (Loss | null)[] = [];
      const show = vi.fn();
      const { client, unmount } = renderWithQueries(
        <UnshownTerminalView params={{ id: ID }} setLoss={(loss) => told.push(loss)} show={show} />,
      );
      await waitFor(() => expect(client.getQueryData(KEYS.terminals)).toBeDefined());
      const loss = told.at(-1) as Loss;
      const lost = (await act(() => loss.closing())) as Lost;
      expect(lost).toMatchObject({ key: ID, label: "api", detail: "'vim' is running in api" });
      expect(await act(() => lost.answer("keep"))).toBe(true); // only its tab closes
      program = false; // vim ended, but python3 ignores SIGHUP
      expect(await act(() => loss.closing())).toBe("kept");
      expect(show).toHaveBeenCalledOnce(); // its View shows what is left, with Kill
      const asked = await Promise.all(
        requests
          .filter((request) => request.url.endsWith(`/${ID}/close`))
          .map((request) => request.clone().json()),
      );
      expect(asked).toEqual([
        { only_at_prompt: true, only_detached: true },
        { only_at_prompt: true, only_detached: true },
      ]);
      expect(FakeStreamSocket.opened).toEqual([]);
      unmount();
      expect(told.at(-1)).toBeNull();
    });
  });

  it("keeps its Panel while it closes elsewhere, with what is left and Kill, until it closed", async () => {
    const open = {
      id: ID,
      name: "api",
      status: "open",
      command: null,
      program: "bash",
      still_running: [],
      tpgid: 4242,
      at_prompt: true,
      started_at: secondsAgo(60),
      active_at: secondsAgo(1),
    };
    // python3 ignores SIGHUP: its session went, the Terminal stays, closing.
    const closing = { ...open, status: "closing", tpgid: null, at_prompt: false };
    let listed: object | null = open;
    serveTerminal({
      answers: {
        "GET /api/terminals": () => json(listed ? [listed] : []),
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
    act(() => last().open());
    await listedFirst();
    listed = closing; // closed elsewhere, e.g. from the Terminals View
    act(() => {
      last().json({ gone: "closing", gone_because: null });
      last().drop(1000);
    });
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals })); // an invalidation
    // Its row changed since its stream was asked: asked again, which says the same.
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    act(() => last().open());
    act(() => {
      last().json({ gone: "closing", gone_because: null });
      last().drop(1000);
    });
    expect(await screen.findByText("closing…")).toBeInTheDocument();
    // Once `terminals.kill_after_seconds` passed, the Core names what is left.
    listed = { ...closing, still_running: ["python3"] };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    expect(await screen.findByText("'python3' is still running")).toBeInTheDocument();
    await expectSettled();
    expect(FakeStreamSocket.opened).toHaveLength(2); // closing still: not asked again
    expect(closed).not.toHaveBeenCalled();
    (await screen.findByRole("button", { name: "Kill processes" })).click();
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(3)); // its row went
    act(() => last().open());
    act(() => {
      last().json({ gone: "closed", gone_because: null });
      last().drop(1000);
    });
    await waitFor(() => expect(closed).toHaveBeenCalledOnce());
  });

  it("keeps its Panel once it ended by itself, saying what is left of it, with Kill", async () => {
    // E.g. its shell exited while a job it started with nohup runs on.
    const listed = {
      id: ID,
      name: "api",
      status: "ended",
      command: null,
      program: "bash",
      exit_status: null,
      exit_signal: null,
      ending_known: false,
      gone_because: "closed",
      still_running: ["make"],
      active_at: secondsAgo(1),
    };
    serveTerminal({ answers: { "GET /api/terminals": () => json([listed]) } });
    const closed = vi.fn();
    renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "ended", gone_because: "closed" });
      last().drop(1000);
    });
    expect(
      await screen.findByText("This terminal ended, its session closed; 'make' is still running."),
    ).toBeInTheDocument();
    const kill = await screen.findByRole("button", { name: "Kill processes" });
    expect(kill).toHaveAttribute(
      "title",
      "'make' is still running after its session closed; kill it",
    );
    expect(screen.queryByRole("button", { name: "Close terminal" })).toBeNull();
    expect(closed).not.toHaveBeenCalled(); // ended, not closed: its Panel stays
  });

  it("offers Kill for what is left of it once lost with its tmux server, keeping Restore", async () => {
    const lost = { id: ID, name: "api", status: "lost", command: null, program: "bash" };
    let listed: object | null = {
      ...lost,
      gone_because: "server",
      still_running: ["python3"], // which ignored the SIGHUP of the server
      active_at: secondsAgo(1),
    };
    const requests = serveTerminal({
      answers: {
        "GET /api/terminals": () => json(listed ? [listed] : []),
        [`POST /api/terminals/${ID}/kill`]: () => {
          listed = { ...listed, still_running: [] }; // nothing of it is left: lost, to restore
          return new Response(null, { status: 204 });
        },
      },
    });
    const closed = vi.fn();
    const { client } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} onClose={closed} />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
      last().drop(1000);
    });
    expect(
      await screen.findByText(
        "This terminal is lost: its tmux session ended, e.g. after a restart; 'python3' is still running.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore" })).toBeInTheDocument();
    const kill = await screen.findByRole("button", { name: "Kill processes" });
    expect(kill).toHaveAttribute(
      "title",
      "'python3' is still running after its tmux server exited; kill it",
    );
    expect(screen.queryByRole("button", { name: "Close terminal" })).toBeNull();
    kill.click();
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/kill`))).toBe(true),
    );
    // What was left went, which a live invalidation tells: lost still, so its stream is not asked
    // again.
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    expect(
      await screen.findByText(
        "This terminal is lost: its tmux session ended, e.g. after a restart.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Kill processes" })).toBeNull();
    expect(screen.getByRole("button", { name: "Restore" })).toBeInTheDocument();
    expect(FakeStreamSocket.opened).toHaveLength(1);
    expect(closed).not.toHaveBeenCalled();
  });

  it("asks before closing where the Core finds a program running, as it closes", async () => {
    serveTerminal();
    const told: (Loss | null)[] = [];
    renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    await listedFirst();
    const socket = last();
    const refused = { refused: { message: "'vim' is running in api", running: true } };
    const asked = async () => {
      let found: unknown;
      act(
        () =>
          void told
            .at(-1)
            ?.closing()
            .then((answer) => (found = answer)),
      );
      act(() => socket.json(refused)); // the Terminal shows again, on the same connection
      await waitFor(() => expect(found).toBeTruthy());
      return found as Lost;
    };
    const lost = await asked();
    expect(lost).toMatchObject({ key: ID, label: "api", detail: "'vim' is running in api" });
    expect(lost.question.title([lost])).toBe("Close api?");
    expect(lost.question.answers.map(({ label }) => label)).toEqual([
      "Close terminal",
      "Keep running",
    ]);
    expect(lost.question.focused).toBe("cancel"); // Enter takes Cancel
    // Keep running closes only its tab: nothing more is sent.
    expect(await lost.answer("keep")).toBe(true);
    expect(socket.messages.at(-1)).toEqual({ close: { only_at_prompt: true } });
    // Close terminal closes it without asking whether at its prompt.
    const again = await asked();
    let closedIt: boolean | undefined;
    act(() => void again.answer("close").then((done) => (closedIt = done)));
    expect(socket.messages.at(-1)).toEqual({ close: { only_at_prompt: false } });
    act(() => socket.json({ gone: "closed", gone_because: null }));
    await waitFor(() => expect(closedIt).toBe(true));
    expect(FakeStreamSocket.opened).toHaveLength(1);
  });

  it("asks nothing and stays after a close refused otherwise, saying why", async () => {
    serveTerminal();
    const told: (Loss | null)[] = [];
    renderWithQueries(
      <InPanel
        view={TerminalView}
        kind="terminal"
        params={{ id: ID }}
        onLoss={(loss) => told.push(loss)}
      />,
    );
    await connecting();
    act(() => last().open());
    let found: unknown;
    act(
      () =>
        void told
          .at(-1)
          ?.closing()
          .then((answer) => (found = answer)),
    );
    act(() => last().json({ refused: { message: "tmux is gone", running: false } }));
    await waitFor(() => expect(found).toBe("kept"));
    expect(noticeAtom.get()).toBe("Could not close it: tmux is gone");
    expect(told.at(-1)).toBeTruthy(); // still live
    expect(screen.queryByRole("button", { name: "Kill processes" })).toBeNull();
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

  it("connects without the settings, keeping the rows above the screen each Screen says", async () => {
    serveTerminal({ answers: { "GET /api/config": () => new Promise<Response>(() => {}) } });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(1));
    act(() => last().open());
    act(() => {
      last().screen({ columns: 100, rows: 30, history_limit: 500 }, "$ ");
      last().bytes("ls\r\n");
      last().screen({ columns: 100, rows: 30, history_limit: 50 }, "$ "); // e.g. after a drop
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
    await listedFirst();
    act(() => {
      last().json({ gone: "lost", gone_because: "server" });
      last().drop(1000);
    });
    await screen.findByText(/This terminal is lost/);
    const before = xterm.options;
    act(() => screen.getByRole("button", { name: "Restore" }).click());
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2));
    expect(xterm.options).not.toBe(before);
    expect(xterm.options).toMatchObject({ fontFamily: "Iosevka", fontSize: 15 });
  });

  it("takes the font and theme the App applies as they change, in the same commit", async () => {
    const frames = vi.fn(() => 0); // never run: nothing waits for one
    vi.stubGlobal("requestAnimationFrame", frames);
    showThemes();
    let settings = [setting("gui.code.font", "Iosevka"), setting("gui.code.size", 13)];
    serveTerminal({ settings: () => settings });
    const { client } = renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() =>
      expect(xterm.options).toMatchObject({ fontFamily: "Iosevka", fontSize: 13 }),
    );
    act(() => last().open());
    const options = xterm.options;
    xterm.fits = { cols: 90, rows: 26 }; // larger cells
    settings = [
      setting("gui.code.font", "Fira Code"),
      setting("gui.code.size", 15),
      setting("gui.theme", "dark"),
    ];
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(options.fontFamily).toBe("Fira Code")); // as TanStack tells
    // As the App applied them, all at once: none read from the page before it did.
    expect(options).toMatchObject({
      fontSize: 15,
      theme: { background: DARK.background, foreground: DARK.text },
    });
    expect(xterm.options).toBe(options); // the same xterm.js
    expect(last().messages).toContainEqual({
      colours: { foreground: DARK.text, background: DARK.background },
    });
    expect(last().messages).toContainEqual({ resize: { columns: 90, rows: 26 } });
    expect(frames).not.toHaveBeenCalled();
  });

  it("takes [gui.terminal] as it is made and as it changes, the rest left to xterm.js", async () => {
    showThemes();
    const palette = Array.from({ length: 16 }, (_, n) => `#0000${n.toString(16).padStart(2, "0")}`);
    const looks = (changed: ReturnType<typeof setting>[] = []) => [
      setting("gui.code.font", "Iosevka"),
      setting("gui.code.size", 13),
      setting("gui.terminal.size", 0),
      setting("gui.terminal.font", "auto"),
      setting("gui.terminal.font_weight", 500),
      setting("gui.terminal.line_height", 1.2),
      setting("gui.terminal.cursor", "bar"),
      setting("gui.terminal.cursor_blink", true),
      setting("gui.terminal.palette_light", palette.join(" ")),
      setting("gui.terminal.palette_dark", "auto"),
      setting("gui.terminal.foreground_light", "auto"),
      setting("gui.terminal.foreground_dark", "#00ff00"),
      setting("gui.terminal.selection_light", "#abcdef"),
      setting("gui.terminal.selection_dark", "auto"),
      setting("gui.terminal.bold_is_bright", false),
      setting("gui.terminal.minimum_contrast", 4.5),
      ...changed,
    ];
    let settings = looks();
    serveTerminal({ settings: () => settings });
    const { client } = renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() => expect(xterm.options).toMatchObject({ fontWeight: 500 }));
    expect(xterm.options).toMatchObject({
      fontFamily: "Iosevka", // as code
      fontSize: 13,
      lineHeight: 1.2,
      cursorStyle: "bar",
      cursorBlink: true,
      drawBoldTextInBrightColors: false,
      minimumContrastRatio: 4.5,
      theme: {
        black: palette[0],
        brightWhite: palette[15],
        foreground: LIGHT.text, // of the theme
        cursor: LIGHT.text,
        selectionBackground: "#abcdef",
      },
    });
    expect(xterm.options).not.toHaveProperty("letterSpacing"); // not known: that of xterm.js
    act(() => last().open());
    const options = xterm.options;
    settings = looks([
      setting("gui.terminal.size", 16),
      setting("gui.terminal.font", "Fira Code"),
      setting("gui.theme", "dark"),
    ]);
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(options.fontFamily).toBe("Fira Code"));
    expect(xterm.options).toBe(options); // the same xterm.js
    expect(options).toMatchObject({
      fontSize: 16,
      theme: {
        black: palette[0], // as in light mode
        foreground: "#00ff00",
        background: DARK.background,
        cursor: "#00ff00", // as the text
        cursorAccent: DARK.background,
        selectionBackground: DARK.selection, // of the theme, as selection_dark is auto
      },
    });
    expect(last().messages).toContainEqual({
      colours: { foreground: "#00ff00", background: DARK.background },
    });
  });

  it("keeps its look as other settings change, e.g. gui.diff.context", async () => {
    showThemes();
    const looks = (context: number) => [
      setting("gui.terminal.cursor", "bar"),
      setting("gui.terminal.foreground_light", "#00ff00"),
      setting("gui.diff.context", context),
    ];
    let settings = looks(3);
    serveTerminal({ settings: () => settings });
    const { client } = renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() => expect(xterm.options).toMatchObject({ cursorStyle: "bar" }));
    act(() => last().open());
    const theme = xterm.options.theme;
    const colours = () =>
      last().messages.filter((message) => Object.hasOwn(Object(message), "colours"));
    const given = colours().length;
    settings = looks(5);
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    const config = () => client.getQueryData<Schemas["ConfigJson"]>(KEYS.config);
    await waitFor(() => expect(config()?.settings.at(-1)?.applied).toBe(5));
    expect(xterm.options.theme).toBe(theme); // not set again: xterm.js would refresh it all
    expect(colours()).toHaveLength(given); // nor given to tmux again
  });

  it("is made with [gui.terminal] already known, e.g. opened after the GUI", async () => {
    serveTerminal({ settings: () => [setting("gui.terminal.font_weight", 300)] });
    const { client, rerender } = renderWithQueries(<Looked shown={false} />);
    await waitFor(() => expect(client.getQueryData(KEYS.config)).toBeDefined());
    rerender(
      <QueryClientProvider client={client}>
        <Looked />
      </QueryClientProvider>,
    );
    await connecting();
    expect(xterm.made).toMatchObject({ fontWeight: 300 }); // not only once it restyled
  });

  it("takes each palette in its theme, and the background set for tmux too", async () => {
    showThemes();
    const palette = (blue: number) =>
      Array.from({ length: 16 }, (_, n) => `#${n.toString(16).padStart(2, "0")}00${blue}`);
    const looks = (theme: string) => [
      setting("gui.theme", theme),
      setting("gui.terminal.palette_light", palette(11).join(" ")),
      setting("gui.terminal.palette_dark", palette(22).join(" ")),
      setting("gui.terminal.background_dark", "#101010"),
    ];
    let settings = looks("light");
    serveTerminal({ settings: () => settings });
    const { client } = renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() => expect(xterm.options.theme).toMatchObject({ black: palette(11)[0] }));
    expect(xterm.options.theme).toMatchObject({
      brightWhite: palette(11)[15],
      background: LIGHT.background, // of the theme: only background_dark is set
    });
    act(() => last().open());
    settings = looks("dark");
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(xterm.options.theme).toMatchObject({ black: palette(22)[0] }));
    expect(xterm.options.theme).toMatchObject({
      brightWhite: palette(22)[15],
      background: "#101010",
      cursorAccent: "#101010", // the cursor shows the text under it in the background colour
    });
    expect(last().messages).toContainEqual({
      colours: { foreground: DARK.text, background: "#101010" },
    });
  });

  it("takes the colour of the theme again once a colour set is auto again", async () => {
    showThemes();
    const looks = (foreground: string) => [
      setting("gui.theme", "dark"),
      setting("gui.terminal.foreground_dark", foreground),
    ];
    let settings = looks("#00ff00");
    serveTerminal({ settings: () => settings });
    const { client } = renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() => expect(xterm.options.theme).toMatchObject({ foreground: "#00ff00" }));
    act(() => last().open());
    settings = looks("auto");
    await act(() => client.invalidateQueries({ queryKey: KEYS.config }));
    await waitFor(() => expect(xterm.options.theme).toMatchObject({ foreground: DARK.text }));
    expect(xterm.options.theme).toMatchObject({ cursor: DARK.text });
    expect(last().messages).toContainEqual({
      colours: { foreground: DARK.text, background: DARK.background },
    });
  });

  it("gives xterm.js the weights, spacing and bright bold set, and leaves out the invalid", async () => {
    showThemes();
    const fifteen = Array.from({ length: 15 }, () => "#123456").join(" ");
    serveTerminal({
      settings: () => [
        setting("gui.terminal.font_weight_bold", 800),
        setting("gui.terminal.letter_spacing", 2),
        setting("gui.terminal.bold_is_bright", true),
        // Never sent by a Server, which checks them: left to xterm.js, without failing.
        setting("gui.terminal.cursor", "beam"),
        setting("gui.terminal.palette_light", fifteen),
      ],
    });
    renderWithQueries(<Looked />);
    await connecting();
    await waitFor(() => expect(xterm.options).toMatchObject({ fontWeightBold: 800 }));
    expect(xterm.options).toMatchObject({ letterSpacing: 2, drawBoldTextInBrightColors: true });
    expect(xterm.options).not.toHaveProperty("cursorStyle");
    expect(xterm.options.theme).not.toHaveProperty("black");
    expect(xterm.options.theme).toMatchObject({ foreground: LIGHT.text });
  });

  it("follows the theme of the system as it switches", async () => {
    const listeners = new Set<() => void>();
    const system = {
      matches: false,
      addEventListener: (_: string, listener: () => void) => listeners.add(listener),
      removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
    };
    vi.stubGlobal("matchMedia", () => system);
    showThemes();
    serveTerminal({ settings: () => [setting("gui.theme", "system")] });
    renderWithQueries(<Looked />);
    await connecting();
    act(() => last().open());
    expect(xterm.options.theme).toMatchObject({ background: LIGHT.background });
    act(() => {
      system.matches = true; // dark now
      for (const listener of listeners) listener();
    });
    expect(xterm.options.theme).toMatchObject({
      background: DARK.background,
      foreground: DARK.text,
    });
    expect(last().messages).toContainEqual({
      colours: { foreground: DARK.text, background: DARK.background },
    });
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

  it("pastes the paths of files dropped without URIs in the Desktop, not in a browser", async () => {
    serveTerminal();
    const { container } = renderWithQueries(
      <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />,
    );
    await connecting();
    const box = container.querySelector("[class*=terminal]") as HTMLElement;
    const dropFiles = () => {
      const data = { getData: () => "", types: ["Files"], files: [new File([], "a b.txt")] };
      const drop = new Event("drop", { bubbles: true, cancelable: true });
      Object.defineProperty(drop, "dataTransfer", { value: data });
      act(() => {
        box.dispatchEvent(drop);
      });
    };
    window.hephaistosDesktop = { pathForFile: (file) => `/home/me/${file.name}` };
    try {
      dropFiles();
    } finally {
      delete window.hephaistosDesktop;
    }
    expect(xterm.pasted.at(-1)).toBe("'/home/me/a b.txt' ");
    const pasted = xterm.pasted.length;
    dropFiles();
    expect(xterm.pasted).toHaveLength(pasted);
    expect(noticeAtom.get()).toBe(
      "The paths of the dropped files are not available here, or contain control characters",
    );
  });
});

describe("files dropped", () => {
  /** What a drop carries: its `text/uri-list`, and its files, by name. */
  const carrying = (uriList: string, names: string[] = []) => ({
    getData: (type: string) => (type === "text/uri-list" ? uriList : ""),
    files: names.map((name) => new File([], name)) as unknown as FileList,
  });
  /** The Desktop, which knows the paths of files in /home/me, by their names. */
  const inDesktop = { pathForFile: (file: File) => (file.name ? `/home/me/${file.name}` : "") };

  it("are not pasted where their names hold control characters", () => {
    const uris = carrying("file:///tmp/a%1B%5B201~%15touch%20x%0Db\nfile:///tmp/ok");
    expect(droppedPaths(uris, undefined)).toEqual(["/tmp/ok"]);
    expect(droppedPaths(carrying("", ["a\u001b[201~b", "ok"]), inDesktop)).toEqual(["/home/me/ok"]);
  });

  it("are their paths, from file:// URIs only, decoded", () => {
    const uris = carrying("# a comment\nfile:///a/%C3%A4%20b\r\nhttps://example.org/c\n", ["b"]);
    expect(droppedPaths(uris, undefined)).toEqual(["/a/ä b"]);
    expect(droppedPaths(uris, inDesktop)).toEqual(["/a/ä b"]);
  });

  it("skip a malformed URI, keeping the others; with none usable, are the files", () => {
    expect(droppedPaths(carrying("file:///tmp/%ZZ\nfile:///tmp/ok"), undefined)).toEqual([
      "/tmp/ok",
    ]);
    expect(droppedPaths(carrying("file:///tmp/%ZZ", ["b"]), inDesktop)).toEqual(["/home/me/b"]);
    expect(droppedPaths(carrying("file:///tmp/%ZZ", ["b"]), undefined)).toEqual([]);
  });

  it("are, without URIs, the paths of the files the Desktop knows; a browser knows none", () => {
    const files = carrying("", ["a b.txt", ""]); // the second made by a page, on no disk
    expect(droppedPaths(files, inDesktop)).toEqual(["/home/me/a b.txt"]);
    expect(droppedPaths(files, undefined)).toEqual([]);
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

describe("a colour seen through, for the thumb of the scrollbar", () => {
  it("is its colour with the share as alpha, as xterm.js takes it", () => {
    expect(seenThrough("#3B3B3B", "25%")).toBe("#3b3b3b40");
    expect(seenThrough("#ffffff", "0%")).toBe("#ffffff00");
    expect(seenThrough("#ffffff", "100%")).toBe("#ffffffff");
    expect(seenThrough("#000000", "15%")).toBe("#00000026");
  });

  it("is none for another colour or share, xterm.js keeping its own", () => {
    expect(seenThrough("white", "25%")).toBeUndefined();
    expect(seenThrough("#fff", "25%")).toBeUndefined();
    expect(seenThrough("#ffffff", "")).toBeUndefined();
    expect(seenThrough("#ffffff", "0.25")).toBeUndefined();
    expect(seenThrough("#ffffff", "150%")).toBeUndefined();
  });
});
