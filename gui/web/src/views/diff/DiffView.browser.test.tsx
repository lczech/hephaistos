import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type CSSProperties, useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "../../api/client";
import { diffRows, lineCount } from "../../components/diff/height";
import { holdHighlighters } from "../../components/diff/testing";
import { marked } from "../../test/drawn";
import { config, json, renderWithQueries, serve } from "../../test/server";
import { frames, sleep } from "../../test/view";
import type { Params } from "../address";
import { DiffView } from "./DiffView";
import styles from "./DiffView.module.css";
import { AHEAD } from "./FileSection";

// What the renderer draws, as a browser lays it out: guards against its upgrades, of what the
// GUI counts on but the renderer does not promise.

/** A text of `count` lines, those `changed` in capitals. */
function text(count: number, changed: number[] = []): string {
  const line = (at: number) => (changed.includes(at) ? `LINE ${at}` : `line ${at}`);
  return Array.from({ length: count }, (_, at) => `${line(at + 1)}\n`).join("");
}

/** git's patch of a file, of hunks each changing a line, with 3 lines around it. */
function patchOf(path: string, count: number, changed: number[]): string {
  const hunks = changed.map((at) => {
    const from = Math.max(1, at - 3);
    const to = Math.min(count, at + 3);
    const lines = [];
    for (let line = from; line <= to; line++) {
      lines.push(...(line === at ? [`-line ${line}`, `+LINE ${line}`] : [` line ${line}`]));
    }
    return `@@ -${from},${to - from + 1} +${from},${to - from + 1} @@\n${lines.join("\n")}\n`;
  });
  return `diff --git a/${path} b/${path}\n--- a/${path}\n+++ b/${path}\n${hunks.join("")}`;
}

/** git's patch of a new file. */
function added(path: string, count: number): string {
  const lines = text(count).replace(/^/gm, "+").slice(0, -1);
  return `diff --git a/${path} b/${path}\nnew file mode 100644\n--- /dev/null\n+++ b/${path}\n@@ -0,0 +1,${count} @@\n${lines}`;
}

interface File {
  status: "A" | "M" | "?";
  patch: string;
  old: string | null;
  new: string;
  changed?: number; // lines changed each way, as its list says; 1 unless given
  held?: Promise<void>; // its versions answered once this settles, at once unless given
}

/** A file of 10 lines with two lines added after line 5 and lines 8 and 9 removed, its patch
 * without context, as `git diff -U0` gives it. */
const ZERO: File = {
  status: "M",
  patch: [
    "diff --git a/zero.txt b/zero.txt",
    "--- a/zero.txt",
    "+++ b/zero.txt",
    "@@ -5,0 +6,2 @@",
    "+added a",
    "+added b",
    "@@ -8,2 +9,0 @@",
    "-line 8",
    "-line 9",
    "",
  ].join("\n"),
  old: text(10),
  new: [1, 2, 3, 4, 5, "added a", "added b", 6, 7, 10]
    .map((line) => (typeof line === "number" ? `line ${line}\n` : `${line}\n`))
    .join(""),
};

/** A changed file: its lines changed, of so many, and its two versions. */
function changed(path: string, count: number, lines: number[]): File {
  return {
    status: "M",
    patch: patchOf(path, count, lines),
    old: text(count),
    new: text(count, lines),
    changed: lines.length,
  };
}

/** The Server, answering for these files changed since HEAD; returns the paths whose diffs were asked. */
function serveFiles(files: Record<string, File>): string[] {
  const asked: string[] = [];
  const change = (path: string): Schemas["ChangeJson"] => ({
    path,
    status: files[path]?.status ?? "M",
    orig_path: null,
    added: files[path]?.changed ?? 1,
    deleted: files[path]?.changed ?? 1,
    binary: false,
    size: null,
    old_size: null,
    files: null,
    more_files: false,
  });
  const paths = Object.keys(files);
  const pathOf = (request: Request) => new URL(request.url).searchParams.get("path") ?? "";
  serve({
    "GET /api/repositories": () => json([]), // naming the Checkout in the title
    "GET /api/changes": () =>
      json({
        branch: null,
        groups: [
          {
            name: "changes",
            from: "HEAD",
            to: "working-tree",
            count: paths.length,
            changes: paths.map(change),
          },
        ],
        commit: null,
      }),
    "GET /api/diff": (request) => {
      asked.push(pathOf(request));
      return json({ change: change(pathOf(request)), patch: files[pathOf(request)]?.patch });
    },
    "GET /api/diff/files": async (request) => {
      const file = files[pathOf(request)];
      await file?.held;
      return json({ old: file?.old, new: file?.new });
    },
    "GET /api/diffs": () => {
      const sorted = [...paths].sort();
      const diffs = sorted.map((path) => ({ change: change(path), patch: files[path]?.patch }));
      const texts = Object.fromEntries(sorted.map((path) => [path, files[path]?.new ?? null]));
      return json({ diffs, new: texts, next: null });
    },
    "GET /api/config": () => json(config()),
  });
  return asked;
}

