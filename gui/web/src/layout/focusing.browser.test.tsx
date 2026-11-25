import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import type { DockviewApi } from "dockview-react";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { userEvent } from "vitest/browser"; // real clicks and keys, as browsers move the focus
import { QUERY_DEFAULTS } from "../api/queries";
import { saveGrid } from "../test/layout";
import { daemon, info, json, secondsAgo, serve } from "../test/server";
import { FakeStreamSocket } from "../test/terminal";
import { VIEWS } from "../views";
import { openView } from "./dock";
import { FOCUS_FRAMES } from "./focusing";
import { useDock, ViewOpener } from "./ViewOpener";
import { Workbench } from "./Workbench";

// Where the focus goes as a Panel becomes active (`useFocusing`), as browsers move it: dockview
// shows the content of a Panel a frame after it says the Panel became active, and a click on a
// tab focuses the tab after dockview, on the pointer going down, may have made it active.

const ID = "0199e000-0000-7000-8000-00000000aaaa";
const STUBS = ["a", "b"]; // Views that give no focus

let dock: DockviewApi | null = null;
function DockOf() {
  const api = useDock();
  useEffect(() => {
    dock = api;
  });
  return null;
}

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
  for (const kind of STUBS) VIEWS[kind] = () => <p>{kind}</p>;
});

afterEach(() => {
  for (const kind of STUBS) delete VIEWS[kind];
  vi.unstubAllGlobals();
  FakeStreamSocket.opened = [];
  dock = null;
});

/** The Groups of `grid` side by side, its tab named "terminal" a Terminal View. */
async function renderGroups(grid: { tabs: string[] }[]): Promise<void> {
  saveGrid(grid, "HORIZONTAL");
  const saved = JSON.parse(localStorage.getItem("hephaistos.layout") ?? "{}");
  if (saved.dock.panels.terminal) saved.dock.panels.terminal.params.params = { id: ID };
  localStorage.setItem("hephaistos.layout", JSON.stringify(saved));
  render(
    <QueryClientProvider client={new QueryClient(QUERY_DEFAULTS)}>
      <ViewOpener>
        <DockOf />
        <div style={{ width: 1200, height: 600 }}>
          <Workbench />
        </div>
        <div role="dialog" aria-label="Asking">
          <button type="button">Stay</button>
        </div>
      </ViewOpener>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(dock).not.toBeNull());
}

const typing = () => screen.findByRole("textbox", { name: "Terminal input" }); // of xterm.js
const tab = (name: string) => screen.findByRole("tab", { name });

/** Clicks the title of a tab, not its close button, which a click at its middle may hit. */
async function clickTab(name: string): Promise<void> {
  await userEvent.click(within(await tab(name)).getByText(name));
}

/** Waits past the frames in which the focus is tried. */
async function framesPast(): Promise<void> {
  for (let frame = 0; frame < FOCUS_FRAMES + 2; frame++)
    await new Promise((done) => requestAnimationFrame(done));
}

describe("the focus, as a Panel becomes active", () => {
  it("goes into a Terminal View opened", async () => {
    await renderGroups([{ tabs: ["a"] }]);
    act(() => {
      if (dock) openView(dock, { kind: "terminal", params: { id: ID } });
    });
    await waitFor(async () => expect(await typing()).toHaveFocus());
  });

  it("goes into a Terminal View once its tab is clicked, in its Group or from another", async () => {
    await renderGroups([{ tabs: ["terminal", "a"] }, { tabs: ["b"] }]);
    await clickTab("a");
    await waitFor(() => expect(dock?.activePanel?.id).toBe("a"));
    await clickTab("api"); // made active a frame after the pointer goes down
    await waitFor(async () => expect(await typing()).toHaveFocus());
    await clickTab("b");
    await waitFor(() => expect(dock?.activePanel?.id).toBe("b"));
    await clickTab("api"); // its Group made active as the pointer goes down
    await waitFor(async () => expect(await typing()).toHaveFocus());
  });

  it("stays on a tab that keys made active", async () => {
    await renderGroups([{ tabs: ["a", "terminal"] }]);
    await clickTab("a");
    await userEvent.keyboard("{ArrowRight}");
    const terminalTab = await tab("terminal"); // its title until its View is built
    expect(terminalTab).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(dock?.activePanel?.id).toBe("terminal"));
    await typing(); // built, as its tab is shown
    await framesPast();
    expect(terminalTab).toHaveFocus();
  });

  it("stays in a dialog", async () => {
    await renderGroups([{ tabs: ["a", "terminal"] }]);
    const stay = screen.getByRole("button", { name: "Stay" });
    stay.focus();
    act(() => dock?.getPanel("terminal")?.api.setActive());
    await typing();
    await framesPast();
    expect(stay).toHaveFocus();
  });
});
