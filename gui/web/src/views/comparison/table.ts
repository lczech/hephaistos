import { type ExpandedState, functionalUpdate, type SortingState } from "@tanstack/react-table";
import { type ChangesQuery, useChangesWithin } from "../../api/queries";
import { foldedBy, unfolding, withFolded } from "../../components/files/folds";
import { useListLayout } from "../../components/list/kept";
import { useList } from "../../components/list/table";
import { note, noteId } from "../../components/list/tree";
import { skippedText } from "../../text";
import { changesColumns, linesWidth } from "./columns";
import { type Folds, partFolded, withPart } from "./folds";
import {
  type Change,
  changedLines,
  type Entry,
  entries,
  entryId,
  type Group,
  isUntrackedDirectory,
  type Within,
} from "./rows";

interface Options {
  query: ChangesQuery; // the groups', to ask for the files in untracked directories
  groups: Group[];
  sorted: SortingState;
  onSortedChange: (sorted: SortingState) => void;
  ungrouped?: boolean; // the groups' rows without a row for each group
  nested?: boolean; // directories in their parents, not each by its path
  totalled?: boolean; // all groups' totals in a first row
  folded: Folds; // what is folded and opened, kept per Checkout
  onFoldedChange: (folded: Folds) => void;
  part?: string; // the View's part its directories fold in; else each group's own
  skipped?: number; // changes left out, as their paths are not UTF-8: said in a last row
}

/**
 * The changes as a list's rows (`entries`), for a `List`: groups and directories open until
 * folded; untracked directories closed until opened, their files asked for then; both as `folded`
 * keeps them. Also how to open all, to fold or unfold all directories, and the list's layout: as
 * the device starts with, as Changes has no choice of it, its narrow look being one line.
 */
export function useChangesTable(options: Options) {
  const { query, groups, sorted, onSortedChange, ungrouped, nested, totalled } = options;
  const { folded, onFoldedChange } = options;
  // Where a directory folds: apart from the same path in other groups or parts of the View.
  const partOf = (group: Group) => options.part ?? group.name;
  // Untracked directories are closed until opened, so only those opened are asked about.
  const paths = groups.flatMap((group) =>
    group.changes
      .filter((change) => isUntrackedDirectory(change) && folded.opened.has(change.path))
      .map((change) => change.path),
  );
  const answers = useChangesWithin(query, paths);
  const within = (group: Group, untrackedDirectory: Change): Within => {
    const answer = answers[paths.indexOf(untrackedDirectory.path)];
    if (answer === undefined || answer.data === undefined) {
      return answer?.isError ? { error: answer.error.message } : undefined;
    }
    const found = answer.data.groups.filter((other) => other.name === group.name);
    return {
      items: found.flatMap((other) => other.changes),
      count: found.reduce((sum, other) => sum + other.count, 0),
      skipped: answer.data.skipped,
    };
  };
  const grouped = entries(groups, within, sorted, nested);
  // Directories in untracked directories too, once their files are there.
  const holding = holdingRows(grouped);
  // A group folds where there are several; one is just their header, always open.
  const several = groups.length > 1;
  const expanded = Object.fromEntries(
    [...holding].map(([id, entry]) => [
      id,
      (entry.type === "group" && !several) || isOpen(entry, folded, partOf),
    ]),
  );
  const total: Entry[] =
    totalled && groups.length > 0 ? [{ type: "total", groups, subRows: [] }] : [];
  const left: Entry[] = options.skipped
    ? [note(noteId("", "skipped"), skippedText(options.skipped, "file"))]
    : [];
  const listed = [
    ...total,
    ...(ungrouped ? grouped.flatMap((group) => group.subRows) : grouped),
    ...left,
  ];
  const most = Math.max(0, ...linesListed(grouped));
  const folds = (entry: Entry) => (entry.type === "group" ? several : foldsWithin(entry));
  const vars = { "--lines-width": `${linesWidth(listed)}ch` } as const; // the List's
  // Every row that holds rows open, untracked directories too.
  const openAll = () => onFoldedChange(opening(folded, [...holding.values()], partOf));
  const directories = allDirectories([...holding.values()], expanded, folded, partOf);
  const [layout] = useListLayout("changes");
  const table = useList("changes", layout, {
    columns: changesColumns,
    meta: { changes: { most, folds, top: ungrouped ? 0 : 1 } },
    data: listed,
    getRowId: entryId,
    getSubRows: (entry) => entry.subRows,
    state: { sorting: sorted, expanded },
    manualSorting: true, // in each group, which keep git's order
    onSortingChange: (change) => onSortedChange(functionalUpdate(change, sorted)),
    enableSortingRemoval: false,
    autoResetExpanded: false, // what is open stays so when git is asked again
    onExpandedChange: (change) => {
      const next: ExpandedState = functionalUpdate(change, expanded);
      if (next === true) return openAll();
      let changed = folded;
      for (const [id, entry] of holding) {
        const open = next[id] === true;
        if (open !== expanded[id]) changed = toggled(changed, entry, open, partOf);
      }
      onFoldedChange(changed);
    },
  });
  return {
    table,
    vars,
    folds,
    listed,
    openAll,
    layout,
    // All directories folded or unfolded at once, if any.
    directories: directories && {
      open: directories.open,
      setOpen: (open: boolean) => onFoldedChange(directories.folds(open)),
    },
  };
}

