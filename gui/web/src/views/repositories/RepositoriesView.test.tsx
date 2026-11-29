import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { cells, listRows } from "../../test/list";
import {
  clone,
  failing,
  info,
  json,
  renderWithQueries,
  repository,
  secondsAgo,
  serve,
  worktree,
} from "../../test/server";
import { expectSettled, InPanel } from "../../test/view";
import { addressText } from "../address";
import { type OpenView, OpenViewContext } from "../opening";
import { RepositoriesView } from "./RepositoriesView";

/** Three Repositories: one active minutes ago in a Worktree, one a day ago, one never. */
function serveRepositories() {
  const recent = clone("recent", {
    active_at: secondsAgo(3600),
    unstaged: 2,
    worktrees: [worktree("recent", "feature", { active_at: secondsAgo(300) })],
  });
  const old = clone("old", { active_at: secondsAgo(86_400), unmerged: 1 });
  return serve({
    "GET /api/info": () => json(info()),
    "POST /api/terminals": () => json({ id: "T1", name: "old" }, 201),
    "GET /api/repositories": () =>
      json([
        repository("idle", [clone("idle", { present: false })]),
        repository("old", [old]),
        repository("recent", [recent], { remotes: ["/home/me/mirror", "github.com/me/recent"] }),
      ]),
  });
}

/** The View as a Panel holds it: with its parameters, shown as its address. */
function Repositories({ open = () => {} }: { open?: OpenView }) {
  return (
    <OpenViewContext value={open}>
      <InPanel view={RepositoriesView} kind="repositories" />
    </OpenViewContext>
  );
}

const names = () => listRows().map((row) => cells(row)[1]); // after the link
/** Waits for the list, its paths short: the home directory may answer after the Repositories. */
const listed = () => screen.findByText("~/recent");

