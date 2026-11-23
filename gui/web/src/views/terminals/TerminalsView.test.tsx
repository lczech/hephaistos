import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { cells, listRows } from "../../test/list";
import { info, json, renderWithQueries, secondsAgo, serve } from "../../test/server";
import { InPanel } from "../../test/view";
import type { Params } from "../address";
import { byActivity, statusOf, statusText } from "./status";
import { TerminalsView } from "./TerminalsView";

type Terminal = Schemas["TerminalJson"];

function terminal(name: string, fields: Partial<Terminal> = {}): Terminal {
  return {
    id: `0199e000-0000-7000-8000-${name.padStart(12, "0")}`,
    name,
    status: "open",
    directory: "/home/me/proj",
    current_directory: "/home/me/proj/src",
    program: "bash",
    program_pid: 4242,
    at_prompt: true,
    command: null,
    attached: 0,
    panes: 1,
    started_at: secondsAgo(600),
    active_at: secondsAgo(60),
    exit_status: null,
    exit_signal: null,
    ended_at: null,
    noticed_at: null,
    lost_because: null,
    observed_at: "1",
    observed_by: { id: "01", name: "laptop" },
    checkout: null,
    ...fields,
  };
}

const AT_PROMPT = terminal("api");
const RUNNING = terminal("web", { program: "vim", active_at: secondsAgo(5) });
const FAILED = terminal("build", {
  status: "ended",
  command: ["make"],
  exit_status: 2,
  active_at: secondsAgo(3600),
});
const LOST = terminal("old", { status: "lost", lost_because: "reboot", active_at: secondsAgo(9) });

function Terminals({ at = {} }: { at?: Params }) {
  return <InPanel view={TerminalsView} kind="terminals" params={at} />;
}

function serveTerminals(
  listed: Terminal[],
  refusing: Record<string, string> = {}, // answers 400 with this error, by method and path
): Request[] {
  const each = listed.flatMap(({ id, name }) => [
    [`PATCH /api/terminals/${id}`, () => json(terminal(name))],
    [`POST /api/terminals/${id}/close`, () => new Response(null, { status: 204 })],
    [`POST /api/terminals/${id}/kill`, () => new Response(null, { status: 204 })],
    [`POST /api/terminals/${id}/restore`, () => json(terminal(name))],
  ]);
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json(listed),
    "POST /api/terminals": () => json(terminal("new"), 201),
    ...Object.fromEntries(each),
    ...Object.fromEntries(
      Object.entries(refusing).map(([route, error]) => [route, () => json({ error }, 400)]),
    ),
  });
}

/** The requests that changed something: their method and path. */
function changes(requests: Request[]): string[] {
  return requests
    .filter((request) => request.method !== "GET")
    .map((request) => `${request.method} ${new URL(request.url).pathname}`);
}

async function menuOf(name: string): Promise<HTMLElement> {
  fireEvent.contextMenu(await screen.findByText(name));
  return screen.findByRole("menu", { name: `Actions on ${name}` });
}

describe("the statuses of Terminals", () => {
  it("tell a prompt, a program, ends and losses apart", () => {
    expect([AT_PROMPT, RUNNING, FAILED, LOST].map(statusOf)).toEqual([
      "prompt",
      "running",
      "failed",
      "lost",
    ]);
    expect(statusOf(terminal("sh", { command: ["sleep", "9"], program: "sleep" }))).toBe("running");
    expect(statusOf(terminal("ok", { status: "ended", exit_status: 0 }))).toBe("ended");
    expect(statusText(terminal("x", { status: "ended", exit_signal: 9 }))).toBe(
      "ended by signal 9",
    );
    expect(statusText(RUNNING)).toBe("vim runs");
    expect(statusText(LOST)).toBe("lost, as the machine restarted");
  });

  it("list the most recently active first", () => {
    expect(byActivity([FAILED, AT_PROMPT, RUNNING]).map(({ name }) => name)).toEqual([
      "web",
      "api",
      "build",
    ]);
  });
});

