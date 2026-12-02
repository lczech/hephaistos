import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { forgetKept } from "../../kept";
import { noticeAtom } from "../../notice";
import { exactRequests } from "../../test/fuzz";
import { rowTexts } from "../../test/list";
import {
  clone,
  failing,
  fileEntry,
  info,
  json,
  renderWithQueries,
  repository,
  serve,
} from "../../test/server";
import { expectSettled, InPanel } from "../../test/view";
import type { Params } from "../address";
import { type OpenView, OpenViewContext, ShownContext } from "../opening";
import { bareDir, breadcrumbs, ExplorerView } from "./ExplorerView";
import type { FileEntry } from "./rows";

const entry = fileEntry;

const DISK: Record<string, FileEntry[]> = {
  "/home/me": [entry("proj", { kind: "directory" }), entry(".bashrc"), entry("notes.md")],
  "/home/me/proj": [entry("main.py"), entry("old", { kind: "symlink", target: "gone" })],
};

function serveDisk(): Request[] {
  return serve({
    "GET /api/info": () => json(info()),
    "POST /api/terminals": () => json({ id: "T1", name: "proj" }, 201),
    "GET /api/repositories": () =>
      json([repository("proj", [{ ...clone("proj"), path: "/home/me/proj" }])]),
    "GET /api/files": (request) => {
      const path = new URL(request.url).searchParams.get("path") ?? "";
      const entries = DISK[path];
      if (!entries) {
        return json({ error: `${path}: No such file or directory`, checkout: null }, 404);
      }
      const answer: Schemas["FilesJson"] = {
        path,
        top: null,
        entries,
        count: entries.length,
        skipped: 0,
      };
      return json(answer);
    },
  });
}

function Explorer({ initial = {}, open }: { initial?: Params; open?: OpenView }) {
  const view = <InPanel view={ExplorerView} kind="explorer" params={initial} />;
  return open ? <OpenViewContext value={open}>{view}</OpenViewContext> : view;
}

/** The size cell saying `text`, its amount and unit together, if any. */
const sizeCell = (text: string) =>
  [...document.querySelectorAll("[data-column=size]")].find((cell) => cell.textContent === text) ??
  null;

