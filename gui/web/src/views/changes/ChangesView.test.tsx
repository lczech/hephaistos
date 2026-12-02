import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Schemas } from "../../api/client";
import { KEYS } from "../../api/queries";
import { exactRequests } from "../../test/fuzz";
import { cells, listRows, ownRow } from "../../test/list";
import {
  askAgain,
  change,
  clone,
  info,
  json,
  renderWithQueries,
  repository,
  serve,
} from "../../test/server";
import { expectSettled, InPanel } from "../../test/view";
import { type Address, addressText, type Params } from "../address";
import { type Opening, OpenViewContext, ShownContext } from "../opening";
import { ChangesView } from "./ChangesView";

const BRANCH = { head: "abc", branch: "main", upstream: "origin/main", ahead: 2, behind: 0 };

/** A Clone with staged, changed and new files, one an untracked directory, which holds two more. */
function serveChanges(): Request[] {
  const answer: Schemas["ChangesJson"] = {
    skipped: 0,
    branch: BRANCH,
    commit: null,
    groups: [
      {
        name: "staged",
        from: "HEAD",
        to: "index",
        changes: [change("src/app/main.py", { added: 10, deleted: 2 })],
        count: 1,
      },
      {
        name: "unstaged",
        from: "index",
        to: "working-tree",
        changes: [
          change("README.md", { added: 3, deleted: 1 }),
          change("a.txt", { added: 15, deleted: 5 }),
          change("logo.png", {
            added: null,
            deleted: null,
            binary: true,
            size: 2000,
            old_size: 1000,
          }),
        ],
        count: 3,
      },
      {
        name: "untracked",
        from: "index",
        to: "working-tree",
        changes: [change("new/", { status: "?", added: null, deleted: null, files: 2, size: 30 })],
        count: 1,
      },
    ],
  };
  const inUntrackedDirectory: Schemas["ChangesJson"] = {
    skipped: 0,
    branch: BRANCH,
    commit: null,
    groups: [
      {
        name: "untracked",
        from: "index",
        to: "working-tree",
        changes: [
          change("new/b.txt", { status: "?" }),
          change("new/a.txt", { status: "?", added: 4 }),
        ],
        count: 2,
      },
    ],
  };
  return serve({
    "GET /api/info": () => json(info()),
    "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
    "GET /api/changes": (request) =>
      json(
        new URL(request.url).searchParams.get("path") === "new/" ? inUntrackedDirectory : answer,
      ),
  });
}

/** The View as a Panel holds it: with its parameters, shown as its address, and its title. */
function Changes({ initial }: { initial: Params }) {
  return <InPanel view={ChangesView} kind="changes" params={initial} />;
}

/** A row's text, each icon saying what happened: `modified main.py +10 −2`. */
function rowText(row: HTMLElement): string {
  const copy = row.cloneNode(true) as HTMLElement;
  for (const icon of copy.querySelectorAll("[data-kind]")) {
    icon.replaceWith(` ${icon.getAttribute("data-kind")} `);
  }
  return cells(copy).join(" ").replace(/\s+/g, " ").trim();
}

const rows = () => listRows().map(rowText);

