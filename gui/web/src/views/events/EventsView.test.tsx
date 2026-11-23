import { act, fireEvent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { EVENTS_PAGE } from "../../api/queries";
import { columnWidths } from "../../components/list/kept";
import { cells, endOfList, findListRows, listRows } from "../../test/list";
import {
  clone,
  event,
  info,
  json,
  renderWithQueries,
  repository,
  serve,
  worktree,
} from "../../test/server";
import { expectSettled, InPanel } from "../../test/view";
import type { Params } from "../address";
import { EventsView } from "./EventsView";

type Event = Schemas["EventJson"];

const PROJECT = "0199e000-0000-7000-8000-00000000dddd";
const KINDS = ["machine.registered", "clone.registered", "clone.committed", "clone.missing"];

/** A Server with these Events and as many Machines. */
function serveEvents(listed: Event[] | ((url: URL) => Event[]), machines = 1): Request[] {
  const machine = { id: "01", name: "laptop" };
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/machines": () => json(Array.from({ length: machines }, () => machine)),
    "GET /api/repositories": () => json([{ id: PROJECT, name: "project" }]),
    "GET /api/events/kinds": () => json(KINDS.map((kind) => ({ kind, priority: 20 }))),
    "GET /api/events": (request) =>
      json(typeof listed === "function" ? listed(new URL(request.url)) : listed),
  });
}

const setTitle = vi.fn<(title: string) => void>();
beforeEach(() => setTitle.mockClear());

/** The View as a Panel holds it: with its parameters, here shown as its address. */
function Events({ at = {} }: { at?: Params }) {
  return <InPanel view={EventsView} kind="events" params={at} onTitle={setTitle} />;
}

// An Event's row, its details closed: not a filter's funnel, which opens a menu.
const closedRow = () =>
  screen.findByRole("button", { expanded: false, name: (name) => !name.startsWith("Filter by") });

const address = () => screen.getByRole("status").textContent;
/** What the last request for Events asked to filter by. */
const asked = (requests: Request[]) =>
  new URL(requests.findLast((request) => request.url.includes("/api/events?"))?.url ?? "")
    .searchParams;

/** The texts of a row's cells, after the priority's square. */
const committed = event(1, { details: [{ field: "head", text: "aaaaaaa → abc1" }] });
const added = event(2, {
  kind: "repository.registered",
  priority: 20,
  subject: {
    id: PROJECT,
    type: "repository",
    name: "project",
    path: null,
    chassis: null,
  },
  summary: "",
});