const SINCE_HEAD = { clone: "clone-proj", from: "HEAD", to: "working-tree" };

/** The View, of all files unless of one (`path`), in a Panel of this size. */
function renderDiff(size: CSSProperties, path?: string, at: Params = {}) {
  function Panel() {
    const [params, setParams] = useState<Params>({ ...SINCE_HEAD, ...(path && { path }) });
    const [fragment, setFragment] = useState<Params>(at);
    return (
      <div data-testid="panel" style={size}>
        <DiffView
          params={params}
          setParams={setParams}
          fragment={fragment}
          setFragment={setFragment}
          endTyping={() => {}}
          setTitle={() => {}}
        />
      </div>
    );
  }
  return renderWithQueries(<Panel />);
}

/** The diff of a file, as the renderer's element, once it has drawn lines: empty until then. */
async function drawn(path: string): Promise<HTMLElement> {
  return waitFor(
    () => {
      const diff = screen.getByRole("region", { name: path }).querySelector("diffs-container");
      if (!(diff instanceof HTMLElement)) throw new Error(`${path}: not given to the renderer`);
      if (!diff.shadowRoot?.querySelector("[data-line]"))
        throw new Error(`${path}: no lines drawn`);
      expect(diff.getBoundingClientRect().height).toBeGreaterThan(0);
      return diff;
    },
    { timeout: 10_000 },
  );
}

/** The element that scrolls the stack holding this section (or what is in it). */
function scrollerOf(element: Element): HTMLElement {
  return element.parentElement?.closest("[class*=diff]") as HTMLElement;
}

/**
 * Once each of these files near the scrolled area (`AHEAD`) was asked for and, unless folded,
 * drawn, and which are near, and how high, stayed so over two frames: then their places are
 * final, so no other file comes near, e.g. after folding one.
 */
async function nearAsked(asked: string[], paths: string[]): Promise<void> {
  // The files near, each with its height; throws until each was asked for and drawn.
  const near = () => {
    const sections = paths.map((name) => screen.getByRole("region", { name }));
    const view = scrollerOf(sections[0] as HTMLElement).getBoundingClientRect();
    const ahead = Number.parseFloat(AHEAD);
    return sections.flatMap((section, at) => {
      const { top, bottom, height } = section.getBoundingClientRect();
      if (bottom < view.top - ahead || top > view.bottom + ahead) return [];
      expect(asked).toContain(paths[at]);
      const folded = section.querySelector("[aria-expanded=false]") !== null;
      if (!folded) expect(section.querySelector("diffs-container")).not.toBeNull();
      return [[paths[at], height]];
    });
  };
  await waitFor(
    async () => {
      const before = near();
      await frames(2);
      expect(near()).toEqual(before);
    },
    { timeout: 10_000 },
  );
}

/**
 * One file's diff once the renderer has drawn it: its element.
 * The first in a file loads the renderer and its highlighter, slow while other tests run too:
 * its test is given `FIRST_DRAWN` to wait.
 */
async function drawnAlone(path: string): Promise<HTMLElement> {
  return waitFor(
    () => {
      const diff = screen.getByRole("region", { name: path }).querySelector("diffs-container");
      if (!(diff instanceof HTMLElement)) throw new Error(`${path}: not drawn`);
      expect(diff.getBoundingClientRect().height).toBeGreaterThan(0);
      return diff;
    },
    { timeout: FIRST_DRAWN - 5_000 },
  );
}

/** How long the first test of this file may take, which draws the first diff. */
const FIRST_DRAWN = 30_000;

/** The find bar's count: `3 of 12`. */
const count = () => screen.getByLabelText("Find", { selector: "search" }).querySelector("output");

/**
 * Where finding stands, for the message of a test that failed: the count, the matches
 * highlighted, the files drawn and how far the stack is scrolled; so that a failure seen once,
 * e.g. in CI, tells what the test saw.
 */