describe("the Terminals View", () => {
  it("lists Terminals, most recently active first, with where they are", async () => {
    serveTerminals([FAILED, AT_PROMPT, RUNNING, LOST]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("vim runs")).toBeInTheDocument();
    expect(listRows().map((row) => cells(row)[0])).toEqual(["web", "old", "api", "build"]);
    expect(await screen.findAllByText("~/proj/src")).toHaveLength(4); // once the home directory came
  });

  it("filters by status, as its parameters say", async () => {
    serveTerminals([FAILED, AT_PROMPT, RUNNING, LOST]);
    renderWithQueries(<Terminals at={{ status: "lost" }} />);
    expect(await screen.findByText("lost, as the machine restarted")).toBeInTheDocument();
    expect(screen.queryByText("vim runs")).not.toBeInTheDocument();
  });

  it("creates a Terminal in the home directory", async () => {
    const requests = serveTerminals([]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("No terminals yet.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "New terminal" }));
    await waitFor(() => expect(changes(requests)).toEqual(["POST /api/terminals"]));
  });

  it("closes one at its prompt at once, but asks while a program runs", async () => {
    const requests = serveTerminals([AT_PROMPT, RUNNING]);
    renderWithQueries(<Terminals />);
    await userEvent.click(
      within(await menuOf("api")).getByRole("menuitem", { name: "Close terminal" }),
    );
    await waitFor(() =>
      expect(changes(requests)).toEqual([`POST /api/terminals/${AT_PROMPT.id}/close`]),
    );
    await userEvent.click(
      within(await menuOf("web")).getByRole("menuitem", { name: "Close terminal" }),
    );
    const dialog = await screen.findByRole("alertdialog", { name: "Close web?" });
    expect(dialog).toHaveTextContent("vim runs in it; closing ends it.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Close terminal" }));
    await waitFor(() =>
      expect(changes(requests)).toContain(`POST /api/terminals/${RUNNING.id}/close`),
    );
  });

  it("renames one, and restores a lost one", async () => {
    const requests = serveTerminals([AT_PROMPT, LOST]);
    renderWithQueries(<Terminals />);
    await userEvent.click(within(await menuOf("api")).getByRole("menuitem", { name: "Rename…" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename api" });
    const field = within(dialog).getByRole("textbox", { name: "New name" });
    await userEvent.clear(field);
    await userEvent.type(field, "backend{Enter}");
    await waitFor(() =>
      expect(changes(requests)).toEqual([`PATCH /api/terminals/${AT_PROMPT.id}`]),
    );
    const patched = requests.find((request) => request.method === "PATCH");
    expect(await patched?.clone().json()).toEqual({ name: "backend" });
    const menu = await menuOf("old");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Restore", "Rename…", "Close terminal"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Restore" }));
    await waitFor(() =>
      expect(changes(requests)).toContain(`POST /api/terminals/${LOST.id}/restore`),
    );
  });

  it("offers to kill one still open 5 s after closing it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const requests = serveTerminals([AT_PROMPT]); // which goes on listing it
    renderWithQueries(<Terminals />);
    const close = within(await menuOf("api")).getByRole("menuitem", { name: "Close terminal" });
    await userEvent.click(close);
    await waitFor(() => expect(changes(requests)).toHaveLength(1));
    expect(within(await menuOf("api")).queryByRole("menuitem", { name: "Kill" })).toBeNull();
    await userEvent.keyboard("{Escape}");
    act(() => vi.advanceTimersByTime(6_000));
    await userEvent.click(within(await menuOf("api")).getByRole("menuitem", { name: "Kill" }));
    await waitFor(() =>
      expect(changes(requests)).toContain(`POST /api/terminals/${AT_PROMPT.id}/kill`),
    );
  });

  it("keeps the rename dialog open with why a name was refused", async () => {
    const refusing = { [`PATCH /api/terminals/${AT_PROMPT.id}`]: "a terminal named web exists" };
    serveTerminals([AT_PROMPT], refusing);
    renderWithQueries(<Terminals />);
    await userEvent.click(within(await menuOf("api")).getByRole("menuitem", { name: "Rename…" }));
    const dialog = await screen.findByRole("dialog", { name: "Rename api" });
    const field = within(dialog).getByRole("textbox", { name: "New name" });
    expect(within(dialog).getByRole("button", { name: "Rename" })).toBeDisabled(); // unchanged
    await userEvent.clear(field);
    await userEvent.type(field, " web {Enter}");
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "a terminal named web exists",
    );
    expect(field).toHaveValue(" web ");
  });

  it("says which action failed, on which Terminal", async () => {
    const refusing = { [`POST /api/terminals/${AT_PROMPT.id}/close`]: "tmux is gone" };
    serveTerminals([AT_PROMPT], refusing);
    renderWithQueries(<Terminals />);
    await userEvent.click(
      within(await menuOf("api")).getByRole("menuitem", { name: "Close terminal" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not close api: tmux is gone");
  });
});

afterEach(() => {
  vi.useRealTimers();
});