describe("the Events View", () => {
  it("lists Events newest first, by action, Repository and subject", async () => {
    serveEvents([event(3, { priority: 30 }), added, committed]);
    renderWithQueries(<Events />);
    expect(await screen.findByText("Commit number 1 (abc1)")).toBeInTheDocument();
    // Paths short once the home directory is known, which may answer after the Events.
    expect(await screen.findAllByText("~/project")).toHaveLength(2);
    await expectSettled();
    const rows = listRows();
    expect(rows.map(cells).map((row) => row.slice(1))).toEqual([
      ["committed", "project", "~/project", "Commit number 3 (abc3)"],
      ["registered", "project", "", ""], // a Repository's own Event: its name is already there
      ["committed", "project", "~/project", "Commit number 1 (abc1)"],
    ]);
    expect(rows.map((row) => row.dataset.tone)).toEqual(["warning", undefined, "muted"]);
    expect(within(rows[0] as HTMLElement).getByTitle("high priority")).toBeInTheDocument();
    expect(within(rows[0] as HTMLElement).getByTitle("clone.committed")).toBeInTheDocument();
  });

  it("names the Machine only once there are several", async () => {
    serveEvents([committed], 2);
    renderWithQueries(<Events />);
    const [row] = await findListRows();
    await vi.waitFor(() => expect(cells(row as HTMLElement)).toContain("laptop"));
  });

  it("opens an Event's details below it, and closes them again", async () => {
    serveEvents([committed]);
    renderWithQueries(<Events />);
    const row = await closedRow();
    await userEvent.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    const details = screen.getByRole("region", { name: "Event details" });
    expect(row).toHaveAttribute("aria-controls", details.id);
    expect(within(details).getByText(committed.id)).toBeInTheDocument();
    expect(within(details).getByText("aaaaaaa → abc1")).toBeInTheDocument();
    // Short once the home directory is known, which may answer after the Events.
    expect(await within(details).findByText("~/project")).toBeInTheDocument();
    await userEvent.click(row);
    expect(screen.queryByText(committed.id)).not.toBeInTheDocument();
  });

  it("shows a commit Event's commit, its message whole, with its Changes and Diff", async () => {
    const hash = "abc1".padEnd(40, "0");
    const withBody = event(1, {
      details: [
        { field: "subject", text: "Fix it" },
        { field: "body", text: "Why." },
      ],
      payload: { head: { old: null, new: hash }, subject: "Fix it", body: "Why.\n\nAnd how." },
    });
    serveEvents([withBody]);
    renderWithQueries(<Events />);
    await userEvent.click(await closedRow());
    const details = screen.getByRole("region", { name: "Event details" });
    expect(within(details).getByText(/^Why\./)).toHaveTextContent("Why. And how.");
    expect(within(details).queryByText("body")).toBeNull(); // the box says it whole
    expect(within(details).getByText("abc1000")).not.toHaveRole("button"); // the hash, as text
    for (const name of ["Changes in commit abc1000", "Diff of the changes in commit abc1000"]) {
      expect(within(details).getByRole("button", { name })).toBeInTheDocument();
    }
  });

  it("opens and closes with the keyboard", async () => {
    serveEvents([committed]);
    renderWithQueries(<Events />);
    (await closedRow()).focus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByText(committed.id)).toBeInTheDocument();
    await userEvent.keyboard(" ");
    expect(screen.queryByText(committed.id)).not.toBeInTheDocument();
  });

  it("keeps details open as new Events arrive", async () => {
    let listed = [committed];
    serveEvents(() => listed);
    const { client } = renderWithQueries(<Events />);
    await userEvent.click(await closedRow());
    listed = [event(2), committed];
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("Commit number 2 (abc2)")).toBeInTheDocument();
    expect(screen.getByText(committed.id)).toBeInTheDocument();
  });

  it("loads older Events on scrolling to the end, from the oldest shown", async () => {
    const scrolledToEnd = endOfList();
    const newest = Array.from({ length: EVENTS_PAGE }, (_, i) => event(EVENTS_PAGE + 1 - i));
    const requests = serveEvents((url) => (url.searchParams.has("before") ? [event(1)] : newest));
    renderWithQueries(<Events />);
    expect(await screen.findByText("Older events load as you scroll.")).toBeInTheDocument();
    act(() => scrolledToEnd());
    expect(await screen.findByText("Commit number 1 (abc1)")).toBeInTheDocument();
    // The last request for older ones: a refetch may come after it.
    const older = new URL(requests.findLast((r) => r.url.includes("before="))?.url ?? "")
      .searchParams;
    expect(older.get("before")).toBe(event(2).id);
    expect(older.get("limit")).toBe(String(EVENTS_PAGE));
    expect(screen.queryByText(/Older events/)).not.toBeInTheDocument();
  });

  it("loads older Events also when they are asked for again meanwhile", async () => {
    const scrolledToEnd = endOfList();
    const newest = Array.from({ length: EVENTS_PAGE }, (_, i) => event(EVENTS_PAGE + 1 - i));
    let answer = () => {};
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/machines": () => json([{ id: "01", name: "laptop" }]),
      "GET /api/repositories": () => json([{ id: PROJECT, name: "project" }]),
      "GET /api/events/kinds": () => json(KINDS.map((kind) => ({ kind, priority: 20 }))),
      "GET /api/events": async (request) => {
        if (!new URL(request.url).searchParams.has("before")) return json(newest);
        await held; // the first ask for older ones, still open as all are asked for again
        return json([event(1)]);
      },
    });
    const { client } = renderWithQueries(<Events />);
    expect(await screen.findByText("Older events load as you scroll.")).toBeInTheDocument();
    act(() => scrolledToEnd());
    expect(await screen.findByText("Loading older events…")).toBeInTheDocument();
    await act(() => client.invalidateQueries()); // e.g. a live hint: cancels that ask
    act(() => answer());
    expect(await screen.findByText("Commit number 1 (abc1)")).toBeInTheDocument();
  });

  it("says when there are none", async () => {
    serveEvents([]);
    renderWithQueries(<Events />);
    expect(await screen.findByText("No events yet.")).toBeInTheDocument();
  });
});