function findState(scroller: HTMLElement): string {
  // Each diff drawn by its file, all `.txt` here: the row of an untracked one, else its section.
  const drawnNames = [...scroller.querySelectorAll("diffs-container")].map((diff) => {
    const row = diff.closest("[role=row]");
    const name = row?.textContent?.match(/\S+?\.txt/)?.[0];
    return name ?? diff.closest("section[aria-label]")?.getAttribute("aria-label");
  });
  const highlighted = (name: string) => CSS.highlights.get(name)?.size ?? 0;
  return [
    `count "${count()?.textContent}"`,
    `current ${highlighted("hephaistos-found-current")}, found ${highlighted("hephaistos-found")}`,
    `drawn [${drawnNames.join(", ")}]`,
    `scrolled ${scroller.scrollTop} of ${scroller.scrollHeight - scroller.clientHeight}`,
  ].join("; ");
}

describe("finding in a file's diff", () => {
  // A change every 10 lines: a stack of hunks far longer than the Panel.
  const MANY = changed(
    "f.txt",
    300,
    Array.from({ length: 28 }, (_, at) => 20 + at * 10),
  );

  it("marks the matches drawn, the current one apart", { timeout: FIRST_DRAWN }, async () => {
    serveFiles({ "f.txt": MANY });
    renderDiff({ width: 1000, height: 600 }, "f.txt", { find: "LINE", case: "1" });
    const diff = await drawnAlone("f.txt");
    await waitFor(() => expect(count()).toHaveTextContent("1 of 28"));
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["LINE"]));
    // Its line too, as the renderer marks lines selected: side by side, its row.
    const selected = diff.shadowRoot?.querySelectorAll("[data-line][data-selected-line]") ?? [];
    expect([...selected].map((line) => line.textContent)).toEqual(["line 20", "LINE 20"]);
    // The others drawn, those near it: not all of them, far further down.
    const others = marked("hephaistos-found");
    expect(others.length).toBeGreaterThan(0);
    expect(others.length).toBeLessThan(27);
    expect(new Set(others)).toEqual(new Set(["LINE"]));
  });

  it("brings a match it steps to into view, also one not drawn yet", async () => {
    serveFiles({ "f.txt": MANY });
    renderDiff({ width: 1000, height: 600 }, "f.txt", { find: "LINE 290", case: "1" });
    await drawnAlone("f.txt");
    const scroller = scrollerOf(screen.getByRole("region", { name: "f.txt" }));
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["LINE 290"]));
    // Drawn a little ahead of the view: in it once scrolled.
    await waitFor(() => {
      const [range] = [...(CSS.highlights.get("hephaistos-found-current") ?? [])] as Range[];
      const line = range?.getBoundingClientRect();
      const view = scroller.getBoundingClientRect();
      expect(line?.top).toBeGreaterThan(view.top);
      expect(line?.bottom).toBeLessThan(view.bottom);
    });
  });

  it("counts collapsed lines once expanded", async () => {
    // `line 2` alone: before the hunk at 20, in the lines collapsed above it.
    serveFiles({ "f.txt": changed("f.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 600 }, "f.txt", { find: "line 2", word: "1" });
    const diff = await drawnAlone("f.txt");
    await waitFor(() => expect(count()).toHaveTextContent("No results"));
    const separator = diff.shadowRoot?.querySelector<HTMLElement>("[data-expand-button]");
    separator?.click();
    await waitFor(() => expect(count()).toHaveTextContent("1 of 1"));
    // Unchanged, on both sides.
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["line 2", "line 2"]));
  });
});

describe("finding in a file's diff, its lines moved", () => {
  // Two lines added before line 10: line 12 is 14 in the new version.
  const MOVED: File = {
    status: "M",
    patch: [
      "diff --git a/m.txt b/m.txt",
      "--- a/m.txt",
      "+++ b/m.txt",
      "@@ -7,6 +7,8 @@",
      ...[7, 8, 9].map((at) => ` line ${at}`),
      "+added 1",
      "+added 2",
      ...[10, 11, 12].map((at) => ` line ${at}`),
      "",
    ].join("\n"),
    old: text(20),
    new: text(20).replace("line 10\n", "added 1\nadded 2\nline 10\n"),
  };

  it("marks a match on an unchanged line on both sides, or once inline", async () => {
    serveFiles({ "m.txt": MOVED });
    renderDiff({ width: 1000, height: 600 }, "m.txt", { find: "line 12", word: "1" });
    await drawnAlone("m.txt");
    await waitFor(() => expect(count()).toHaveTextContent("1 of 1"));
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["line 12", "line 12"]));
    const panel = screen.getByTestId("panel");
    await act(async () => {
      panel.style.width = "500px"; // inline
      await frames(2);
    });
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["line 12"]));
  });
});