describe("the Changes View", () => {
  it("asks again on Refresh for the changes of its Checkout only", async () => {
    exactRequests(); // a refetch at random would ask for all
    serveChanges();
    const { client } = renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByText("Staged");
    const own = [...KEYS.changes, { clone: "clone-proj" }];
    const untrackedDirectory = [...KEYS.changes, { clone: "clone-proj", path: "new/" }];
    await userEvent.click(screen.getByText("new/"));
    await screen.findByTitle("new/a.txt");
    const others = [
      [...KEYS.changes, { clone: "clone-other" }],
      [...KEYS.changes, { clone: "clone-proj", from: "HEAD", to: "index" }],
      [...KEYS.changes, { clone: "clone-proj", from: "HEAD", to: "index", path: "new/" }],
    ];
    for (const key of others) client.setQueryData(key, {}); // as other Views left them
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(client.getQueryState(own)?.dataUpdateCount).toBe(2));
    await waitFor(() => expect(client.getQueryState(untrackedDirectory)?.dataUpdateCount).toBe(2));
    for (const key of others) expect(client.getQueryState(key)?.isInvalidated).toBe(false);
  });

  it("lists the changes in git's groups, with the branch and totals", async () => {
    serveChanges();
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByText("Staged");
    await expectSettled();
    expect(rows()).toEqual([
      "Total: 4 files +28 −8",
      "Staged modified 1 +10 −2",
      "src/app/ +10 −2",
      "modified main.py +10 −2",
      "Not staged modified 3 +18 −6",
      "modified README.md +3 −1",
      "modified a.txt +15 −5",
      "modified logo.png binary, 1.0 kB → 2.0 kB",
      "Untracked new folder 1 +0 −0",
      "new folder new/ 2 files, 30 B",
    ]);
    // Named once the repositories are in, which may answer after the changes.
    await waitFor(() => expect(screen.getByRole("heading")).toHaveTextContent("Changes: proj"));
    expect(screen.getByRole("button", { name: "Groups" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Compare from: HEAD (main)" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Compare to: Working tree" })).toBeInTheDocument();
    // Its rows stay in one line, so it offers no layout toggle.
    expect(screen.queryByRole("button", { name: "Columns" })).toBeNull();
  });

  it("says how many changes the Server left out, as their paths are not UTF-8", async () => {
    const answer: Schemas["ChangesJson"] = {
      skipped: 2,
      branch: BRANCH,
      commit: null,
      groups: [
        {
          name: "unstaged",
          from: "index",
          to: "working-tree",
          changes: [change("good.txt", { added: 1, deleted: 0 })],
          count: 1,
        },
      ],
    };
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json(answer),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByText("good.txt");
    await expectSettled();
    expect(rows().at(-1)).toBe("2 files not shown: their names are not UTF-8");
  });

  it("says which changes it left out, not that there are none, where it left out all", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ skipped: 1, branch: BRANCH, commit: null, groups: [] }),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByText("1 file not shown: its name is not UTF-8");
    await expectSettled();
    expect(screen.queryByText(/^No .*changes/)).toBeNull();
  });

  it("shows files renamed, copied and conflicted as such, conflicts as unmerged", async () => {
    const groups: Schemas["ChangesJson"]["groups"] = [
      {
        name: "unmerged",
        from: "index",
        to: "working-tree",
        changes: [change("both.txt", { status: "U" })],
        count: 1,
      },
      {
        name: "staged",
        from: "HEAD",
        to: "index",
        changes: [
          change("b.py", { status: "R", orig_path: "a.py" }),
          change("d.py", { status: "C", orig_path: "c.py" }),
        ],
        count: 2,
      },
    ];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ branch: BRANCH, commit: null, groups }),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    expect(await screen.findByRole("row", { name: /Unmerged/ })).toBeInTheDocument();
    expect(screen.getByTitle("b.py renamed from a.py")).toBeInTheDocument();
    expect(screen.getByTitle("d.py copied from c.py")).toBeInTheDocument();
    expect(screen.getByTitle("renamed")).toHaveAttribute("data-kind", "renamed");
    expect(screen.getByTitle("copied")).toHaveAttribute("data-kind", "renamed");
    expect(screen.getByTitle("unmerged")).toHaveAttribute("data-kind", "conflict");
  });

  it("compares Revisions picked or swapped, grouping only HEAD's to the working tree", async () => {
    const requests = serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ branch: BRANCH, commit: null, groups: [] }),
      "GET /api/history": () =>
        json({
          head: "abc",
          branch: "main",
          refs: [{ name: "v1", full: "refs/tags/v1", kind: "tag", commit: "abc" }],
          commits: [],
          next: null,
          found: null,
        }),
    });
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "HEAD", to: "working-tree" }} />,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Swap" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "changes?clone=clone-proj&from=working-tree&to=HEAD",
    );
    expect(screen.queryByRole("button", { name: "Groups" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^Compare to: / }));
    await userEvent.click(await screen.findByRole("option", { name: "v1" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "changes?clone=clone-proj&from=working-tree&to=refs%2Ftags%2Fv1",
    );
    await waitFor(() =>
      expect(screen.getByRole("heading")).toHaveTextContent("Changes: proj, working tree → v1"),
    );
    const asked = requests.filter((request) => new URL(request.url).pathname === "/api/changes");
    expect(new URL(asked.at(-1)?.url ?? "").searchParams.get("to")).toBe("refs/tags/v1");
  });

  it("folds a directory in each group apart", async () => {
    const group = (name: "staged" | "unstaged", path: string) => ({
      name,
      from: name === "staged" ? "HEAD" : "index",
      to: name === "staged" ? "index" : "working-tree",
      changes: [change(path)],
      count: 1,
    });
    serve({
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () =>
        json({
          branch: BRANCH,
          commit: null,
          groups: [group("staged", "src/a.py"), group("unstaged", "src/b.py")],
        }),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByTitle("src/b.py");
    const [staged, unstaged] = screen.getAllByTitle("src/");
    await userEvent.click(staged as HTMLElement);
    expect(screen.queryByTitle("src/a.py")).toBeNull();
    expect(screen.getByTitle("src/b.py")).toBeInTheDocument(); // not staged: still open
    await userEvent.click(unstaged as HTMLElement);
    expect(screen.queryByTitle("src/b.py")).toBeNull();
    expect(JSON.parse(localStorage.getItem("hephaistos.folds.changes") ?? "")).toEqual({
      "clone:clone-proj": { "paths:staged": ["src/"], "paths:unstaged": ["src/"] },
    });
  });

  it("opens an untracked directory, asking for the files in it, and closes a group, kept so", async () => {
    const requests = serveChanges();
    const first = renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    const untrackedDirectory = await screen.findByText("new/");
    await userEvent.click(untrackedDirectory);
    await screen.findByTitle("new/a.txt");
    expect(rows().slice(-3)).toEqual([
      "new folder new/ 2 files, 30 B",
      "added a.txt +4 −0",
      "added b.txt +1 −0",
    ]);
    const asked = requests.map((request) => new URL(request.url).search);
    expect(asked).toContain("?clone=clone-proj&path=new%2F");
    await userEvent.click(screen.getByText("Staged"));
    expect(screen.queryByText("main.py")).toBeNull();
    expect(rows()[1]).toBe("Staged modified 1 +10 −2");
    await userEvent.click(screen.getByText("Staged")); // open again
    await userEvent.click(screen.getByTitle("src/app/"));
    expect(rows().slice(2, 4)).toEqual(["src/app/ +10 −2", "Not staged modified 3 +18 −6"]);
    const before = rows();
    first.unmount();
    // Again: as it was left, for the Checkout's Changes Views, the Diff's apart.
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByTitle("new/a.txt");
    expect(rows()).toEqual(before);
    expect(JSON.parse(localStorage.getItem("hephaistos.folds.changes") ?? "")).toEqual({
      "clone:clone-proj": { "paths:staged": ["src/app/"], opened: ["new/"] },
    });
    expect(localStorage.getItem("hephaistos.folds.diff")).toBeNull();
  });

  it("opens a file's diff as a preview, in its Group or beside it by the middle button", async () => {
    serveChanges();
    const opened: [Address, Opening | undefined][] = [];
    renderWithQueries(
      <OpenViewContext.Provider value={(address, opening) => opened.push([address, opening])}>
        <Changes initial={{ clone: "clone-proj" }} />
      </OpenViewContext.Provider>,
    );
    const name = await screen.findByText("main.py");
    await userEvent.click(name);
    const diff = {
      kind: "diff",
      params: { clone: "clone-proj", from: "HEAD", to: "index", path: "src/app/main.py" },
    };
    await userEvent.pointer({ keys: "[MouseMiddle]", target: name });
    await userEvent.keyboard("{Enter}{Alt>}{Enter}{/Alt}"); // its row focused by the click
    expect(opened).toEqual([
      [diff, { beside: false, preview: true }],
      [diff, { beside: true, preview: true }],
      [diff, { beside: false, preview: true }],
      [diff, { beside: true, preview: true }],
    ]);
    // All of them as one Diff: since HEAD, as the groups show them.
    await userEvent.click(screen.getByRole("button", { name: "Diff of these changes" }));
    expect(opened.at(-1)?.[0]).toEqual({
      kind: "diff",
      params: { clone: "clone-proj", from: "HEAD", to: "working-tree" },
    });
    const row = name.closest("[role=row]") as HTMLElement;
    expect(within(row).getByRole("button")).not.toHaveAttribute("aria-expanded");
    expect(screen.queryByRole("region")).toBeNull();
    expect(screen.getByTitle("binary, modified")).toBeInTheDocument();
  });

  it("marks the file whose diff is shown", async () => {
    serveChanges();
    const diff = { kind: "diff", params: { clone: "clone-proj", from: "HEAD", to: "index" } };
    renderWithQueries(
      <ShownContext
        value={
          new Set([addressText({ ...diff, params: { ...diff.params, path: "src/app/main.py" } })])
        }
      >
        <Changes initial={{ clone: "clone-proj" }} />
      </ShownContext>,
    );
    const shown = (await screen.findByText("main.py")).closest("[data-showing]");
    expect(shown).not.toBeNull();
    expect(document.querySelectorAll("[data-showing]")).toHaveLength(1);
  });

  it("shows a commit's changes under it, opening their diffs in the commit", async () => {
    const hash = "c".repeat(40);
    const person = { name: "Lucas", email: "lucas@example.org", at: "2026-10-13T10:00:00Z" };
    const answer: Schemas["ChangesJson"] = {
      skipped: 0,
      branch: null,
      commit: {
        name: hash,
        commit: {
          hash,
          parents: ["b".repeat(40)],
          subject: "Fix it",
          body: "Why.",
          author: person,
          committer: person,
          refs: [],
          renamed_from: null,
        },
        reachable: false,
        amended_as: "d".repeat(40),
      },
      groups: [
        { name: "changes", from: "b".repeat(40), to: hash, changes: [change("a.txt")], count: 1 },
      ],
    };
    const requests = serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json(answer),
    });
    const opened: [Address, Opening | undefined][] = [];
    renderWithQueries(
      <OpenViewContext.Provider value={(address, opening) => opened.push([address, opening])}>
        <Changes initial={{ clone: "clone-proj", commit: hash }} />
      </OpenViewContext.Provider>,
    );
    await userEvent.click(await screen.findByText("a.txt"));
    const asked = requests.map((request) => new URL(request.url));
    expect(asked.find((url) => url.pathname === "/api/changes")?.search).toBe(
      `?clone=clone-proj&commit=${hash}`,
    );
    expect(opened[0]?.[0]).toEqual({
      kind: "diff",
      params: { clone: "clone-proj", commit: hash, path: "a.txt" },
    });
    await waitFor(() =>
      expect(screen.getByRole("heading")).toHaveTextContent("Changes: proj, ccccccc Fix it"),
    );
    await userEvent.click(screen.getByRole("button", { name: "Diff of these changes" }));
    expect(opened.at(-1)?.[0]).toEqual({
      kind: "diff",
      params: { clone: "clone-proj", commit: hash },
    });
    expect(screen.queryByRole("button", { name: "Groups" })).toBeNull();
    expect(screen.getByText(/^Not on any branch or tag/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Changes in commit ddddddd" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Compare from/ })).toBeNull();
    const header = screen.getByRole("button", { name: /Fix it/ });
    await userEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Why.")).toBeInTheDocument();
    // Other Revisions instead: from its first parent to it, to pick others.
    await userEvent.click(screen.getByRole("button", { name: "Compare with other revisions" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      `changes?clone=clone-proj&from=${"b".repeat(40)}&to=${hash}`,
    );
    expect(screen.getByRole("button", { name: "Compare to: ccccccc" })).toBeInTheDocument();
  });

  it("opens from the rows shown what they are, while those asked for next load", async () => {
    const hash = "c".repeat(40);
    const parent = "b".repeat(40);
    const person = { name: "Lucas", email: "lucas@example.org", at: "2026-10-13T10:00:00Z" };
    const ofCommit: Schemas["ChangesJson"] = {
      skipped: 0,
      branch: null,
      commit: {
        name: hash,
        commit: {
          ...{ hash, parents: [parent], subject: "Fix it", body: "", refs: [] },
          ...{ author: person, committer: person, renamed_from: null },
        },
        reachable: true,
        amended_as: null,
      },
      groups: [{ name: "changes", from: parent, to: hash, changes: [change("a.txt")], count: 1 }],
    };
    const held = new Promise<never>(() => {}); // the comparison asked for next: still loading
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": (request) =>
        new URL(request.url).searchParams.has("commit") ? json(ofCommit) : held,
    });
    const opened: Address[] = [];
    renderWithQueries(
      <OpenViewContext.Provider value={(address) => opened.push(address)}>
        <Changes initial={{ clone: "clone-proj", commit: hash }} />
      </OpenViewContext.Provider>,
    );
    await screen.findByText("a.txt");
    await userEvent.click(screen.getByRole("button", { name: "Compare with other revisions" }));
    expect(screen.getByRole("status")).toHaveTextContent(`from=${parent}&to=${hash}`);
    await userEvent.click(screen.getByText("a.txt")); // dimmed, of the commit
    expect(opened).toEqual([
      { kind: "diff", params: { clone: "clone-proj", commit: hash, path: "a.txt" } },
    ]);
  });

  it("says when git has a commit no longer", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () =>
        json({
          branch: null,
          groups: [],
          commit: { name: "abc1234", commit: null, reachable: false, amended_as: null },
        }),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj", commit: "abc1234" }} />);
    expect(await screen.findByText("abc1234 is no longer in this checkout.")).toBeInTheDocument();
  });

  it("names the commit a gone one was amended as, and marks a merge", async () => {
    const person = { name: "Lucas", email: "lucas@example.org", at: "2026-10-13T10:00:00Z" };
    const merge = {
      hash: "e".repeat(40),
      parents: ["b".repeat(40), "f".repeat(40)],
      subject: "Merge feature",
      body: "",
      author: person,
      committer: person,
      refs: [],
      renamed_from: null,
    };
    const shown = (commit: string) =>
      commit === "abc1234"
        ? { name: commit, commit: null, reachable: false, amended_as: "d".repeat(40) }
        : { name: commit, commit: merge, reachable: true, amended_as: null };
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": (request) =>
        json({
          branch: null,
          groups: [],
          commit: shown(new URL(request.url).searchParams.get("commit") ?? ""),
        }),
    });
    const { unmount } = renderWithQueries(
      <Changes initial={{ clone: "clone-proj", commit: "abc1234" }} />,
    );
    expect(
      await screen.findByText("abc1234 is no longer in this checkout.", { exact: false }),
    ).toHaveTextContent(/Amended as ddddddd/);
    expect(screen.getByRole("button", { name: "Changes in commit ddddddd" })).toBeInTheDocument();
    unmount();
    renderWithQueries(<Changes initial={{ clone: "clone-proj", commit: merge.hash }} />);
    expect(await screen.findByLabelText("Merge commit")).toBeInTheDocument();
  });

  it("shows the changes since HEAD together, as chosen in this browser, also after swapping", async () => {
    const requests = serveChanges();
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await screen.findByText("Staged");
    const groups = () => screen.getByRole("button", { name: "Groups" });
    await userEvent.click(groups());
    // How they show is not what is compared: the address stays, the choice is kept.
    expect(screen.getByRole("status")).toHaveTextContent(/^changes\?clone=clone-proj$/);
    expect(groups()).toHaveAttribute("aria-pressed", "false");
    expect(JSON.parse(localStorage.getItem("hephaistos.changes") ?? "")).toEqual({
      grouped: false,
      nested: false,
    });
    const asked = () =>
      requests.filter((request) => new URL(request.url).pathname === "/api/changes").at(-1)?.url;
    expect(new URL(asked() ?? "").search).toBe("?clone=clone-proj&from=HEAD&to=working-tree");
    await userEvent.click(screen.getByRole("button", { name: "Swap" }));
    expect(screen.getByRole("status")).toHaveTextContent("from=working-tree&to=HEAD");
    expect(screen.queryByRole("button", { name: "Groups" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Swap" }));
    expect(screen.getByRole("status")).toHaveTextContent(/^changes\?clone=clone-proj$/);
    expect(groups()).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(groups());
    expect(await screen.findByText("Staged")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "lines" }));
    expect(screen.getByRole("status")).toHaveTextContent("sort=-lines");
    expect(rows().slice(5, 8)).toEqual([
      "modified a.txt +15 −5",
      "modified README.md +3 −1",
      "modified logo.png binary, 1.0 kB → 2.0 kB",
    ]);
  });

  it("folds all directories at once, in every group, closing untracked directories, not opening them", async () => {
    serveChanges();
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    await userEvent.click(await screen.findByText("new/"));
    await screen.findByTitle("new/a.txt");
    const all = () => screen.getByRole("button", { name: "All directories unfolded" });
    expect(all()).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(all());
    expect(screen.queryByText("main.py")).toBeNull();
    expect(screen.queryByTitle("new/a.txt")).toBeNull();
    expect(screen.getByText("README.md")).toBeInTheDocument(); // the groups stay open
    expect(all()).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(all());
    expect(screen.getByText("main.py")).toBeInTheDocument();
    expect(screen.queryByTitle("new/a.txt")).toBeNull(); // its files not asked for again
    expect(all()).toHaveAttribute("aria-pressed", "true");
  });

  it("folds all directories as a tree too, some folded showing neither way", async () => {
    const group = { name: "changes" as const, from: "HEAD", to: "working-tree", count: 3 };
    const changes = [change("src/a.py"), change("src/app/main.py"), change("b.txt")];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ branch: BRANCH, groups: [{ ...group, changes }] }),
    });
    localStorage.setItem("hephaistos.changes", JSON.stringify({ nested: true }));
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "HEAD", to: "working-tree" }} />,
    );
    await screen.findByText("main.py");
    const all = () => screen.getByRole("button", { name: "All directories unfolded" });
    await userEvent.click(screen.getByText("app/"));
    expect(all()).toHaveAttribute("aria-pressed", "mixed");
    await userEvent.click(all()); // from some folded: all unfolded, as in the Diff
    expect(screen.getByText("main.py")).toBeInTheDocument();
    await userEvent.click(all());
    expect(rows().slice(2)).toEqual(["src/ +2 −0", "modified b.txt +1 −0"]);
  });

  it("nests directories, as chosen in this browser", async () => {
    const group = { name: "changes" as const, from: "HEAD", to: "working-tree", count: 3 };
    const changes = [change("src/a.py"), change("src/app/main.py"), change("b.txt")];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ branch: BRANCH, groups: [{ ...group, changes }] }),
    });
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "HEAD", to: "working-tree" }} />,
    );
    await screen.findByText("Changes");
    expect(rows().slice(2)).toEqual([
      "src/ +1 −0",
      "modified a.py +1 −0",
      "src/app/ +1 −0",
      "modified main.py +1 −0",
      "modified b.txt +1 −0",
    ]);
    const nested = () => screen.getByRole("button", { name: "Directories as a tree" });
    expect(nested()).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(nested());
    expect(rows().slice(2)).toEqual([
      "src/ +2 −0",
      "app/ +1 −0",
      "modified main.py +1 −0",
      "modified a.py +1 −0",
      "modified b.txt +1 −0",
    ]);
    // Each level a step further in, a directory's chevron with it.
    const main = screen.getByText("main.py").closest("[style]");
    expect(main).toHaveStyle({ "--indent": "2" });
    const app = screen.getByText("app/").closest("[role=row]") as HTMLElement;
    expect(app.querySelector("[data-column=square] [style]")).toHaveStyle({ "--indent": "1" });
    expect(JSON.parse(localStorage.getItem("hephaistos.changes") ?? "")).toMatchObject({
      nested: true,
    });
  });

  it("scales the bars to the most lines of any file listed, in untracked directories too", async () => {
    const group = { name: "untracked" as const, from: "index", to: "working-tree", count: 1 };
    const untrackedDirectory = change("new/", {
      status: "?",
      added: null,
      deleted: null,
      files: 2,
    });
    const files = [change("new/a.txt", { added: 4 }), change("new/b.txt", { added: 1 })];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": (request) =>
        json({
          branch: BRANCH,
          groups: [
            new URL(request.url).searchParams.get("path") === "new/"
              ? { ...group, changes: files, count: 2 }
              : { ...group, changes: [untrackedDirectory] },
          ],
        }),
    });
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "index", to: "working-tree" }} />,
    );
    const opened = await screen.findByText("new/");
    await userEvent.click(opened);
    const meter = async (name: string) =>
      ((await screen.findByText(name)).closest("[role=row]") as HTMLElement).querySelector(
        '[style*="--added"]',
      );
    expect(await meter("a.txt")).toHaveStyle({ "--added": "1" });
    expect(await meter("b.txt")).toHaveStyle({ "--added": "0.25" });
    expect(screen.getByText("new/")).toBe(opened); // as it was drawn, though the scale changed
  });

  it("shows one group as a header, which does not close", async () => {
    const group = { name: "changes" as const, from: "HEAD", to: "working-tree", count: 1 };
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () =>
        json({ branch: BRANCH, groups: [{ ...group, changes: [change("a.txt")] }] }),
    });
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "HEAD", to: "working-tree" }} />,
    );
    const header = ownRow(
      (await screen.findByText("Changes")).closest("[role=row]") as HTMLElement,
    );
    expect(within(header).queryByRole("button")).toBeNull();
    await userEvent.click(header);
    expect(rows()).toEqual([
      "Total: 1 file +1 −0",
      "Changes modified 1 +1 −0",
      "modified a.txt +1 −0",
    ]);
  });

  it("lists the files of a lone group folded while there were several", async () => {
    // Not staged was folded beside Staged, whose files were then committed.
    localStorage.setItem(
      "hephaistos.folds.changes",
      JSON.stringify({ "clone:clone-proj": { groups: ["unstaged"] } }),
    );
    const group = { name: "unstaged" as const, from: "index", to: "working-tree", count: 1 };
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () =>
        json({ branch: BRANCH, groups: [{ ...group, changes: [change("a.txt")] }] }),
    });
    renderWithQueries(<Changes initial={{ clone: "clone-proj" }} />);
    expect(await screen.findByText("a.txt")).toBeInTheDocument();
  });

  it("says a removed Worktree is gone, in place of its changes, with its Events", async () => {
    const checkout = { clone: "clone-proj", worktree: "wt-side", gone: "worktree" } as const;
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () =>
        json({ error: "the worktree at ~/side was removed", checkout }, 410),
    });
    const opened: Address[] = [];
    renderWithQueries(
      <OpenViewContext.Provider value={(address) => opened.push(address)}>
        <Changes initial={{ worktree: "wt-side" }} />
      </OpenViewContext.Provider>,
    );
    expect(await screen.findByText(/^The worktree at ~\/side was removed\.$/)).toBeInTheDocument();
    expect(screen.queryByRole("list")).toBeNull();
    expect(screen.queryByRole("button", { name: "Commit history of this checkout" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "The worktree's events" }));
    expect(opened).toEqual([{ kind: "events", params: { worktree: "wt-side" } }]);
  });

  it("keeps saying a Checkout is gone while asking again, e.g. on focus", async () => {
    const checkout = { clone: "clone-proj", worktree: "wt-side", gone: "worktree" } as const;
    const gone = () => json({ error: "the worktree at ~/side was removed", checkout }, 410);
    let answer = (): Response | Promise<Response> => gone();
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => answer(),
    });
    const { client } = renderWithQueries(<Changes initial={{ worktree: "wt-side" }} />);
    await screen.findByText(/was removed/);
    let reply = (_: Response) => {};
    answer = () => new Promise((resolve) => (reply = resolve));
    await askAgain(client); // answered below
    expect(screen.getByText(/was removed/)).toBeInTheDocument();
    expect(screen.queryByText("Loading changes…")).toBeNull();
    expect(screen.queryByRole("list")).toBeNull();
    await act(async () => reply(gone()));
    expect(screen.getByText(/was removed/)).toBeInTheDocument();
  });

  it("notes an error above the table, with the Checkout's Events", async () => {
    const checkout = { clone: "clone-proj", worktree: null, gone: null };
    const error = "the clone at ~/proj is missing (no such directory)";
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ error, checkout }, 404),
    });
    const opened: Address[] = [];
    renderWithQueries(
      <OpenViewContext.Provider value={(address) => opened.push(address)}>
        <Changes initial={{ clone: "clone-proj" }} />
      </OpenViewContext.Provider>,
    );
    expect(
      await screen.findByText(`Cannot show this: ${error}`, { exact: false }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Since HEAD" })).toBeNull(); // shown already
    expect(screen.getByRole("button", { name: "Commit history of this checkout" })).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "The clone's events" }));
    expect(opened).toEqual([{ kind: "events", params: { clone: "clone-proj" } }]);
  });

  it("offers the changes since HEAD when a compared branch is gone", async () => {
    const error =
      "the branch gone does not exist in this clone (git: fatal: Needed a single revision)";
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([repository("proj", [clone("proj")])]),
      "GET /api/changes": () => json({ error }, 400),
    });
    renderWithQueries(
      <Changes initial={{ clone: "clone-proj", from: "refs/heads/gone", to: "HEAD" }} />,
    );
    expect(await screen.findByText(`Cannot show this: ${error}`)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Since HEAD" }));
    expect(screen.getByRole("status")).toHaveTextContent(/^changes\?clone=clone-proj$/);
  });

  it("says when a Checkout is not named", () => {
    serve({ "GET /api/repositories": () => json([]) });
    renderWithQueries(<Changes initial={{}} />);
    expect(screen.getByText(/No checkout/)).toBeInTheDocument();
  });
});