/**
 * The directories listed, in every group, to fold or unfold at once: whether all are open, none
 * (and no untracked directory opened), or some; and the folds with all open, or all closed.
 * Untracked directories are closed with them, not opened, as that asks for their files. Undefined
 * without directories.
 */
function allDirectories(
  rows: Entry[],
  expanded: Record<string, boolean>,
  folded: Folds,
  partOf: (group: Group) => string,
): { open: boolean | undefined; folds: (open: boolean) => Folds } | undefined {
  const directories = rows.flatMap((row) => (row.type === "directory" ? [row] : []));
  if (directories.length === 0) return undefined;
  const untrackedDirectories = rows.flatMap((row) =>
    row.type === "change" && isUntrackedDirectory(row.change) ? [row] : [],
  );
  const opened = (row: Entry) => expanded[entryId(row)] === true;
  let open: boolean | undefined;
  if (directories.every(opened)) open = true;
  else if (!directories.some(opened) && !untrackedDirectories.some(opened)) open = false;
  const folds = (open: boolean): Folds => {
    let next: Folds = open
      ? folded
      : {
          ...folded,
          opened: new Set(
            [...folded.opened].filter(
              (path) => !untrackedDirectories.some((row) => row.change.path === path),
            ),
          ),
        };
    for (const row of directories) {
      const part = partOf(row.group);
      next = withPart(next, part, withFolded(partFolded(next, part), row.path, !open));
    }
    return next;
  };
  return { open, folds };
}

/** Whether a row that holds rows is open: a group or directory unless folded, an untracked
 * directory if opened. */
function isOpen(entry: Entry, folded: Folds, partOf: (group: Group) => string): boolean {
  if (entry.type === "group") return !folded.groups.has(entry.group.name);
  if (entry.type === "directory") {
    return foldedBy(partFolded(folded, partOf(entry.group)), entry.path) === undefined;
  }
  return entry.type === "change" && folded.opened.has(entry.change.path);
}

/** The folds with a row that holds rows opened or closed. */
function toggled(
  folded: Folds,
  entry: Entry,
  open: boolean,
  partOf: (group: Group) => string,
): Folds {
  if (entry.type === "group") {
    const groups = new Set(folded.groups);
    if (open) groups.delete(entry.group.name);
    else groups.add(entry.group.name);
    return { ...folded, groups };
  }
  if (entry.type === "directory") {
    const part = partOf(entry.group);
    return withPart(folded, part, withFolded(partFolded(folded, part), entry.path, !open));
  }
  if (entry.type !== "change") return folded;
  const opened = new Set(folded.opened);
  if (open) opened.add(entry.change.path);
  else opened.delete(entry.change.path);
  return { ...folded, opened };
}

/** The folds with all these rows open: groups and directories unfolded, untracked directories
 * opened. */
function opening(folded: Folds, rows: Entry[], partOf: (group: Group) => string): Folds {
  const names = new Set<string>(
    rows.flatMap((row) => (row.type === "group" ? [row.group.name] : [])),
  );
  const untrackedDirectories = rows.flatMap((row) =>
    row.type === "change" ? [row.change.path] : [],
  );
  let next: Folds = {
    ...folded,
    groups: new Set([...folded.groups].filter((name) => !names.has(name))),
    opened: new Set([...folded.opened, ...untrackedDirectories]),
  };
  for (const row of rows) {
    if (row.type !== "directory") continue;
    const part = partOf(row.group);
    next = withPart(next, part, unfolding(partFolded(next, part), [row.path]));
  }
  return next;
}

/** Each file's lines changed, as far as known, those in untracked directories opened too. */
function linesListed(rows: Entry[]): number[] {
  return rows.flatMap((row) => [
    ...(row.type === "change" ? [changedLines(row.change) ?? 0] : []),
    ...linesListed(row.subRows),
  ]);
}

/** Whether a row other than a group holds rows: a directory, an untracked directory; files show all
 * they have. */
function foldsWithin(entry: Entry): boolean {
  return entry.type === "change" ? isUntrackedDirectory(entry.change) : entry.type === "directory";
}

/** The rows that hold rows, by their IDs: groups, directories, untracked directories, those in
 * untracked directories too. */
function holdingRows(rows: Entry[]): Map<string, Entry> {
  const holding = new Map<string, Entry>();
  for (const row of rows) {
    if (row.type === "note" || row.type === "total") continue;
    if (row.type !== "change" || isUntrackedDirectory(row.change)) holding.set(entryId(row), row);
    for (const [id, entry] of holdingRows(row.subRows)) holding.set(id, entry);
  }
  return holding;
}