describe("finding in a file's diff, ended", () => {
  it("takes its marks away once closed", async () => {
    serveFiles({ "f.txt": changed("f.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 600 }, "f.txt", { find: "LINE", case: "1" });
    await drawnAlone("f.txt");
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual(["LINE"]));
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual([]));
    expect(marked("hephaistos-found")).toEqual([]);
  });

  it("takes the marks of a file away once it folds, in a stack", async () => {
    serveFiles({ "a.txt": changed("a.txt", 40, [20]), "b.txt": changed("b.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "LINE", case: "1" });
    await drawn("a.txt");
    await drawn("b.txt");
    await waitFor(() => expect(marked("hephaistos-found")).toEqual(["LINE"])); // b's, a's current
    await userEvent.click(within(screen.getByRole("region", { name: "a.txt" })).getByText("a.txt"));
    await waitFor(() => expect(marked("hephaistos-found-current")).toEqual([]));
    expect(marked("hephaistos-found")).toEqual(["LINE"]); // b's, still drawn
  });
});

describe("finding in all files' diffs", () => {
  it("brings a match it steps to into view, in a file not drawn yet", async () => {
    // Far longer than the Panel, each file: the last far below, not drawn yet.
    const names = ["a", "b", "c", "d", "e", "f"].map((name) => `${name}.txt`);
    const lines = Array.from({ length: 28 }, (_, at) => 20 + at * 10);
    serveFiles(Object.fromEntries(names.map((name) => [name, changed(name, 300, lines)])));
    // Each file's first change: the first match near the top, so the view stays there.
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "LINE 20", case: "1", word: "1" });
    await drawn("a.txt");
    await waitFor(() => expect(count()).toHaveTextContent("1 of 6"));
    const field = screen.getByRole("textbox", { name: "Find in the diff" });
    await userEvent.click(field);
    expect(
      screen.getByRole("region", { name: "f.txt" }).querySelector("diffs-container"),
    ).toBeNull();
    await userEvent.keyboard("{Shift>}{Enter}{/Shift}"); // round, to the last
    expect(count()).toHaveTextContent("6 of 6");
    const scroller = scrollerOf(screen.getByRole("region", { name: "a.txt" }));
    const file = screen.getByRole("region", { name: "f.txt" });
    await waitFor(
      () => {
        const [range] = [...(CSS.highlights.get("hephaistos-found-current") ?? [])] as Range[];
        expect(range?.toString()).toBe("LINE 20");
        expect(
          file.contains(
            range?.startContainer.getRootNode() instanceof ShadowRoot
              ? (range.startContainer.getRootNode() as ShadowRoot).host
              : null,
          ),
        ).toBe(true);
        const line = range?.getBoundingClientRect();
        const view = scroller.getBoundingClientRect();
        expect(line?.top).toBeGreaterThan(view.top);
        expect(line?.bottom).toBeLessThan(view.bottom);
      },
      { timeout: 10_000 },
    );
  });
});

describe("finding in all files' diffs, a file above coming late", () => {
  it("keeps a match it brought into view, once a file above it is drawn", async () => {
    const names = ["a", "b", "c", "d", "e", "f"].map((name) => `${name}.txt`);
    const lines = Array.from({ length: 28 }, (_, at) => 20 + at * 10);
    const files = Object.fromEntries(names.map((name) => [name, changed(name, 300, lines)]));
    const { promise: held, resolve: answer } = Promise.withResolvers<void>();
    // The versions of e, above f and near it, come only once f is drawn: until then, e waits.
    files["e.txt"] = { ...changed("e.txt", 300, lines), held };
    serveFiles(files);
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "LINE 20", case: "1", word: "1" });
    await drawn("a.txt");
    await waitFor(() => expect(count()).toHaveTextContent("1 of 6"));
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Shift>}{Enter}{/Shift}"); // round, to the last
    expect(count()).toHaveTextContent("6 of 6");
    const scroller = scrollerOf(screen.getByRole("region", { name: "a.txt" }));
    const file = screen.getByRole("region", { name: "f.txt" });
    // The current match, drawn in f and within the scrolled area.
    const inView = () => {
      const [range] = [...(CSS.highlights.get("hephaistos-found-current") ?? [])] as Range[];
      expect(range?.toString(), findState(scroller)).toBe("LINE 20");
      const host = range?.startContainer.getRootNode();
      expect(file.contains(host instanceof ShadowRoot ? host.host : null)).toBe(true);
      const line = range?.getBoundingClientRect();
      const view = scroller.getBoundingClientRect();
      expect(line?.top, findState(scroller)).toBeGreaterThan(view.top);
      expect(line?.bottom, findState(scroller)).toBeLessThan(view.bottom);
    };
    await waitFor(inView, { timeout: 10_000 });
    expect(
      screen.getByRole("region", { name: "e.txt" }).querySelector("diffs-container"),
    ).toBeNull();
    act(() => answer());
    const diff = await drawn("e.txt");
    // Its place let go, as the browser laid out its lines.
    await waitFor(() => expect(diff.parentElement).not.toHaveClass(styles.holding ?? ""));
    await frames(2);
    inView();
  });
});

