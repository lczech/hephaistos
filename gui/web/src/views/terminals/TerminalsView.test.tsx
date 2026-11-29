import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Schemas } from "../../api/client";
import { cells, listRows } from "../../test/list";
import { info, json, renderWithQueries, secondsAgo, serve } from "../../test/server";
import { InPanel } from "../../test/view";
import type { Params } from "../address";
import { byActivity, statusOf, statusText, toneOf } from "./status";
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
    tpgid: 4242,
    at_prompt: true,
    command: null,
    attached: 0,
    panes: 1,
    started_at: secondsAgo(600),
    active_at: secondsAgo(60),
    exit_status: null,
    exit_signal: null,
    exit_signal_name: null,
    ended_at: null,
    ending_known: true,
    noticed_at: null,
    gone_because: null,
    closed_at: null,
    still_running: [],
    observed_at: "1",
    observed_by: { id: "01", name: "laptop" },
    checkout: null,
    ...fields,
  };
}

const AT_PROMPT = terminal("api");
const RUNNING = terminal("web", {
  program: "vim",
  tpgid: 4250,
  at_prompt: false,
  active_at: secondsAgo(5),
});
const FAILED = terminal("build", {
  status: "ended",
  tpgid: null,
  at_prompt: false,
  command: ["make"],
  exit_status: 2,
  active_at: secondsAgo(3600),
});
const LOST = terminal("old", {
  status: "lost",
  tpgid: null,
  at_prompt: false,
  gone_because: "reboot",
  active_at: secondsAgo(9),
});

/** Closing, its programs not named yet: the Core gives them time to end. */
const CLOSING = terminal("job", {
  status: "closing",
  program: "python3",
  tpgid: null,
  at_prompt: false,
  closed_at: secondsAgo(2),
  active_at: secondsAgo(30),
});
/** Closing, its programs named: Kill is offered. */
const STILL = terminal("stub", {
  ...CLOSING,
  id: "0199e000-0000-7000-8000-00000000510b",
  name: "stub",
  closed_at: secondsAgo(20),
  still_running: ["python3"],
});

/** Lost as its tmux server ended, a program that ignored the SIGHUP of the server running on. */
const LEFT = terminal("kept", {
  status: "lost",
  tpgid: null,
  at_prompt: false,
  noticed_at: secondsAgo(4),
  gone_because: "server",
  still_running: ["python3"],
  active_at: secondsAgo(40),
});

/** A shell that exited while a job it started with nohup runs on: ended, as hephaistos closed
 * nothing, what is left of it named at once; nothing says how it ended. */
const EXITED = terminal("sh", {
  status: "ended",
  tpgid: null,
  at_prompt: false,
  ended_at: secondsAgo(3),
  ending_known: false,
  noticed_at: secondsAgo(3),
  gone_because: "closed",
  still_running: ["make"],
  active_at: secondsAgo(20),
});

function Terminals({ at = {} }: { at?: Params }) {
  return <InPanel view={TerminalsView} kind="terminals" params={at} />;
}

/** Answers a close only at its prompt with 409 for a Terminal not at its prompt, as the Core does
 * from what it observes right then: here, as listed. */
function closing({ name, program, at_prompt }: Terminal) {
  return async (request: Request) => {
    const body = await request.clone().json();
    if (!body.only_at_prompt || at_prompt) return json({ became: "closed" });
    return json({ error: `'${program}' is running in ${name}`, checkout: null }, 409);
  };
}

function serveTerminals(
  listed: Terminal[],
  refusing: Record<string, string> = {}, // answers 400 with this error, by method and path
): Request[] {
  const each = listed.flatMap((one) => [
    [`PATCH /api/terminals/${one.id}`, () => json(terminal(one.name))],
    [`POST /api/terminals/${one.id}/close`, closing(one)],
    [`POST /api/terminals/${one.id}/kill`, () => new Response(null, { status: 204 })],
    [`POST /api/terminals/${one.id}/restore`, () => json(terminal(one.name))],
  ]);
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/terminals": () => json(listed),
    "POST /api/terminals": () => json(terminal("new"), 201),
    "POST /api/observe": () => new Response(null, { status: 204 }),
    ...Object.fromEntries(each),
    ...Object.fromEntries(
      Object.entries(refusing).map(([route, error]) => [route, () => json({ error }, 400)]),
    ),
  });
}