describe("the Explorer View", () => {
  it("shows the home directory, directories first, hidden entries in italics", async () => {
    serveDisk();
    renderWithQueries(<Explorer />);
    await screen.findByText("notes.md");
    await expectSettled();
    expect(rowTexts()).toEqual(["proj", ".bashrc", "notes.md"]);
    expect(screen.getByRole("heading")).toHaveTextContent("Explorer: me");
    expect(screen.getByText(".bashrc").closest("[data-hidden]")).not.toBeNull();
    expect(screen.getByText(".bashrc").closest("[data-ignored]")).toBeNull(); // not quieter
  });

  it("says how many entries the Server left out, as their names are not UTF-8", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": () => {
        const answer: Schemas["FilesJson"] = {
          path: "/s",
          top: null,
          entries: [entry("good")],
          count: 1,
          skipped: 3,
        };
        return json(answer);
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/s" }} />);
    expect(
      await screen.findByText("3 items not shown: their names are not UTF-8"),
    ).toBeInTheDocument();
    await expectSettled();
    expect(screen.getByText("good")).toBeInTheDocument();
  });

  it("says when it cannot ask for the home directory, as a problem", async () => {
    serve({
      "GET /api/info": () => json({ error: "boom" }, 500),
      "GET /api/repositories": () => json([]),
    });
    renderWithQueries(<Explorer />);
    const said = await screen.findByText("Could not get the home directory.");
    expect(said.className).toMatch(/problem/);
  });

  it("shows the path once the home directory is known, which it names ~", async () => {
    const { promise: known, resolve: answer } = Promise.withResolvers<void>();
    serve({
      "GET /api/info": async () => {
        await known;
        return json(info());
      },
      "GET /api/files": () =>
        json({ path: "/home/me/proj", top: null, entries: DISK["/home/me/proj"], count: 2 }),
      "GET /api/repositories": () => json([]),
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me/proj" }} />);
    await screen.findByText("main.py");
    expect(screen.queryByRole("button", { name: "~" })).toBeNull();
    expect(screen.queryByRole("button", { name: "home" })).toBeNull(); // nor /home/me/proj
    await act(async () => answer());
    expect(await screen.findByRole("button", { name: "~" })).toBeInTheDocument();
  });

  it("drops the chevron of a directory once it is known to show nothing, as VS Code does", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": (request) => {
        const path = new URL(request.url).searchParams.get("path") ?? "";
        const entries = path === "/e" ? [entry("void", { kind: "directory" })] : [];
        return json({ path, top: null, entries, count: entries.length });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/e" }} />);
    const cell = () => screen.getByText("void").closest("[role=row]") as HTMLElement;
    await waitFor(() => expect(cell().querySelector(".lucide-chevron-right")).not.toBeNull());
    await userEvent.click(screen.getByText("void"));
    await waitFor(() => expect(cell().querySelector(".lucide-chevron-right")).toBeNull());
    expect(cell().querySelector(".lucide-folder")).not.toBeNull(); // closed, not open
    // It opens nothing; its only button makes a new Terminal there.
    expect(
      within(cell())
        .queryAllByRole("button", { name: /void/ })
        .map((button) => button.getAttribute("aria-label")),
    ).toEqual(["New terminal in void"]);
    expect(rowTexts()).toEqual(["void"]);
  });

  it("tells a directory pointed at shows nothing, until an invalidation says it may have changed", async () => {
    let inside: FileEntry[] = [];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": (request) => {
        const path = new URL(request.url).searchParams.get("path") ?? "";
        const entries = path === "/e" ? [entry("void", { kind: "directory" })] : inside;
        return json({ path, top: null, entries, count: entries.length });
      },
    });
    const { client } = renderWithQueries(<Explorer initial={{ path: "/e" }} />);
    const chevron = () =>
      screen.getByText("void").closest("[role=row]")?.querySelector(".lucide-chevron-right");
    await waitFor(() => expect(chevron()).not.toBeNull());
    await userEvent.hover(screen.getByText("void"));
    await waitFor(() => expect(chevron()).toBeNull()); // asked for ahead: nothing, not opened
    inside = [entry("new.txt")];
    await act(() => client.invalidateQueries({ queryKey: ["files"] })); // as an invalidation does
    await waitFor(() => expect(chevron()).not.toBeNull());
    await userEvent.click(screen.getByText("void"));
    expect(await screen.findByText("new.txt")).toBeInTheDocument();
  });

  it("shows `.git` quieter, as what git does not track", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": () => {
        const entries = [
          fileEntry(".git", { kind: "directory" }),
          fileEntry(".github", { kind: "directory" }),
        ];
        return json({ path: "/home/me", top: null, entries, count: 2 });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    expect((await screen.findByText(".git")).closest("[data-ignored]")).not.toBeNull();
    expect(screen.getByText(".github").closest("[data-ignored]")).toBeNull();
  });

  it("opens a directory, kept so, and leaves hidden entries out when asked", async () => {
    serveDisk();
    const { unmount } = renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    const proj = await screen.findByText("proj");
    await userEvent.click(proj);
    await screen.findByText("main.py");
    expect(rowTexts()).toEqual(["proj", "main.py", "old", ".bashrc", "notes.md"]);
    expect(screen.getByText("old").closest("span[title]")).toHaveAttribute(
      "title",
      "/home/me/proj/old\nbroken: points to gone",
    );
    await userEvent.click(screen.getByRole("button", { name: "Hidden files" }));
    expect(rowTexts()).toEqual(["proj", "main.py", "old", "notes.md"]);
    unmount();

    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    await screen.findByText("main.py"); // still open
    await userEvent.click(screen.getByRole("button", { name: "Close all folders" }));
    expect(rowTexts()).toEqual(["proj", "notes.md"]);
    await userEvent.click(screen.getByRole("button", { name: "Hidden files" })); // as it was
  });

  it("keeps what the other rows draw as a directory opens", async () => {
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    const notes = await screen.findByText("notes.md");
    await userEvent.click(screen.getByText("proj"));
    await screen.findByText("main.py");
    expect(screen.getByText("notes.md")).toBe(notes);
  });

  it("joins no directory with a Checkout it holds alone, which keeps its own row", async () => {
    const disk: Record<string, FileEntry[]> = {
      "/home/me": [entry("work", { kind: "directory" })],
      "/home/me/work": [entry("proj", { kind: "directory" })],
      "/home/me/work/proj": [entry("main.py")],
    };
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () =>
        json([repository("proj", [{ ...clone("proj"), path: "/home/me/work/proj" }])]),
      "GET /api/files": (request) => {
        const path = new URL(request.url).searchParams.get("path") ?? "";
        const entries = disk[path] ?? [];
        return json({ path, top: null, entries, count: entries.length });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    await userEvent.click(await screen.findByText("work"));
    await waitFor(() => expect(rowTexts()).toEqual(["work", "proj"]));
    await userEvent.click(screen.getByText("proj"));
    await waitFor(() => expect(rowTexts()).toEqual(["work", "proj", "main.py"]));
    await expectSettled();
  });

  it("shows a directory within its root, its path from there, never above", async () => {
    serveDisk();
    const { unmount } = renderWithQueries(
      <Explorer initial={{ path: "/home/me/proj", root: "/home/me" }} />,
    );
    await screen.findByText("main.py");
    await screen.findByRole("button", { name: "me" }); // the bar, once the home directory is known
    const parts = screen.getByRole("button", { name: "me" }).parentElement?.parentElement;
    expect(
      within(parts as HTMLElement)
        .getAllByRole("button")
        .map((part) => part.textContent),
    ).toEqual(["me", "proj"]);
    await userEvent.click(screen.getByRole("button", { name: "me" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "explorer?path=%2Fhome%2Fme&root=%2Fhome%2Fme",
    );
    unmount();
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/etc", root: "/home/me" }} />);
    expect(await screen.findByText("notes.md")).toBeInTheDocument(); // its root instead
  });

  it("opens a new Terminal in a directory from its menu", async () => {
    const requests = serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me", root: "/home/me" }} />);
    fireEvent.contextMenu(await screen.findByText("proj"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Terminal" }));
    await waitFor(() => {
      const created = requests.find((request) => request.method === "POST");
      expect(created?.url).toMatch(/\/api\/terminals$/);
    });
    const created = requests.find((request) => request.method === "POST");
    expect(await created?.clone().json()).toEqual({ directory: "/home/me/proj" });
  });

  it("opens a new Terminal in a directory by its button, here or beside", async () => {
    const requests = serveDisk();
    const open = vi.fn<OpenView>();
    renderWithQueries(<Explorer initial={{ path: "/home/me", root: "/home/me" }} open={open} />);
    const terminal = { kind: "terminal", params: { id: "T1" } };
    const button = await screen.findByRole("button", { name: "New terminal in proj" });
    expect(screen.queryByRole("button", { name: "New terminal in notes.md" })).toBeNull();
    await userEvent.click(button);
    await waitFor(() =>
      expect(open).toHaveBeenCalledWith(terminal, { beside: false, preview: true }),
    );
    fireEvent(button, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    await waitFor(() => expect(open).toHaveBeenCalledTimes(2));
    expect(open).toHaveBeenLastCalledWith(terminal, { beside: true, preview: true });
    // The bar's, in the directory shown.
    await userEvent.click(screen.getByRole("button", { name: "New terminal in this folder" }));
    await waitFor(() => expect(open).toHaveBeenCalledTimes(3));
    const created = requests.filter((request) => request.method === "POST");
    expect(await Promise.all(created.map((request) => request.clone().json()))).toEqual([
      { directory: "/home/me/proj" },
      { directory: "/home/me/proj" },
      { directory: "/home/me" },
    ]);
  });

  it("goes into a directory from its menu, within the same root", async () => {
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me", root: "/home/me" }} />);
    fireEvent.contextMenu(await screen.findByText("proj"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Go into folder" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "explorer?path=%2Fhome%2Fme%2Fproj&root=%2Fhome%2Fme",
    );
    expect(await screen.findByText("main.py")).toBeInTheDocument();
  });

  it("links to the changes and history of the Checkout it shows a directory of", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () =>
        json([repository("me", [{ ...clone("me"), path: "/home/me", resolved_path: "/home/me" }])]),
      "GET /api/files": (request) => {
        const git = new URL(request.url).searchParams.has("fields");
        const entries = DISK["/home/me"] ?? [];
        return json({ path: "/home/me", top: git ? "/home/me" : null, entries, count: 3 });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    expect(await screen.findByRole("button", { name: "Commit history of me" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Changes in me" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Diff of the changes in me" })).toBeInTheDocument();
    // In groups: how it shows, acting on what it shows, other Views.
    const end = screen.getByRole("button", { name: "Refresh" }).parentElement?.parentElement;
    expect(
      [...(end?.children ?? [])].map((group) =>
        [...group.querySelectorAll("button")].map((button) => button.getAttribute("aria-label")),
      ),
    ).toEqual([
      ["Find files and folders by name", "Hidden files"],
      ["Close all folders", "Refresh"],
      [
        "New terminal in this folder",
        "Commit history of me",
        "Changes in me",
        "Diff of the changes in me",
      ],
    ]);
  });

  it("greys out the Checkout's changes where it has none", async () => {
    const served = (fields: Partial<Schemas["CloneJson"]>) =>
      serve({
        "GET /api/info": () => json(info()),
        "GET /api/repositories": () =>
          json([repository("me", [{ ...clone("me", fields), path: "/home/me" }])]),
        "GET /api/files": (request) => {
          const git = new URL(request.url).searchParams.has("fields");
          const entries = DISK["/home/me"] ?? [];
          return json({ path: "/home/me", top: git ? "/home/me" : null, entries, count: 3 });
        },
      });
    const links = ["Changes in me", "Diff of the changes in me"];
    served({ untracked: 2 });
    const { unmount } = renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    for (const name of links) {
      const link = await screen.findByRole("button", { name });
      expect(link).toHaveAttribute("title", `${name}: no changes; 2 untracked`);
      expect(link.className).toMatch(/quiet/);
    }
    unmount();
    served({ unstaged: 1 });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    for (const name of links) {
      expect((await screen.findByRole("button", { name })).className).not.toMatch(/quiet/);
    }
  });

  it("shows a parent by its part of the path in the bar", async () => {
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me/proj" }} />);
    await screen.findByText("main.py");
    // The bar names the home directory once it is known.
    const bar = (await screen.findByRole("button", { name: "~" })).parentElement?.parentElement;
    expect(
      within(bar as HTMLElement)
        .getAllByRole("button")
        .map((part) => part.textContent),
    ).toEqual(["~", "proj"]);
    await userEvent.click(screen.getByRole("button", { name: "~" }));
    expect(screen.getByRole("status")).toHaveTextContent("explorer?path=%2Fhome%2Fme");
    await screen.findByText("notes.md");
  });

  it("colours names by git, its letters spelled out, asking for sizes and times only shown", async () => {
    const git: Record<string, Partial<Schemas["FileEntryJson"]>> = {
      proj: { kind: "directory", changed: true, items: 3 },
      "notes.md": {
        status: "M",
        index: "A",
        working_tree: "M",
        size: 3400,
        modified: "2026-10-13T11:00:00Z",
      },
      ".bashrc": { ignored: true },
    };
    const asked: string[] = [];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": (request) => {
        const query = new URL(request.url).searchParams;
        asked.push(query.getAll("fields").join(","));
        const fields = new Set(query.getAll("fields"));
        const entries = (DISK["/home/me"] ?? []).map((found) => ({
          ...found,
          ...(fields.has("git") ? git[found.name] : {}),
          size: fields.has("size") ? (git[found.name]?.size ?? null) : null,
          items: fields.has("size") ? (git[found.name]?.items ?? null) : null,
          modified: fields.has("modified") ? (git[found.name]?.modified ?? null) : null,
        }));
        return json({ path: "/home/me", top: "/home/me", entries, count: entries.length });
      },
    });
    const { unmount } = renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    await waitFor(() => expect(screen.getByText("notes.md").closest("[data-git]")).not.toBeNull());
    expect(screen.getByText("notes.md").closest("[data-git]")).toHaveAttribute(
      "data-git",
      "modified",
    );
    expect(screen.getByTitle("staged: added; not staged: modified")).toHaveTextContent("M");
    expect(screen.getByTitle("changes below it")).toHaveTextContent("•");
    expect(screen.getByText(".bashrc").closest("[data-ignored]")).not.toBeNull();
    expect(asked).toContain("git");
    expect(asked.filter((fields) => /size|modified/.test(fields))).toEqual([]); // hidden: not asked
    expect(sizeCell("3.4 kB")).toBeNull();
    unmount();

    localStorage.setItem("hephaistos.lists.explorer.hidden", "[]"); // all columns shown
    forgetKept();
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    await waitFor(() => expect(sizeCell("3.4 kB")).not.toBeNull());
    expect(sizeCell("3 items")).not.toBeNull(); // a directory's entries
    expect(asked).toContain("git,size,modified");
  });

  it("keeps git's letters while it asks for a column shown, and names if they fail", async () => {
    const { promise: sized, resolve: answer } = Promise.withResolvers<void>();
    const asked: string[] = [];
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": async (request) => {
        const fields = new URL(request.url).searchParams.getAll("fields");
        asked.push(fields.join(","));
        if (fields.includes("size")) await sized;
        if (fields.includes("modified")) return json({ error: "it broke", checkout: null }, 500);
        const entries = [
          fileEntry("notes.md", fields.includes("git") ? { status: "M", working_tree: "M" } : {}),
        ];
        return json({ path: "/home/me", top: "/home/me", entries, count: 1 });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    const git = () => screen.getByText("notes.md").closest("[data-git]");
    await waitFor(() => expect(git()).not.toBeNull());
    fireEvent.contextMenu(screen.getByText(/^name/));
    await userEvent.click(screen.getByRole("menuitemcheckbox", { name: "size" }));
    // Refetches may ask for the names after it.
    await waitFor(() => expect(asked).toContain("git,size"));
    expect(git()).toHaveAttribute("data-git", "modified"); // while the sizes are asked for
    answer();
    await expectSettled();
    expect(git()).toHaveAttribute("data-git", "modified");
    await userEvent.click(screen.getByRole("menuitemcheckbox", { name: "modified" }));
    await waitFor(() => expect(asked).toContain("git,size,modified"));
    await expectSettled();
    expect(screen.getByText("notes.md")).toBeInTheDocument(); // by the names asked for first
  });

  it("locks a directory it may not list, by the answer's status", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": (request) => {
        const path = new URL(request.url).searchParams.get("path") ?? "";
        if (path === "/home/x/closed") {
          return json({ error: `${path}: Permission denied`, checkout: null }, 403);
        }
        if (path === "/home/x/gone") {
          return json({ error: "not allowed, as it says nothing", checkout: null }, 404);
        }
        const entries = [
          entry("closed", { kind: "directory" }),
          entry("gone", { kind: "directory" }),
        ];
        return json({ path, top: null, entries, count: entries.length });
      },
    });
    renderWithQueries(<Explorer initial={{ path: "/home/x" }} />);
    await userEvent.click(await screen.findByText("closed"));
    await userEvent.click(screen.getByText("gone"));
    await waitFor(() => expect(screen.getAllByText(/^Could not load/)).toHaveLength(2));
    const icon = (name: string) =>
      screen.getByText(name).closest("[data-column]")?.querySelector("svg");
    expect(icon("closed")).toHaveClass("lucide-folder-lock");
    expect(icon("gone")).not.toHaveClass("lucide-folder-lock"); // by its status, not its words
  });

  it("keeps a directory's lock and why, while asking again", async () => {
    const closed = failing("/home/x/closed: Permission denied", 403);
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": (request) => {
        const path = new URL(request.url).searchParams.get("path") ?? "";
        if (path === "/home/x/closed") return closed.route();
        const entries = [entry("closed", { kind: "directory" })];
        return json({ path, top: null, entries, count: entries.length });
      },
    });
    const { client } = renderWithQueries(<Explorer initial={{ path: "/home/x" }} />);
    await userEvent.click(await screen.findByText("closed"));
    await screen.findByText(/^Could not load/);
    const icon = () => screen.getByText("closed").closest("[data-column]")?.querySelector("svg");
    await closed.askAgain(client);
    expect(screen.getByText(/^Could not load/)).toBeInTheDocument();
    expect(icon()).toHaveClass("lucide-folder-lock");
    await closed.answer();
    expect(icon()).toHaveClass("lucide-folder-lock");
  });

  it("asks for what a directory holds once, both ways, when focused or pointed at", async () => {
    exactRequests(); // counts what it asks: after a refetch, pointing at it asks again
    const requests = serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    const proj = await screen.findByText("proj");
    await expectSettled();
    const asked = () =>
      requests
        .map((request) => new URL(request.url))
        .filter((url) => url.searchParams.get("path") === "/home/me/proj")
        .map((url) => url.searchParams.getAll("fields").join(","));
    screen.getByRole("button", { name: /^proj/ }).focus(); // as the keyboard moves to it
    await waitFor(() => expect(asked()).toEqual(["", "git"]));
    await userEvent.hover(proj);
    await userEvent.unhover(proj);
    await userEvent.hover(proj);
    await expectSettled();
    expect(asked()).toEqual(["", "git"]);
  });

  it("says how many more a directory holds than listed, also while finding in it", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () => json([]),
      "GET /api/files": () => {
        const entries = [fileEntry("a.txt"), fileEntry("b.txt")];
        return json({ path: "/home/me", top: null, entries, count: 7 });
      },
      "GET /api/files/paths": () =>
        json({ path: "/home/me", paths: ["a.txt", "b.txt", "c.txt"], stopped: null, limit: null }),
    });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    const more = "5 more not shown (limit: files.max_entries = 2)";
    expect(await screen.findByText(more)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Find files and folders by name" }));
    await userEvent.type(screen.getByRole("textbox", { name: /^Find files/ }), "a");
    await waitFor(() => expect(rowTexts()).toEqual(["a.txt", more]));
  });

  it("offers a changed file's Diff and History, and copies its path from its menu", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () =>
        json([repository("me", [{ ...clone("me"), path: "/home/me", resolved_path: "/home/me" }])]),
      "GET /api/files": (request) => {
        const git = new URL(request.url).searchParams.has("fields");
        const entries = [fileEntry("notes.md", git ? { status: "M", working_tree: "M" } : {})];
        return json({ path: "/home/me", top: git ? "/home/me" : null, entries, count: 1 });
      },
    });
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    renderWithQueries(<Explorer initial={{ path: "/home/me" }} />);
    expect(await screen.findByRole("button", { name: "Diff of notes.md" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Commit history of notes.md" })).toBeInTheDocument();
    fireEvent.contextMenu(screen.getByText("notes.md"));
    const menu = await screen.findByRole("menu", { name: "Actions on notes.md" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Diff", "History", "Copy absolute path", "Copy relative path"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Copy relative path" }));
    expect(writeText).toHaveBeenCalledWith("notes.md");
    expect(noticeAtom.get()).toBe("Copied notes.md");
  });

  it("marks a file whose Diff with the working tree is shown, from wherever", async () => {
    serve({
      "GET /api/info": () => json(info()),
      "GET /api/repositories": () =>
        json([repository("me", [{ ...clone("me"), path: "/home/me", resolved_path: "/home/me" }])]),
      "GET /api/files": (request) => {
        const git = new URL(request.url).searchParams.has("fields");
        const entries = [fileEntry("notes.md"), fileEntry("todo.md")];
        return json({ path: "/home/me", top: git ? "/home/me" : null, entries, count: 2 });
      },
    });
    const shown = new Set([
      "diff?clone=clone-me&from=index&to=working-tree&path=notes.md",
      "diff?clone=clone-me&commit=abc1234&path=todo.md",
    ]);
    renderWithQueries(
      <ShownContext value={shown}>
        <Explorer initial={{ path: "/home/me" }} />
      </ShownContext>,
    );
    await waitFor(() =>
      expect(screen.getByText("notes.md").closest("[data-showing]")).not.toBeNull(),
    );
    expect(screen.getByText("todo.md").closest("[data-showing]")).toBeNull();
  });

  it("says why a Directory cannot be listed", async () => {
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/nowhere" }} />);
    const said = /Could not load: \/nowhere: No such file or directory/;
    expect(await screen.findByText(said)).toBeInTheDocument();
  });

  it("takes a path and a root typed with a final slash as without", async () => {
    serveDisk();
    renderWithQueries(<Explorer initial={{ path: "/home/me/proj/", root: "/home/me/" }} />);
    await screen.findByText("main.py");
    // The bar, once the home directory is known.
    expect(await screen.findByRole("button", { name: "me" })).toHaveAttribute("title", "/home/me");
    expect(screen.getByRole("button", { name: "proj" })).toBeInTheDocument(); // within the root
    expect(bareDir("/")).toBe("/");
    expect(bareDir("//")).toBe("/");
    expect(bareDir("/home/me/proj/../../../etc/")).toBe("/etc"); // not within /home/me/proj
  });

  it("names the breadcrumbs of a path from a limit, by its name", () => {
    expect(breadcrumbs("/home/me/a/b", "/home/me", "/home/me/a")).toEqual([
      ["a", "/home/me/a"],
      ["b", "/home/me/a/b"],
    ]);
    expect(breadcrumbs("/srv/x", "/home/me", "/")[0]).toEqual(["/", "/"]);
  });

  it("names the breadcrumbs of a path from home or the root", () => {
    expect(breadcrumbs("/home/me/a/b", "/home/me")).toEqual([
      ["~", "/home/me"],
      ["a", "/home/me/a"],
      ["b", "/home/me/a/b"],
    ]);
    expect(breadcrumbs("/srv/x", "/home/me")).toEqual([
      ["/", "/"],
      ["srv", "/srv"],
      ["x", "/srv/x"],
    ]);
    expect(breadcrumbs("/home/meadow", "/home/me")[0]).toEqual(["/", "/"]);
  });
});