describe("finding in untracked files' diffs", () => {
  it("brings a match it steps to into view, in a file whose row is not drawn yet", async () => {
    const untracked = Array.from({ length: 30 }, (_, at) => `u${String(at).padStart(2, "0")}.txt`);
    serveFiles({
      "a.txt": changed("a.txt", 10, [5]),
      ...Object.fromEntries(
        untracked.map((path) => [
          path,
          { status: "?", patch: added(path, 10), old: null, new: text(10) },
        ]),
      ),
    });
    // Stepped to while the renderer's highlighters start, nothing drawn: as when the View opens.
    const highlighters = holdHighlighters();
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "line 7", case: "1", word: "1" });
    await userEvent.click(await screen.findByRole("button", { name: "Show all" }));
    await waitFor(() => expect(count()).toHaveTextContent("1 of 31"), { timeout: 10_000 });
    expect(screen.queryByText("u29.txt")).toBeNull(); // far below, not drawn
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Shift>}{Enter}{/Shift}"); // round, to the last
    expect(count()).toHaveTextContent("31 of 31");
    await screen.findByText("u29.txt"); // its row brought into view, drawn
    highlighters.start();
    const scroller = scrollerOf(screen.getByRole("region", { name: "a.txt" }));
    await waitFor(
      () => {
        const [range] = [...(CSS.highlights.get("hephaistos-found-current") ?? [])] as Range[];
        const state = findState(scroller);
        expect(range?.toString(), state).toBe("line 7");
        const root = range?.startContainer.getRootNode();
        const host = root instanceof ShadowRoot ? root.host : range?.startContainer;
        expect(host?.parentElement?.closest("[role=row]")?.textContent, state).toContain("u29.txt");
        const line = range?.getBoundingClientRect();
        const view = scroller.getBoundingClientRect();
        expect(line?.top, state).toBeGreaterThan(view.top);
        expect(line?.bottom, state).toBeLessThan(view.bottom);
      },
      { timeout: 10_000 },
    );
  });
});

describe("finding in an untracked file's diff, stepped through", () => {
  it("brings each match into view, also after the file was scrolled far away", async () => {
    const untracked = Array.from({ length: 30 }, (_, at) => `u${String(at).padStart(2, "0")}.txt`);
    // Its matches far apart: the second below the first by more than the Panel.
    const twice = `diff --git a/u29.txt b/u29.txt\nnew file mode 100644\n--- /dev/null\n+++ b/u29.txt\n@@ -0,0 +1,80 @@\n${Array.from({ length: 80 }, (_, at) => `+${at === 5 || at === 70 ? "MATCH" : `line ${at}`}`).join("\n")}`;
    serveFiles({
      "a.txt": changed("a.txt", 10, [5]),
      ...Object.fromEntries(
        untracked.map((path) => [
          path,
          {
            status: "?",
            patch: path === "u29.txt" ? twice : added(path, 10),
            old: null,
            new: text(10),
          },
        ]),
      ),
    });
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "MATCH", case: "1" });
    await drawn("a.txt");
    await userEvent.click(await screen.findByRole("button", { name: "Show all" }));
    await waitFor(() => expect(count()).toHaveTextContent("1 of 2"), { timeout: 10_000 });
    const scroller = scrollerOf(screen.getByRole("region", { name: "a.txt" }));
    const current = () => [...(CSS.highlights.get("hephaistos-found-current") ?? [])][0] as Range;
    const inView = () => {
      const line = current()?.getBoundingClientRect();
      const view = scroller.getBoundingClientRect();
      expect(line?.top).toBeGreaterThan(view.top);
      expect(line?.bottom).toBeLessThan(view.bottom);
    };
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Enter}{Enter}"); // round to the first again, as found
    await waitFor(inView, { timeout: 10_000 });
    scroller.scrollTop = 0; // far from it: its file no longer drawn
    await waitFor(() => expect(screen.queryByText("u29.txt")).toBeNull());
    await userEvent.keyboard("{Enter}");
    expect(count()).toHaveTextContent("2 of 2");
    await waitFor(inView, { timeout: 10_000 });
  });
});