/** What each close asked for: whether only at its prompt. */
async function closes(requests: Request[]): Promise<boolean[]> {
  const sent = requests.filter((request) => request.url.endsWith("/close"));
  return Promise.all(sent.map(async (request) => (await request.clone().json()).only_at_prompt));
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
  it("tell a prompt, a program, closing, ends and losses apart", () => {
    expect([AT_PROMPT, RUNNING, CLOSING, STILL, FAILED, LOST].map(statusOf)).toEqual([
      "prompt",
      "running",
      "closing",
      "closing",
      "failed",
      "lost",
    ]);
    // By what the Core found in the foreground, whatever the program: no list of shells.
    expect(statusOf(terminal("sh", { program: "bash", at_prompt: false }))).toBe("running");
    expect(statusOf(terminal("nu", { program: "xonsh" }))).toBe("prompt");
    expect(statusOf(terminal("ok", { status: "ended", exit_status: 0 }))).toBe("ended");
    // The name of the signal as the Machine of the Terminal gives it, if any: SIGUSR1 as macOS
    // numbers it, where Linux has SIGPWR.
    const killed = { status: "ended", exit_signal: 30, exit_signal_name: "SIGUSR1" } as const;
    expect(statusText(terminal("x", killed))).toBe("killed by signal 30 (SIGUSR1)");
    expect(statusText(terminal("y", { status: "ended", exit_signal: 35 }))).toBe(
      "killed by signal 35",
    );
    expect(statusText(AT_PROMPT)).toBe("idle");
    expect(statusText(RUNNING)).toBe("'vim' is running");
    expect(statusText(LOST)).toBe("lost after a reboot");
    // As the Core says it: closing for `terminals.kill_after_seconds`, then what still runs.
    expect(statusText(CLOSING)).toBe("closing…");
    expect(statusText(STILL)).toBe("'python3' is still running");
    expect(statusText({ ...STILL, still_running: ["python3", "sleep", "vim"] })).toBe(
      "'python3', 'sleep' and 'vim' are still running",
    );
    expect(statusText({ ...STILL, still_running: ["run\tme"] })).toBe(
      "'run\\tme' is still running", // escaped as the Core escapes it
    );
    expect([CLOSING, STILL].map(toneOf)).toEqual(["muted", "warning"]);
    // Gone with its tmux server, what is left of it, as the CLI says it.
    expect(statusText(LEFT)).toBe("lost; 'python3' is still running");
    const ended = { ...FAILED, noticed_at: secondsAgo(4), gone_because: "server" };
    expect(statusText({ ...ended, still_running: ["python3"] })).toBe(
      "exited with status 2; 'python3' is still running",
    );
    expect(statusText(ended)).toBe("exited with status 2");
    // Only a close that hephaistos was asked for warns, past its grace: what is left of one gone
    // otherwise shows at once, as open ones do.
    expect([LEFT, LOST].map(toneOf)).toEqual([undefined, "muted"]);
    // Closed by itself, e.g. a shell that exited leaving a job, or Ctrl+D attached from the CLI.
    expect(statusOf(EXITED)).toBe("ended");
    expect(statusText(EXITED)).toBe("ended; 'make' is still running");
    const ctrlD = { ...ended, gone_because: "closed", still_running: ["sleep"] };
    expect(statusText(ctrlD)).toBe("exited with status 2; 'sleep' is still running");
    expect([EXITED, ctrlD].map(toneOf)).toEqual([undefined, undefined]);
    expect(toneOf({ ...EXITED, still_running: [] })).toBe("muted");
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
    expect(await screen.findByText("'vim' is running")).toBeInTheDocument();
    expect(listRows().map((row) => cells(row)[0])).toEqual(["web", "old", "api", "build"]);
    expect(await screen.findAllByText("~/proj/src")).toHaveLength(4); // once the home directory came
  });

  it("shows no chevron on its rows, which open a View, not something below them", async () => {
    serveTerminals([AT_PROMPT, LOST]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("lost after a reboot")).toBeInTheDocument();
    for (const row of listRows()) {
      expect(row.querySelector("[data-column=square]")).toBeInTheDocument();
      expect(row.querySelector("[data-column=square] svg")).toBeNull();
    }
  });

  it("filters by status, as its parameters say", async () => {
    serveTerminals([FAILED, AT_PROMPT, RUNNING, LOST]);
    renderWithQueries(<Terminals at={{ status: "lost" }} />);
    expect(await screen.findByText("lost after a reboot")).toBeInTheDocument();
    expect(screen.queryByText("'vim' is running")).not.toBeInTheDocument();
  });

  it("creates a Terminal in the home directory", async () => {
    const requests = serveTerminals([]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("No terminals yet.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "New terminal" }));
    await waitFor(() => expect(changes(requests)).toEqual(["POST /api/terminals"]));
  });

  it("asks for a pass and the Terminals again on Refresh", async () => {
    const requests = serveTerminals([AT_PROMPT]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("api")).toBeInTheDocument();
    const listings = () => requests.filter((r) => r.url.endsWith("/api/terminals")).length;
    expect(listings()).toBe(1);
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(changes(requests)).toEqual(["POST /api/observe"]));
    await waitFor(() => expect(listings()).toBe(2));
  });

  it("says when the pass of a Refresh failed", async () => {
    serveTerminals([AT_PROMPT], { "POST /api/observe": "the pass failed: disk full" });
    renderWithQueries(<Terminals />);
    await userEvent.click(await screen.findByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not observe the terminals: the pass failed: disk full",
    );
  });

  it("closes one only at its prompt, and asks once the Core finds a program", async () => {
    const requests = serveTerminals([AT_PROMPT, RUNNING]);
    renderWithQueries(<Terminals />);
    await userEvent.click(
      within(await menuOf("api")).getByRole("menuitem", { name: "Close terminal" }),
    );
    await waitFor(() =>
      expect(changes(requests)).toEqual([`POST /api/terminals/${AT_PROMPT.id}/close`]),
    );
    expect(screen.queryByRole("alertdialog")).toBeNull();
    await userEvent.click(
      within(await menuOf("web")).getByRole("menuitem", { name: "Close terminal" }),
    );
    const dialog = await screen.findByRole("alertdialog", { name: "Close web?" });
    expect(dialog).toHaveTextContent("'vim' is running in web.");
    expect(dialog).toHaveTextContent('"Close terminal" ends what is running in it.');
    expect(await closes(requests)).toEqual([true, true]); // asked the Core, not the list
    await userEvent.click(within(dialog).getByRole("button", { name: "Close terminal" }));
    await waitFor(async () => expect(await closes(requests)).toEqual([true, true, false]));
    expect(changes(requests).at(-1)).toBe(`POST /api/terminals/${RUNNING.id}/close`);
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

  it("shows one closing as the Core says, offering Kill only once it names what still runs", async () => {
    const requests = serveTerminals([CLOSING, STILL]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("closing…")).toBeInTheDocument();
    expect(screen.getByText("'python3' is still running")).toBeInTheDocument();
    fireEvent.contextMenu(screen.getByText("job")); // no actions, neither rename nor restore
    expect(screen.queryByRole("menu", { name: "Actions on job" })).toBeNull();
    const menu = await menuOf("stub");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Kill processes"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Kill processes" }));
    await waitFor(() =>
      expect(changes(requests)).toEqual([`POST /api/terminals/${STILL.id}/kill`]),
    );
  });

  it("offers Kill for what is left of one lost with its tmux server, instead of Close", async () => {
    const requests = serveTerminals([LEFT]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("lost; 'python3' is still running")).toBeInTheDocument();
    expect(
      screen.getByTitle(
        "'python3' is still running after its tmux server exited; kill it from its menu",
      ),
    ).toBeInTheDocument();
    const menu = await menuOf("kept");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Restore", "Rename…", "Kill processes"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Kill processes" }));
    await waitFor(() => expect(changes(requests)).toEqual([`POST /api/terminals/${LEFT.id}/kill`]));
  });

  it("offers Kill at once for what is left of one that closed by itself, in the normal tone", async () => {
    const requests = serveTerminals([EXITED, STILL]);
    renderWithQueries(<Terminals />);
    expect(await screen.findByText("ended; 'make' is still running")).toBeInTheDocument();
    expect(
      screen.getByTitle("'make' is still running after its session closed; kill it from its menu"),
    ).toBeInTheDocument();
    const toneOfRow = (name: string) =>
      screen
        .getAllByRole("row")
        .find((row) => within(row).queryByText(name))
        ?.getAttribute("data-tone");
    expect([toneOfRow("sh"), toneOfRow("stub")]).toEqual([null, "warning"]);
    const menu = await menuOf("sh");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Rename…", "Kill processes"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Kill processes" }));
    await waitFor(() =>
      expect(changes(requests)).toEqual([`POST /api/terminals/${EXITED.id}/kill`]),
    );
  });

  it("filters those closing", async () => {
    serveTerminals([AT_PROMPT, CLOSING, STILL]);
    renderWithQueries(<Terminals at={{ status: "closing" }} />);
    expect(await screen.findByText("closing…")).toBeInTheDocument();
    expect(listRows().map((row) => cells(row)[0])).toEqual(["job", "stub"]);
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
    await waitFor(() => expect(field).toHaveAccessibleDescription("a terminal named web exists"));
    expect(field).toBeInvalid();
    expect(field).toHaveValue(" web ");
  });

  it("says which action failed, in the words of the Core", async () => {
    const refusing = { [`POST /api/terminals/${AT_PROMPT.id}/close`]: "tmux is gone" };
    serveTerminals([AT_PROMPT], refusing);
    renderWithQueries(<Terminals />);
    await userEvent.click(
      within(await menuOf("api")).getByRole("menuitem", { name: "Close terminal" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not close a terminal: tmux is gone",
    );
  });

  it("names the Terminal once, as the Core names it where a failure is about it", async () => {
    const left = "'make' is still running in terminal old; kill it first, or open a new terminal";
    serveTerminals([LOST], { [`POST /api/terminals/${LOST.id}/restore`]: left });
    renderWithQueries(<Terminals />);
    await userEvent.click(within(await menuOf("old")).getByRole("menuitem", { name: "Restore" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `Could not restore a terminal: ${left}`,
    );
  });

  it("asks nothing and offers no kill after a close that failed", async () => {
    const refusing = { [`POST /api/terminals/${RUNNING.id}/close`]: "tmux is gone" };
    const requests = serveTerminals([RUNNING], refusing);
    renderWithQueries(<Terminals />);
    await userEvent.click(
      within(await menuOf("web")).getByRole("menuitem", { name: "Close terminal" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not close a terminal: tmux is gone",
    );
    expect(await closes(requests)).toEqual([true]);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    const menu = await menuOf("web");
    expect(within(menu).queryByRole("menuitem", { name: "Kill processes" })).toBeNull();
  });
});
