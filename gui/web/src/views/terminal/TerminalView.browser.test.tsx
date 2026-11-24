import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QUERY_DEFAULTS } from "../../api/queries";
import { Workbench } from "../../layout/Workbench";
import { saveGrid } from "../../test/layout";
import { daemon, info, json, secondsAgo, serve } from "../../test/server";
import { FakeStreamSocket } from "../../test/terminal";

// The right-click menu of a Terminal View, as a browser lays it out in its Panel, which dockview
// draws in an overlay of its own (`.dv-render-overlay`): with `transform`, `will-change` and
// `contain`, each of which makes it the containing block of what is fixed in it, not the page.

const ID = "0199e000-0000-7000-8000-00000000aaaa";

beforeEach(() => {
  vi.stubGlobal("WebSocket", FakeStreamSocket);
  const terminal = {
    id: ID,
    name: "api",
    status: "open",
    directory: "/home/me",
    current_directory: "/home/me",
    command: null,
    program: "bash",
    program_pid: 4242,
    at_prompt: true,
    still_running: [],
    started_at: secondsAgo(60),
    active_at: secondsAgo(1),
  };
  serve({
    "GET /api/daemon": () => json(daemon()),
    "GET /api/config": () => json({ settings: [] }),
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json([terminal]),
    [`POST /api/terminals/${ID}/restore`]: () => json(terminal), // as the GUI opens its Layout
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  FakeStreamSocket.opened = [];
});

/** A Terminal View in the right of two Groups side by side, so that its Panel is far from the
 * corner of the page. */
async function renderTerminalRight(): Promise<HTMLElement> {
  saveGrid([{ tabs: ["other"] }, { tabs: ["terminal"] }], "HORIZONTAL");
  const saved = JSON.parse(localStorage.getItem("hephaistos.layout") ?? "{}");
  saved.dock.panels.terminal.params.params = { id: ID };
  localStorage.setItem("hephaistos.layout", JSON.stringify(saved));
  render(
    <QueryClientProvider client={new QueryClient(QUERY_DEFAULTS)}>
      <div style={{ width: 1200, height: 600, marginTop: 40 }}>
        <Workbench />
      </div>
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: "Close terminal" }); // its bar, above it, drawn
  return (await screen.findByText("connecting…")).closest("section") as HTMLElement;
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
    expect(Math.abs(placed.left - x)).toBeLessThanOrEqual(2);
    expect(placed.top - y).toBeGreaterThanOrEqual(0);
    expect(placed.top - y).toBeLessThanOrEqual(12); // below the point, by the popover offset
  });
});