describe("finding in an untracked file's diff, scrolled away and back", () => {
  it("leaves the page where it is scrolled to as the file is drawn again", async () => {
    const untracked = Array.from({ length: 30 }, (_, at) => `u${String(at).padStart(2, "0")}.txt`);
    const match = `diff --git a/u29.txt b/u29.txt\nnew file mode 100644\n--- /dev/null\n+++ b/u29.txt\n@@ -0,0 +1,40 @@\n${Array.from({ length: 40 }, (_, at) => `+${at === 10 ? "MATCH" : `line ${at}`}`).join("\n")}`;
    serveFiles({
      "a.txt": changed("a.txt", 10, [5]),
      ...Object.fromEntries(
        untracked.map((path) => [
          path,
          {
            status: "?",
            patch: path === "u29.txt" ? match : added(path, 10),
            old: null,
            new: text(10),
          },
        ]),
      ),
    });
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "MATCH", case: "1" });
    await drawn("a.txt");
    await userEvent.click(await screen.findByRole("button", { name: "Show all" }));
    await waitFor(() => expect(count()).toHaveTextContent("1 of 1"), { timeout: 10_000 });
    const scroller = scrollerOf(screen.getByRole("region", { name: "a.txt" }));
    const current = () => [...(CSS.highlights.get("hephaistos-found-current") ?? [])][0] as Range;
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Enter}"); // stepped to, in a file not drawn yet: brought into view
    await waitFor(
      () => {
        const line = current()?.getBoundingClientRect();
        expect(line?.top).toBeGreaterThan(scroller.getBoundingClientRect().top);
        expect(line?.bottom).toBeLessThan(scroller.getBoundingClientRect().bottom);
      },
      { timeout: 10_000 },
    );
    const found = scroller.scrollTop;
    scroller.scrollTop = 0; // far from it: its file no longer drawn
    await waitFor(() => expect(screen.queryByText("u29.txt")).toBeNull());
    // Back to where its file is drawn again, the match below the view.
    const back = found - scroller.clientHeight * 0.8;
    scroller.scrollTop = back;
    await waitFor(() => expect(screen.queryByText("u29.txt")).not.toBeNull());
    await frames(20);
    expect(Math.abs(scroller.scrollTop - back)).toBeLessThan(2);
  });
});

describe("finding in all files' diffs, counted", () => {
  it("the same wherever it is scrolled to", async () => {
    // Changes every 20 lines, longer than the Panel: each with `line` in 7 of the lines of
    // its patch a change, 14 changes, and its other lines.
    const names = ["a", "b", "c", "d", "e", "f"].map((name) => `${name}.txt`);
    const lines = Array.from({ length: 14 }, (_, at) => 10 + at * 20);
    serveFiles(Object.fromEntries(names.map((name) => [name, changed(name, 300, lines)])));
    renderDiff({ width: 1000, height: 600 }, undefined, { find: "line", case: "1" });
    await drawn("a.txt");
    await waitFor(() => expect(count()).toHaveTextContent("1 of 588"));
    await userEvent.click(screen.getByRole("textbox", { name: "Find in the diff" }));
    await userEvent.keyboard("{Shift>}{Enter}{/Shift}"); // round, to the last, far below
    await drawn("f.txt");
    await sleep(1000); // as the files it passed are drawn
    expect(count()).toHaveTextContent("588 of 588");
  });
});