describe("the Events View's columns", () => {
  afterEach(() => columnWidths("events").set({}));

  const grid = (list: HTMLElement) => list.parentElement?.style.getPropertyValue("--columns");
  /** The columns, all as wide as at first but the time of recording; then the room left. */
  const columns = (recorded: number) =>
    `var(--square) ${recorded}px 140px 120px 200px 480px minmax(var(--space-3), 1fr)`;

  it("resize by dragging their edge, in every Events View, and are kept", async () => {
    serveEvents([committed]);
    renderWithQueries(
      <>
        <Events />
        <Events />
      </>,
    );
    await screen.findAllByText("Commit number 1 (abc1)");
    const lists = screen.getAllByRole("rowgroup");
    expect(lists.map(grid)).toEqual([columns(88), columns(88)]);
    const [recorded] = screen.getAllByRole("separator");
    fireEvent.mouseDown(recorded as HTMLElement, { clientX: 100 });
    fireEvent.mouseMove(document, { clientX: 130 });
    expect(recorded).toHaveAttribute("data-resizing");
    fireEvent.mouseUp(document, { clientX: 130 });
    expect(recorded).not.toHaveAttribute("data-resizing");
    expect(lists.map(grid)).toEqual([columns(118), columns(118)]);
    expect(localStorage.getItem("hephaistos.lists.events.widths")).toBe('{"recorded":118}');
  });

  it("show in columns or two lines, as the bar chooses, kept for every Events View", async () => {
    serveEvents([committed]);
    renderWithQueries(
      <>
        <Events />
        <Events />
      </>,
    );
    await screen.findAllByText("Commit number 1 (abc1)");
    const frames = () =>
      screen.getAllByRole("rowgroup").map((list) => list.closest("[data-layout]"));
    expect(frames().map((frame) => frame?.getAttribute("data-layout"))).toEqual([
      "columns",
      "columns",
    ]); // jsdom's pointer is no finger
    const [choice] = screen.getAllByRole("button", { name: "Columns" });
    await userEvent.click(choice as HTMLElement);
    expect(frames().map((frame) => frame?.getAttribute("data-layout"))).toEqual(["lines", "lines"]);
    expect(localStorage.getItem("hephaistos.lists.events.layout")).toBe('"lines"');
  });

  it("include the Machine's once there are several", async () => {
    serveEvents([committed], 2);
    renderWithQueries(<Events />);
    const list = await screen.findByRole("rowgroup");
    await vi.waitFor(() => expect(grid(list)).toContain(" 140px 120px 120px 200px "));
  });
});

