import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { noticeAtom } from "../../notice";
import { info, json, renderWithQueries, secondsAgo, serve } from "../../test/server";
import { FakeStreamSocket } from "../../test/terminal";
import { InPanel } from "../../test/view";
import { forgetToken, takeTokenFromUrl } from "../../token";
import { RestoredContext } from "../opening";
import { droppedPaths, quoted, TerminalView } from "./TerminalView";

/** What the fake xterm.js was shown, and the keys it can be given. */
const xterm = vi.hoisted(() => ({
  keys: (_event: KeyboardEvent): boolean => true,
  selection: "",
  selectedAll: false,
  pasted: [] as string[],
  written: [] as string[],
  sizes: [] as string[],
  type: (_data: string) => {},
  disposed: false,
}));

vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    unicode = { activeVersion: "6" };
    options = {};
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
    open() {}
    reset() {
      xterm.written.push("(reset)");
    }
    resize(columns: number, rows: number) {
      xterm.sizes.push(`${columns}x${rows}`);
    }
    write(data: Uint8Array, done: () => void) {
      xterm.written.push(new TextDecoder().decode(data));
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
      return { cols: 100, rows: 30 };
    }
  },
}));
vi.mock("@xterm/addon-webgl", () => ({
  WebglAddon: class {
    onContextLoss() {}
  },
}));
vi.mock("@xterm/addon-unicode11", () => ({ Unicode11Addon: class {} }));
vi.mock("@xterm/addon-clipboard", () => ({ ClipboardAddon: class {} }));
vi.mock("@xterm/addon-web-links", () => ({ WebLinksAddon: class {} }));

const ID = "0199e000-0000-7000-8000-00000000aaaa";
const last = () => FakeStreamSocket.opened.at(-1) as FakeStreamSocket;

function serveTerminal(refusing = false): Request[] {
  const terminal = {
    id: ID,
    name: "api",
    status: "open",
    command: null,
    program: "bash",
    active_at: secondsAgo(1),
  };
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json([terminal]),
    "GET /api/config": () => json({ settings: [] }), // the theme of the system
    [`POST /api/terminals/${ID}/close`]: () => new Response(null, { status: 204 }),
    [`POST /api/terminals/${ID}/kill`]: () => new Response(null, { status: 204 }),
    [`POST /api/terminals/${ID}/restore`]: () =>
      refusing ? json({ error: "tmux is gone" }, 400) : json(terminal),
  });
}

beforeEach(() => {
  FakeStreamSocket.opened = [];
  xterm.written = [];
  xterm.sizes = [];
  xterm.disposed = false;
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
    expect(await screen.findByText("connecting…")).toBeInTheDocument();
    act(() => last().open());
    expect(last().messages).toEqual([{ token: "secret", columns: 100, rows: 30 }]);
    act(() => {
      last().json({ screen: { columns: 100, rows: 30 } });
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

  it("closes an ended Terminal on Ctrl+D", async () => {
    const requests = serveTerminal();
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await screen.findByText("connecting…");
    act(() => last().open());
    act(() => last().json({ ended: { status: 3, signal: null, at: null } }));
    expect(
      await screen.findByText("Its program ended with status 3; Ctrl+D closes it."),
    ).toBeInTheDocument();
    act(() => xterm.type("\x04"));
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/close`))).toBe(true),
    );
  });

  it("says when its Terminal is lost, and restores it to show it", async () => {
    const requests = serveTerminal();
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await screen.findByText("connecting…");
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    expect(await screen.findByText(/This terminal is lost/)).toBeInTheDocument();
    act(() => screen.getByRole("button", { name: "Restore" }).click());
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2)); // shown again
    expect(requests.some((request) => request.url.endsWith(`/${ID}/restore`))).toBe(true);
  });

  it("says why a Restore failed", async () => {
    serveTerminal(true);
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await screen.findByText("connecting…");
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

  it("restores a lost Terminal at once if the saved Layout held its View", async () => {
    const requests = serveTerminal();
    renderWithQueries(
      <RestoredContext value>
        <InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />
      </RestoredContext>,
    );
    await screen.findByText("connecting…");
    act(() => last().open());
    act(() => {
      last().json({ gone: "lost" });
      last().drop(1000);
    });
    await waitFor(() => expect(FakeStreamSocket.opened).toHaveLength(2)); // shown again
    expect(requests.some((request) => request.url.endsWith(`/${ID}/restore`))).toBe(true);
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
  });

  it("closes its Terminal from its bar, then offers to kill it once still open 5 s later", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const requests = serveTerminal(); // which goes on listing it
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    (await screen.findByRole("button", { name: "Close terminal" })).click();
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/close`))).toBe(true),
    );
    act(() => vi.advanceTimersByTime(6_000));
    (await screen.findByRole("button", { name: "Kill" })).click();
    await waitFor(() =>
      expect(requests.some((request) => request.url.endsWith(`/${ID}/kill`))).toBe(true),
    );
    vi.useRealTimers();
  });

  it("gives every key to the program but Ctrl+Shift+W, C and V; Ctrl+Shift+C copies", async () => {
    serveTerminal();
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    renderWithQueries(<InPanel view={TerminalView} kind="terminal" params={{ id: ID }} />);
    await screen.findByText("connecting…");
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
    await screen.findByText("connecting…");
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
    await screen.findByText("connecting…");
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
    expect(quoted("/tmp/it's")).toBe("'/tmp/it'\\''s'");
  });
});
