import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { server, userEvent } from "vitest/browser"; // real keys, as xterm.js takes them
import { KEYS, QUERY_DEFAULTS } from "../../api/queries";
import { Workbench } from "../../layout/Workbench";
import { saveGrid } from "../../test/layout";
import { daemon, info, json, secondsAgo, serve } from "../../test/server";
import { FakeStreamSocket } from "../../test/terminal";

// The right-click menu of a Terminal View, as a browser lays it out from its Panel, which dockview
// draws in an overlay of its own (`.dv-render-overlay`): with `transform`, `will-change` and
// `contain`, each of which makes it the containing block of what is fixed in it, not the page.
// The menu is drawn over the page, by React Aria, at the point in the viewport.

const ID = "0199e000-0000-7000-8000-00000000aaaa";

const TERMINAL = {
  id: ID,
  name: "api",
  status: "open",
  directory: "/home/me",
  current_directory: "/home/me",
  command: null,
  program: "bash",
  tpgid: 4242,
  at_prompt: true,
  still_running: [] as string[],
  started_at: secondsAgo(60),
  active_at: secondsAgo(1),
};

/** Answers as the Server would, listing `listed()`. */
function serveListing(listed: () => object): void {
  serve({
    "GET /api/daemon": () => json(daemon()),
    "GET /api/config": () => json({ settings: [] }),
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json([listed()]),
    [`POST /api/terminals/${ID}/restore`]: () => json(listed()), // as the GUI opens its Layout
  });
}

beforeEach(() => {
  vi.stubGlobal("WebSocket", FakeStreamSocket);
  serveListing(() => TERMINAL);
});

afterEach(() => {
  vi.unstubAllGlobals();
  FakeStreamSocket.opened = [];
});

/** A Terminal View in the right of two Groups side by side, so that its Panel is far from the
 * corner of the page. */
async function renderTerminalRight(client = new QueryClient(QUERY_DEFAULTS)): Promise<HTMLElement> {
  saveGrid([{ tabs: ["other"] }, { tabs: ["terminal"] }], "HORIZONTAL");
  const saved = JSON.parse(localStorage.getItem("hephaistos.layout") ?? "{}");
  saved.dock.panels.terminal.params.params = { id: ID };
  localStorage.setItem("hephaistos.layout", JSON.stringify(saved));
  render(
    <QueryClientProvider client={client}>
      <div style={{ width: 1200, height: 600, marginTop: 40 }}>
        <Workbench />
      </div>
    </QueryClientProvider>,
  );
  // Its note, above it, drawn; a Terminal View has no bar.
  const view = (await screen.findByText("connecting…")).closest("section") as HTMLElement;
  // Shown: dockview hides the overlay of a Panel until it places it, in an animation frame,
  // which a busy browser may draw long after the elements of the View are made: WebKit on two
  // cores, about a second after.
  await waitFor(() => expect(view).toBeVisible(), { timeout: 10_000 });
  return view;
}

describe("the right-click menu of a Terminal View", () => {
  it("opens where clicked, its corner at the point", async () => {
    const view = await renderTerminalRight();
    const box = view.querySelector<HTMLElement>("[class*=terminal]") as HTMLElement;
    const area = box.getBoundingClientRect();
    expect(area.left).toBeGreaterThan(300); // far from the corner of the page
    const [x, y] = [Math.round(area.left + 120), Math.round(area.top + 80)];
    box.dispatchEvent(
      new MouseEvent("contextmenu", { bubbles: true, cancelable: true, clientX: x, clientY: y }),
    );
    const menu = await screen.findByRole("menu", { name: "Terminal" });
    const placed = menu.getBoundingClientRect();
    // At the point itself, as React Aria places a context menu, but for the border of the popover.
    expect(Math.abs(placed.left - x)).toBeLessThanOrEqual(2);
    expect(Math.abs(placed.top - y)).toBeLessThanOrEqual(2);
  });

  // Chromium makes a menu of a key pressed by Playwright; the others do not.
  it.runIf(server.browser === "chromium")(
    "opens by the menu key on its first item; Shift+F10 goes to the program",
    async () => {
      const view = await renderTerminalRight();
      const socket = FakeStreamSocket.opened.at(-1) as FakeStreamSocket;
      act(() => socket.open());
      (view.querySelector("textarea") as HTMLTextAreaElement).focus(); // where xterm.js takes keys
      await userEvent.keyboard("{Shift>}{F10}{/Shift}");
      const keys = () => socket.sent.filter((sent) => typeof sent !== "string");
      const typed = () => keys().map((sent) => new TextDecoder().decode(sent));
      await waitFor(() => expect(typed()).toEqual(["\x1b[21;2~"])); // as xterm.js gives it
      expect(screen.queryByRole("menu")).toBeNull();
      await userEvent.keyboard("{ContextMenu}");
      const menu = await screen.findByRole("menu", { name: "Terminal" });
      expect(within(menu).getAllByRole("menuitem")[0]).toHaveFocus();
      expect(keys()).toHaveLength(1);
    },
  );
});