describe("the Events View's filters", () => {
  // Opened as by the user; while open, the rest of the page is hidden from queries by role.
  const open = (column: string) =>
    userEvent.click(screen.getByRole("button", { name: `Filter by ${column}` }));
  const close = () => userEvent.keyboard("{Escape}");

  it("are its parameters, which the Server filters by", async () => {
    const requests = serveEvents([committed]);
    renderWithQueries(
      <Events
        at={{ repository: PROJECT, kind: ["machine", "clone.registered"], priority: "high" }}
      />,
    );
    expect(await screen.findByText("Commit number 1 (abc1)")).toBeInTheDocument();
    expect(asked(requests).getAll("kind")).toEqual(["machine", "clone.registered"]);
    expect(asked(requests).getAll("repository")).toEqual([PROJECT]);
    expect(asked(requests).get("priority")).toBe("high");
    expect(await screen.findByText("repository: project")).toBeInTheDocument();
    expect(screen.getByText("kind: 2 kinds")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Filter by priority" })).toHaveAttribute(
      "title",
      "priority: high+",
    );
    await open("kind");
    // Its choices once the kinds came, which may be after the Events.
    expect(await screen.findByRole("checkbox", { name: "machine.registered" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "clone.registered" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "clone.missing" })).not.toBeChecked();
    await close();
    expect(setTitle).toHaveBeenLastCalledWith("Events: 3 filters");
  });

  it("change with a column's choices, and clear", async () => {
    const requests = serveEvents([committed]);
    renderWithQueries(<Events />);
    await screen.findByText("Commit number 1 (abc1)");
    expect(setTitle).toHaveBeenLastCalledWith("Events");
    await open("repository");
    await userEvent.click(await screen.findByRole("checkbox", { name: "project" }));
    await close();
    expect(address()).toBe(`events?repository=${PROJECT}`);
    await vi.waitFor(() => expect(asked(requests).get("repository")).toBe(PROJECT));
    expect(setTitle).toHaveBeenLastCalledWith("Events: project");

    await open("recorded");
    expect(screen.getByRole("menuitemradio", { name: "all" })).toBeChecked();
    await userEvent.click(screen.getByRole("menuitemradio", { name: "last day" }));
    // Choosing one closes the menu.
    expect(screen.queryByRole("menu")).toBeNull();
    expect(address()).toBe(`events?repository=${PROJECT}&since=1d`);
    expect(setTitle).toHaveBeenLastCalledWith("Events: last day, project");

    await open("kind");
    await userEvent.click(screen.getByRole("checkbox", { name: "clone" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "clone.registered" }));
    await close();
    // Closing gives the focus back to the funnel.
    await vi.waitFor(() =>
      expect(screen.getByRole("button", { name: "Filter by kind" })).toHaveFocus(),
    );
    expect(address()).toBe(
      `events?kind=clone.committed&kind=clone.missing&repository=${PROJECT}&since=1d`,
    );
    await open("kind");
    await userEvent.click(screen.getByRole("button", { name: "Only machine" }));
    await close();
    expect(address()).toBe(`events?kind=machine&repository=${PROJECT}&since=1d`);

    await userEvent.click(screen.getByRole("button", { name: "Clear all filters" }));
    expect(address()).toBe("events");
    // Unfiltered, as first asked for: kept current by hints, so not asked again.
    expect(await screen.findByText("Commit number 1 (abc1)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear all filters" })).not.toBeInTheDocument();
  });

  it("stay to be changed when no Events match", async () => {
    serveEvents([]);
    renderWithQueries(<Events at={{ since: "1h" }} />);
    expect(await screen.findByText("No events match.")).toBeInTheDocument();
    await open("recorded");
    await userEvent.click(screen.getByRole("menuitemradio", { name: "all" }));
    expect(address()).toBe("events");
    expect(await screen.findByText("No events yet.")).toBeInTheDocument();
  });

  it("take a Clone from a link, by its path, until removed", async () => {
    const requests = serve({
      "GET /api/info": () => json(info()),
      "GET /api/machines": () => json([{ id: "01", name: "laptop" }]),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/events/kinds": () => json([]),
      "GET /api/events": () => json([]),
    });
    renderWithQueries(<Events at={{ clone: "clone-proj" }} />);
    expect(await screen.findByText("subject: ~/proj")).toBeInTheDocument();
    expect(asked(requests).get("clone")).toBe("clone-proj");
    await userEvent.click(screen.getByRole("button", { name: "Clear all filters" }));
    expect(address()).toBe("events");
    expect(screen.queryByRole("button", { name: "Filter by subject" })).toBeNull();
  });

  it("take a Worktree from a link, by its path", async () => {
    const requests = serve({
      "GET /api/info": () => json(info()),
      "GET /api/machines": () => json([{ id: "01", name: "laptop" }]),
      "GET /api/repositories": () =>
        json([repository("proj", [clone("proj", { worktrees: [worktree("proj", "side")] })])]),
      "GET /api/events/kinds": () => json([]),
      "GET /api/events": () => json([]),
    });
    renderWithQueries(<Events at={{ worktree: "wt-proj-side" }} />);
    expect(await screen.findByText("subject: ~/proj/.worktrees/side")).toBeInTheDocument();
    expect(asked(requests).get("worktree")).toBe("wt-proj-side");
    expect(asked(requests).has("clone")).toBe(false);
  });

  it("keep other parameters, and say what the Server refuses", async () => {
    serve({
      "GET /api/events": () => json({ error: "since: 'soon' is no time" }, 400),
      // The filters' choices.
      "GET /api/info": () => json(info()),
      "GET /api/machines": () => json([]),
      "GET /api/events/kinds": () => json([]),
      "GET /api/repositories": () => json([]),
    });
    renderWithQueries(<Events at={{ since: "soon", other: "kept" }} />);
    expect(
      await screen.findByText("Cannot show this: since: 'soon' is no time"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear all filters" }));
    expect(address()).toBe("events?other=kept");
  });
});