describe("the renderer draws a diff", () => {
  it("as high as its place was held", async () => {
    const files: Record<string, File> = {
      "new.txt": { status: "A", patch: added("new.txt", 20), old: null, new: text(20) },
      "middle.txt": changed("middle.txt", 40, [20]),
      "two.txt": changed("two.txt", 40, [10, 30]),
      "start.txt": changed("start.txt", 40, [2]),
      "end.txt": changed("end.txt", 40, [39]),
      "whole.txt": changed("whole.txt", 7, [4]),
      // A line alone between hunks, and at the start: shown, not collapsed.
      "alone.txt": changed("alone.txt", 40, [5, 13]),
      "zero.txt": ZERO,
    };
    serveFiles(files);
    const look = { split: true, wrap: false, whole: false };
    renderDiff({ width: 1000, height: 3000 });
    for (const [path, file] of Object.entries(files)) {
      const body = await drawn(path);
      // The place held for it, as `FileBody` sizes it.
      const known = file.status === "A" ? undefined : lineCount(file.new);
      const { rows, separators, ends } = diffRows(file.patch, look, known);
      const held = document.createElement("div");
      held.className = styles.waiting ?? "";
      held.style.cssText = `--rows: ${rows}; --separators: ${separators}; --ends: ${ends}`;
      body.after(held);
      expect(body.getBoundingClientRect().height, path).toBe(held.getBoundingClientRect().height);
      held.remove();
    }
  });

  it("only once its highlighters have started, its place held until then, untracked too", async () => {
    const highlighters = holdHighlighters();
    const untracked = ["u0.txt", "u1.txt", "u2.txt"];
    serveFiles({
      "a.txt": changed("a.txt", 40, [20]),
      ...Object.fromEntries(
        untracked.map((path) => [
          path,
          { status: "?", patch: added(path, 10), old: null, new: text(10) },
        ]),
      ),
    });
    renderDiff({ width: 1000, height: 3000 });
    await userEvent.click(await screen.findByRole("button", { name: "Show all" }));
    // What holds the place of each diff, around the renderer's element.
    const places = () =>
      [...document.querySelectorAll("diffs-container")].map((diff) =>
        Math.round(diff.parentElement?.getBoundingClientRect().height ?? 0),
      );
    // Each diff given to the renderer, which draws none of them yet.
    await waitFor(() => {
      expect(document.querySelectorAll("diffs-container")).toHaveLength(1 + untracked.length);
    });
    const waiting = places();
    highlighters.start();
    await drawn("a.txt");
    await waitFor(() => {
      const diffs = screen
        .getByRole("region", { name: "Untracked" })
        .querySelectorAll("diffs-container");
      const drawnLines = [...diffs].filter((diff) => diff.shadowRoot?.querySelector("[data-line]"));
      expect(drawnLines).toHaveLength(untracked.length);
    });
    expect(waiting).toEqual(places());
  });

  it("letting go of its place once drawn, also a place higher than the diff", async () => {
    const highlighters = holdHighlighters();
    serveFiles({ "a.txt": changed("a.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 3000 });
    // What holds the place of the diff, around the renderer's element, which draws nothing yet.
    const place = await waitFor(() => {
      const diff = document.querySelector("diffs-container");
      if (!(diff?.parentElement instanceof HTMLElement))
        throw new Error("not given to the renderer");
      return diff.parentElement;
    });
    // Held higher than the diff is drawn: as if its estimate were off.
    place.style.setProperty("--rows", "1000");
    const high = place.getBoundingClientRect().height;
    highlighters.start();
    const diff = await drawn("a.txt");
    await waitFor(() => {
      expect(place.getBoundingClientRect().height).toBe(diff.getBoundingClientRect().height);
    });
    expect(diff.getBoundingClientRect().height).toBeLessThan(high / 2);
  });

  it("holding its place until its drawn lines are laid out", async () => {
    // The sizes ResizeObserver reports of the elements of the renderer, held back until let
    // through, then passed on as they come: more than one observer watches the diff, and the first
    // report of one may come after the others were let through.
    const held: (() => void)[] = [];
    let holding = true;
    const Observer = globalThis.ResizeObserver;
    vi.stubGlobal(
      "ResizeObserver",
      class extends Observer {
        constructor(callback: ResizeObserverCallback) {
          super((entries, observer) => {
            const diffs = entries.filter((entry) => entry.target.localName === "diffs-container");
            const others = entries.filter((entry) => !diffs.includes(entry));
            if (others.length > 0) callback(others, observer);
            if (diffs.length === 0) return;
            if (holding) held.push(() => callback(diffs, observer));
            else callback(diffs, observer);
          });
        }
      },
    );
    serveFiles({ "a.txt": changed("a.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 3000 });
    const diff = await drawn("a.txt");
    await waitFor(() => expect(held).not.toHaveLength(0));
    await act(async () => {}); // all React was told so far, done
    expect(diff.parentElement).toHaveClass(styles.holding ?? "");
    act(() => {
      holding = false;
      for (const report of held.splice(0)) report();
    });
    await waitFor(() => expect(diff.parentElement).not.toHaveClass(styles.holding ?? ""));
  });

  it("only as it comes near in the element that scrolls", async () => {
    const files = Object.fromEntries(
      Array.from({ length: 30 }, (_, at) => [`f${at}.txt`, changed(`f${at}.txt`, 40, [20])]),
    );
    const asked = serveFiles(files);
    renderDiff({ width: 1000, height: 600 });
    await drawn("f0.txt");
    expect(asked).not.toContain("f29.txt");
    screen.getByRole("region", { name: "f29.txt" }).scrollIntoView();
    await drawn("f29.txt");
  });

  it("folded when scrolled past its top, keeping its header where it was", async () => {
    // Files enough below it to stay scrolled so once it is folded.
    const below = Array.from({ length: 10 }, (_, at) => [
      `b${at}.txt`,
      changed(`b${at}.txt`, 40, [20]),
    ]);
    const asked = serveFiles({
      "a.txt": changed("a.txt", 400, [100, 200, 300]),
      ...Object.fromEntries(below),
    });
    renderDiff({ width: 1000, height: 600 });
    const body = await drawn("a.txt");
    body.scrollIntoView({ block: "center" }); // its header stuck at the top
    const section = screen.getByRole("region", { name: "a.txt" });
    const header = section.firstElementChild as HTMLElement;
    const top = header.getBoundingClientRect().top;
    expect(section.getBoundingClientRect().top).toBeLessThan(top);
    await userEvent.click(within(section).getByRole("button", { name: "Diff of a.txt" }));
    // Scrolled by whole pixels: within half of one, as Firefox keeps the half pixel of a position
    // centred (`scrollIntoView`) when set to a whole one.
    expect(Math.abs(header.getBoundingClientRect().top - top)).toBeLessThanOrEqual(0.5);
    // The files folding brought near, before the test ends.
    await nearAsked(asked, ["a.txt", ...below.map(([path]) => path as string)]);
  });

  it("in a directory with its header above the file's, both stuck at the top", async () => {
    const below = Array.from({ length: 10 }, (_, at) => [
      `src/app/b${at}.txt`,
      changed(`src/app/b${at}.txt`, 40, [20]),
    ]);
    serveFiles({
      "src/app/a.txt": changed("src/app/a.txt", 400, [100, 200, 300]),
      ...Object.fromEntries(below),
    });
    renderDiff({ width: 1000, height: 600 });
    const body = await drawn("src/app/a.txt");
    body.scrollIntoView({ block: "center" });
    const file = screen.getByRole("region", { name: "src/app/a.txt" });
    const directory = screen.getByRole("region", { name: "src/app/" });
    const scroller = scrollerOf(directory);
    const directoryHeader = directory.firstElementChild as HTMLElement;
    const header = file.firstElementChild as HTMLElement;
    const box = (element: Element) => element.getBoundingClientRect();
    expect(box(directory).top).toBeLessThan(box(scroller).top); // scrolled into it
    expect(box(directoryHeader).top).toBeCloseTo(box(scroller).top, 0);
    expect(box(header).top).toBeCloseTo(box(directoryHeader).bottom, 0);
    expect([box(header).left, box(header).right]).toEqual([
      box(directoryHeader).left,
      box(directoryHeader).right,
    ]);
  });

  it("inline in a narrow Panel, and as it was while hidden", async () => {
    serveFiles({ "a.txt": changed("a.txt", 40, [20]) });
    renderDiff({ width: 1000, height: 600 });
    await drawn("a.txt");
    // Found anew each time, as the renderer may start anew, e.g. with another line height.
    const style = () =>
      screen
        .getByRole("region", { name: "a.txt" })
        .querySelector("diffs-container")
        ?.shadowRoot?.querySelector("pre")?.dataset.diffType;
    expect(style()).toBe("split");
    const panel = screen.getByTestId("panel");
    const resize = (change: Partial<CSSStyleDeclaration>) =>
      act(async () => {
        Object.assign(panel.style, change);
        await frames(2);
      });
    await resize({ width: "500px" });
    await waitFor(() => expect(style()).not.toBe("split"));
    await resize({ width: "1000px" });
    await waitFor(() => expect(style()).toBe("split"));
    await resize({ display: "none" }); // e.g. in a tab not shown: not drawn anew
    await resize({ display: "" });
    expect(style()).toBe("split");
  });
});