describe("the Repositories View", () => {
  it("opens a new Terminal at a Checkout from its menu, then its Terminal View", async () => {
    const requests = serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    fireEvent.contextMenu(screen.getByText("~/old"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Terminal" }));
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith({ kind: "terminal", params: { id: "T1" } }, undefined),
    );
    const created = requests.find((request) => request.method === "POST");
    expect(await created?.clone().json()).toEqual({ directory: "/home/me/old" });
  });

  it("holds the buttons of a row in its menu, as the row shows them", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    const menuOf = async (name: string) => {
      fireEvent.contextMenu(screen.getByText(name));
      const menu = await screen.findByRole("menu", { name: `Actions on ${name}` });
      const groups = [...menu.querySelectorAll('[role="group"]')];
      const labels = (holder: Element) =>
        within(holder as HTMLElement)
          .getAllByRole("menuitem")
          .map((item) => item.textContent);
      const shown = groups.length > 0 ? groups.map(labels) : [labels(menu)];
      await userEvent.keyboard("{Escape}");
      return shown;
    };
    expect(await menuOf("~/recent")).toEqual([
      ["Events", "Files", "Terminal"],
      ["History", "Graph", "Changes", "Diff"],
    ]);
    expect(await menuOf("recent")).toEqual([["Events"]]);
    expect(await menuOf("~/idle")).toEqual([
      ["Events", "Files"],
      ["History", "Graph", "Changes", "Diff"],
    ]);
    fireEvent.contextMenu(screen.getByText(".worktrees/feature"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Graph" }));
    expect(open).toHaveBeenCalledWith(
      { kind: "graph", params: { clone: "clone-recent", at: "wt-recent-feature" } },
      { preview: true },
    );
  });

  it("opens a new Terminal at a Checkout by its button, here or beside", async () => {
    const requests = serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    const terminal = { kind: "terminal", params: { id: "T1" } };
    await userEvent.click(screen.getByRole("button", { name: "New terminal in ~/old" }));
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith(terminal, { beside: false, preview: true }),
    );
    const feature = screen.getByRole("button", { name: "New terminal in .worktrees/feature" });
    fireEvent(feature, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await waitFor(() =>
      expect(open).toHaveBeenLastCalledWith(terminal, { beside: true, preview: true }),
    );
    const created = requests.filter((request) => request.method === "POST");
    expect(await Promise.all(created.map((request) => request.clone().json()))).toEqual([
      { directory: "/home/me/old" },
      { directory: "/home/me/recent/.worktrees/feature" },
    ]);
  });

  it("offers a new Terminal only at a Checkout present, keeping the buttons in their places", async () => {
    serveRepositories();
    renderWithQueries(<Repositories />);
    await listed();
    expect(screen.queryByRole("button", { name: "New terminal in recent" })).toBeNull();
    expect(screen.queryByRole("button", { name: "New terminal in ~/idle" })).toBeNull(); // missing
    // Each row has a place for each button, empty where it has none.
    const places = listRows().map(
      (row) => row.querySelector('[data-column="views"] > span')?.children.length,
    );
    expect(new Set(places)).toEqual(new Set([7]));
  });

  it("lists the most recently active first, each with its Clones and their Worktrees", async () => {
    serveRepositories();
    renderWithQueries(<Repositories />);
    await listed();
    await expectSettled();
    expect(names()).toEqual([
      "recent",
      "~/recent",
      ".worktrees/feature",
      "old",
      "~/old",
      "idle",
      "~/idle",
    ]);
    const rows = listRows();
    expect(rows.map((row) => row.dataset.depth)).toEqual([
      undefined,
      "1",
      "2",
      undefined,
      "1",
      undefined,
      "1",
    ]);
    expect(rows.map((row) => row.dataset.tone)).toEqual([
      undefined,
      undefined,
      undefined,
      undefined,
      "danger",
      undefined,
      "warning",
    ]);
    expect(cells(rows[1] as HTMLElement).slice(3, 5)).toEqual(["main", "~2"]);
    expect(screen.getByTitle("2 unstaged; up to date with origin/main")).toBeInTheDocument();
    const resizable = [...document.querySelectorAll("[data-column]:has(> hr)")];
    expect(resizable.map((header) => header.getAttribute("data-column"))).toEqual([
      "name",
      "branch",
      "status",
      "active",
      "observed",
    ]);
  });

  it("sorts by name when asked, keeping the order in its fragment", async () => {
    serveRepositories();
    renderWithQueries(<Repositories />);
    await listed();
    await userEvent.click(screen.getByRole("button", { name: "name" }));
    expect(screen.getByRole("status")).toHaveTextContent("repositories#sort=name");
    expect(names().filter((name) => !name?.includes("/"))).toEqual(["idle", "old", "recent"]);
    expect(screen.getByRole("button", { name: "name" })).toHaveAttribute(
      "title",
      expect.stringContaining("Sorted by name, ascending"),
    );
    expect(screen.getByRole("button", { name: "active" })).toHaveAttribute(
      "title",
      expect.stringContaining("Sort by active"),
    );
    const header = screen.getByRole("columnheader", { name: "name" });
    expect(header).toHaveAttribute("aria-sort", "ascending");
    expect(header.querySelector(".lucide-arrow-up")).not.toBeNull();
    // The other way round: the arrow, its title and the rows following.
    await userEvent.click(screen.getByRole("button", { name: "name" }));
    expect(names().filter((name) => !name?.includes("/"))).toEqual(["recent", "old", "idle"]);
    expect(screen.getByRole("button", { name: "name" })).toHaveAttribute(
      "title",
      expect.stringContaining("Sorted by name, descending"),
    );
    expect(header).toHaveAttribute("aria-sort", "descending");
    expect(header.querySelector(".lucide-arrow-down")).not.toBeNull();
  });

  it("opens the Events of a Repository, Clone or Worktree", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    await userEvent.click(screen.getByRole("button", { name: "Events of recent" }));
    await userEvent.click(screen.getByRole("button", { name: "Events of ~/recent" }));
    await userEvent.click(screen.getByRole("button", { name: "Events of .worktrees/feature" }));
    expect(open.mock.calls.map(([address]) => addressText(address))).toEqual([
      "events?repository=repo-recent",
      "events?clone=clone-recent",
      "events?worktree=wt-recent-feature",
    ]);
  });

  it("opens the History of a Clone or Worktree, as a preview, in its Group or beside it", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    expect(screen.queryByRole("button", { name: "Commit history of recent" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Commit history of ~/recent" }));
    await userEvent.pointer({
      keys: "[MouseMiddle]",
      target: screen.getByRole("button", { name: "Commit history of .worktrees/feature" }),
    });
    expect(open.mock.calls.map(([address, opening]) => [addressText(address), opening])).toEqual([
      ["history?clone=clone-recent", { beside: false, preview: true }],
      ["history?worktree=wt-recent-feature", { beside: true, preview: true }],
    ]);
  });

  it("opens the Graph of a Clone, from a Worktree at its HEAD", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    expect(screen.queryByRole("button", { name: "Graph of the branches of recent" })).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Graph of the branches of ~/recent" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Graph of the branches of .worktrees/feature" }),
    );
    expect(open.mock.calls.map(([address]) => addressText(address))).toEqual([
      "graph?clone=clone-recent",
      "graph?at=wt-recent-feature&clone=clone-recent",
    ]);
  });

  it("says how to register Repositories while there are none, and why it shows none", async () => {
    let failing = false;
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => (failing ? json({ error: "boom" }, 500) : json([])),
    });
    const { unmount } = renderWithQueries(<Repositories />);
    expect(await screen.findByText(/No repositories yet: register them with/)).toHaveTextContent(
      "hephaistos scan",
    );
    unmount();
    failing = true;
    renderWithQueries(<Repositories />);
    expect(await screen.findByText(/^Could not load/)).toHaveTextContent("boom");
  });

  it("keeps saying why it shows none while asking again", async () => {
    const repositories = failing("boom");
    serve({ "GET /api/info": () => json(info()), "GET /api/repositories": repositories.route });
    const { client } = renderWithQueries(<Repositories />);
    await screen.findByText("Could not load: boom");
    await repositories.askAgain(client);
    expect(screen.getByText("Could not load: boom")).toBeInTheDocument();
    await repositories.answer();
    expect(screen.getByText("Could not load: boom")).toBeInTheDocument();
  });

  it("keeps the rows it last had, dimmed, when asking again fails", async () => {
    let failing = false;
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () =>
        failing ? json({ error: "boom" }, 500) : json([repository("proj", [clone("proj")])]),
    });
    const { client, container } = renderWithQueries(<Repositories />);
    await screen.findByText("proj");
    expect(container.querySelector("[data-stale]")).toBeNull();
    failing = true;
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(container.querySelector("[data-stale]")).not.toBeNull());
    expect(screen.getByText("proj")).toBeInTheDocument();
  });

  it("opens the Explorer of a Clone or Worktree, at its path", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    expect(screen.queryByRole("button", { name: "Files of recent" })).toBeNull();
    // After its Events, before what git has of it.
    const links = screen.getByRole("button", { name: "Files of ~/recent" }).parentElement;
    expect(
      [...(links?.querySelectorAll("button") ?? [])].map((link) => link.getAttribute("aria-label")),
    ).toEqual([
      "Events of ~/recent",
      "Files of ~/recent",
      "New terminal in ~/recent",
      "Commit history of ~/recent",
      "Graph of the branches of ~/recent",
      "Changes in ~/recent",
      "Diff of the changes in ~/recent",
    ]);
    await userEvent.click(screen.getByRole("button", { name: "Files of ~/recent" }));
    await userEvent.click(screen.getByRole("button", { name: "Files of .worktrees/feature" }));
    const feature = "/home/me/recent/.worktrees/feature";
    expect(open.mock.calls.map(([address]) => address)).toEqual([
      { kind: "explorer", params: { path: "/home/me/recent", root: "/home/me/recent" } },
      { kind: "explorer", params: { path: feature, root: feature } },
    ]);
  });

  it("opens the Changes and Diff of a Clone or Worktree, as previews", async () => {
    serveRepositories();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Repositories open={open} />);
    await listed();
    expect(screen.queryByRole("button", { name: "Changes in recent" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Changes in ~/recent" }));
    await userEvent.click(screen.getByRole("button", { name: "Diff of the changes in ~/recent" }));
    await userEvent.click(screen.getByRole("button", { name: "Changes in .worktrees/feature" }));
    expect(open.mock.calls.map(([address, opening]) => [addressText(address), opening])).toEqual([
      ["changes?clone=clone-recent", { beside: false, preview: true }],
      ["diff?clone=clone-recent&from=HEAD&to=working-tree", { beside: false, preview: true }],
      ["changes?worktree=wt-recent-feature", { beside: false, preview: true }],
    ]);
    // Greyed out without changes, both: the Worktree has none, the Clone 2 changed.
    for (const name of [
      "Changes in .worktrees/feature",
      "Diff of the changes in .worktrees/feature",
    ]) {
      const feature = screen.getByRole("button", { name });
      expect(feature).toHaveAttribute("title", `${name}: no changes`);
      expect(feature.className).toMatch(/quiet/);
    }
    expect(screen.getByRole("button", { name: "Changes in ~/recent" }).className).not.toMatch(
      /quiet/,
    );
  });

  it("links a Repository to its page on its forge, in a new tab", async () => {
    serveRepositories();
    renderWithQueries(<Repositories />);
    await listed();
    const [link] = screen.getAllByRole("link", { name: "https://github.com/me/recent on GitHub" });
    expect(link).toHaveAttribute("href", "https://github.com/me/recent");
    expect(link).toHaveAttribute("target", "_blank");
    expect(screen.getAllByRole("link")).toHaveLength(1); // the others' remotes are on no forge
    const [row] = listRows();
    await userEvent.click(within(row as HTMLElement).getAllByRole("button")[0] as HTMLElement);
    const details = within(screen.getByRole("region", { name: "Details" }));
    expect(details.getByText("/home/me/mirror", { exact: false })).toBeInTheDocument();
    expect(details.getByRole("link", { name: "https://github.com/me/recent" })).toBeInTheDocument();
  });

  it("shows the details of a Clone without the empty ones", async () => {
    serveRepositories();
    renderWithQueries(<Repositories />);
    await listed();
    const [, row] = listRows();
    await userEvent.click(within(row as HTMLElement).getAllByRole("button")[0] as HTMLElement);
    const details = within(screen.getByRole("region", { name: "Details" }));
    expect(details.getByText("remote origin")).toBeInTheDocument();
    expect(details.getByText("laptop-local")).toBeInTheDocument();
    expect(details.queryByText("error")).toBeNull();
    expect(details.queryByText("resolved path")).toBeNull();
  });
});