describe("the note of a Terminal View", () => {
  it("stays one line, as high with Kill processes as without, cut short where too long", async () => {
    // python3 and others ignore SIGHUP: its session went, the Terminal stays, closing.
    let listed = { ...TERMINAL, status: "closing", tpgid: null, at_prompt: false };
    serveListing(() => listed);
    const client = new QueryClient(QUERY_DEFAULTS);
    await renderTerminalRight(client);
    // Each stream, also one asked again as its row changes, says that it is closing.
    const answered = new Set<FakeStreamSocket>();
    const sayClosing = () =>
      act(() => {
        for (const socket of FakeStreamSocket.opened.filter((each) => !answered.has(each))) {
          answered.add(socket);
          socket.open();
          socket.json({ gone: "closing", gone_because: null });
          socket.drop(1000);
        }
      });
    const closing = await waitFor(() => {
      sayClosing();
      return screen.getByText("closing…").closest("[role=status]") as HTMLElement;
    });
    const before = closing.getBoundingClientRect().height;
    await waitFor(() => expect(client.getQueryData(KEYS.terminals)).toBeDefined()); // listed first
    // Once `terminals.kill_after_seconds` passed, the Core names what is left: too much for a line.
    const programs = Array.from({ length: 30 }, (_, i) => `python3-worker-${i}`);
    listed = { ...listed, still_running: programs };
    await act(() => client.invalidateQueries({ queryKey: KEYS.terminals }));
    // The note's text, which the stream's `gone` brings, may come after the Kill button.
    const said = await waitFor(() => {
      sayClosing();
      return screen.getByText(/^'python3-worker-0', /);
    });
    const note = said.closest("[role=status]") as HTMLElement;
    const kill = within(note).getByRole("button", { name: "Kill processes" }); // on the same line
    expect(note.getBoundingClientRect().height).toBe(before);
    expect(said.scrollWidth).toBeGreaterThan(said.clientWidth); // cut short
    expect(said.title).toBe(said.textContent); // whole in its tooltip
    expect(kill.getBoundingClientRect().right).toBeLessThanOrEqual(
      note.getBoundingClientRect().right,
    );
  });
});

describe("the scrollbar of a Terminal View", () => {
  it("is as those of the other Views, the ruler drawing nothing, and drags", async () => {
    const view = await renderTerminalRight();
    const socket = FakeStreamSocket.opened.at(-1) as FakeStreamSocket;
    act(() => socket.open());
    const lines = Array.from({ length: 300 }, (_, i) => `line ${i}\r\n`).join("");
    act(() => socket.screen({ columns: 80, rows: 24, history_limit: 500 }, lines));
    const bar = view.querySelector<HTMLElement>(".xterm-scrollable-element > .scrollbar.vertical");
    const slider = bar?.querySelector<HTMLElement>(".slider");
    if (!bar || !slider) throw new Error("xterm.js drew no scrollbar");
    // At the end of what it keeps, the thumb at the bottom of a track much higher than it.
    await waitFor(() => expect(slider.offsetTop).toBeGreaterThan(bar.clientHeight / 2));
    const size = getComputedStyle(document.documentElement).getPropertyValue("--scrollbar-size");
    expect(`${bar.getBoundingClientRect().width}px`).toBe(size.trim());
    expect(`${slider.getBoundingClientRect().width}px`).toBe(size.trim());
    // At rest, in the text colour of the Terminal as the other Views' thumbs are while the
    // pointer is over what scrolls (`--fill-scrollbar-over`).
    const page = getComputedStyle(document.documentElement);
    const share = Number.parseFloat(page.getPropertyValue("--scrollbar-share-over")) / 100;
    const [red, green, blue] = (
      page
        .getPropertyValue("--text")
        .trim()
        .match(/[0-9a-f]{2}/gi) ?? []
    ).map((pair) => Number.parseInt(pair, 16));
    const alpha = Math.round(share * 255) / 255;
    const shown =
      getComputedStyle(slider)
        .backgroundColor.match(/[\d.]+/g)
        ?.map(Number) ?? [];
    expect(shown.slice(0, 3)).toEqual([red, green, blue]);
    expect(shown[3]).toBeCloseTo(alpha, 2);

    // The overview ruler, there only for that width, draws nothing, not even its line.
    const ruler = view.querySelector<HTMLCanvasElement>("canvas.xterm-decoration-overview-ruler");
    if (!ruler) throw new Error("xterm.js drew no overview ruler");
    expect(getComputedStyle(ruler).pointerEvents).toBe("none");
    const pixels = ruler.getContext("2d")?.getImageData(0, 0, ruler.width, ruler.height).data ?? [];
    expect(pixels.length).toBeGreaterThan(0);
    expect(pixels.some((value, index) => index % 4 === 3 && value > 0)).toBe(false);

    // Shown while the pointer is over the Terminal, the thumb dragged to the top scrolls there.
    await userEvent.hover(view.querySelector("[class*=terminal]") as Element);
    await userEvent.dragAndDrop(slider, bar, {
      sourcePosition: { x: slider.clientWidth / 2, y: slider.clientHeight / 2 },
      targetPosition: { x: bar.clientWidth / 2, y: 1 },
    });
    await waitFor(() => expect(slider.offsetTop).toBe(0));
  });
});
