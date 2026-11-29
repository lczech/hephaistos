import {
  FileDiff,
  FileDigit,
  FileMinus,
  FilePen,
  FilePlus,
  FileWarning,
  FolderPlus,
  type LucideIcon,
} from "lucide-react";
import type { ReactNode } from "react";
import { cssVars } from "../../components/cssVars";
import { DirectoryPath, Path } from "../../components/files/Path";
import { Indented, NoteText, TreeChevron } from "../../components/list/TreeCells";
import { type ListMeta, listColumnHelper } from "../../components/list/table";
import { TextIcon } from "../../components/TextIcon";
import styles from "./changes.module.css";
import {
  type Change,
  changedLines,
  type Entry,
  filesText,
  groupName,
  type Kind,
  kindCounts,
  kindOf,
  originText,
  otherText,
  statusName,
  totals,
} from "./rows";

const column = listColumnHelper<Entry>();

const ICONS: Record<Kind, LucideIcon> = {
  modified: FileDiff,
  added: FilePlus,
  deleted: FileMinus,
  renamed: FilePen,
  conflict: FileWarning,
  "new folder": FolderPlus,
};

/** What happened to a file, by its icon and colour; a binary file's icon says that instead. */
function KindIcon({ kind, title, binary }: { kind: Kind; title?: string; binary?: boolean }) {
  const Icon = binary ? FileDigit : ICONS[kind];
  return (
    <span className={styles.kind} data-kind={kind} title={title ?? kind}>
      <TextIcon icon={Icon} />
    </span>
  );
}

/** Lines added and deleted, each as wide as most numbers, so that they line up in a column. */
export function Lines({ added, deleted }: { added: number; deleted: number }) {
  return (
    <span className={styles.lines}>
      <span className={styles.added}>+{added}</span>{" "}
      <span className={styles.deleted}>−{deleted}</span>
    </span>
  );
}

/**
 * How wide the lines' column is for these rows and those within them, in `ch`: as their widest
 * cell, each count at least 6 (`.lines`), or the text said instead; as its header, sorted by, at
 * least. Each row lays out the columns on its own, so that their cells cannot size it.
 */
export function linesWidth(entries: Entry[]): number {
  const count = (lines: number) => Math.max(6, `+${lines}`.length);
  const both = ({ added, deleted }: { added: number; deleted: number }) =>
    count(added) + 1 + count(deleted);
  const own = (entry: Entry): number => {
    if (entry.type === "note") return 0;
    if (entry.type !== "change") return both(totals(changesOf(entry)));
    const lines = counted(entry);
    return lines ? both(lines) : (otherText(entry.change)?.length ?? 0);
  };
  const width = (entry: Entry): number => Math.max(own(entry), ...entry.subRows.map(width));
  return Math.max(7, ...entries.map(width));
}

/** A bar as long as the lines' share of the most in any file: added, then deleted. */
function Meter({ added, deleted, most }: { added: number; deleted: number; most: number }) {
  const shares = { "--added": most ? added / most : 0, "--deleted": most ? deleted / most : 0 };
  return <span className={styles.meter} style={cssVars(shares)} aria-hidden="true" />;
}

/** A file's lines added and deleted, if counted. */
function counted(entry: Entry): { added: number; deleted: number } | undefined {
  if (entry.type !== "change") return undefined;
  const { added, deleted } = entry.change;
  return added === null || deleted === null ? undefined : { added, deleted };
}

/** A change's row: its path below what the rows around it say, after what happened to it. */
export function ChangePath({ change, base }: { change: Change; base: string }) {
  const origin = originText(change);
  return (
    <Path
      deleted={change.status === "D"}
      shown={change.path.slice(base.length)}
      title={origin === undefined ? change.path : `${change.path}\n${origin}`}
      icon={
        <KindIcon
          kind={kindOf(change)}
          title={`${change.binary ? "binary, " : ""}${statusName(change)}`}
          binary={change.binary}
        />
      }
    />
  );
}

/** What a row below a group shows as its path. */
function pathCell(entry: Exclude<Entry, { type: "group" | "total" }>): ReactNode {
  switch (entry.type) {
    case "note":
      return <NoteText note={entry} />;
    case "directory":
      return <DirectoryPath shown={entry.path.slice(entry.base.length)} path={entry.path} />;
    default:
      return <ChangePath change={entry.change} base={entry.base} />;
  }
}

/** All the changes a row other than a file's sums up. */
function changesOf(entry: Exclude<Entry, { type: "change" | "note" }>): Change[] {
  if (entry.type === "total") return entry.groups.flatMap((group) => group.changes);
  return entry.type === "group" ? entry.group.changes : entry.changes;
}

/** A group's name, and how many of each kind of change it holds. */
function GroupName({ entry }: { entry: Extract<Entry, { type: "group" }> }) {
  return (
    <span className={styles.group}>
      {groupName(entry.group)}
      {kindCounts(entry.group.changes).map(([kind, count]) => (
        <span key={kind} className={styles.counted}>
          <KindIcon kind={kind} title={`${count} ${kind}`} />
          {count}
        </span>
      ))}
    </span>
  );
}

/** What the Changes list's cells draw by, beyond their row: from the View, in the table's `meta`. */
export interface ChangesLooks {
  most: number; // the most lines changed in any file, the whole length of a bar
  folds: (entry: Entry) => boolean; // whether a row has a chevron
  top: number; // the depth of the groups' own rows, below which rows are indented
}

declare module "../../components/list/table" {
  interface ListMeta {
    changes?: ChangesLooks;
  }
}

/** The Changes list's looks, from the table's `meta`, where its View must pass them. */
function looksOf(meta: ListMeta | undefined): ChangesLooks {
  if (meta?.changes === undefined)
    throw new Error("the Changes list's columns need `meta.changes`");
  return meta.changes;
}

/**
 * The Changes list's columns: the path takes what the others leave, then the lines, as wide as
 * `--lines-width` says (`linesWidth`, set by the list's View: so that the columns stay as they
 * are, their cells too, when it changes), then their bars, as long as their share of `most`. Rows
 * that `folds` says have a chevron; rows below those at depth `top`, the groups' own, are
 * indented. Those three come from the View, in the table's `meta` (`ChangesLooks`).
 */
export const changesColumns = column.columns([
  column.display({
    id: "square",
    // In line with the row's path: a tree's chevrons stand before their directories.
    cell: ({ row, table }) => {
      const { folds, top } = looksOf(table.options.meta);
      return folds(row.original) ? <TreeChevron depth={row.depth - top} /> : "";
    },
    enableResizing: false,
    meta: { width: "var(--square)" },
  }),
  column.accessor((entry) => (entry.type === "change" ? entry.change.path : ""), {
    id: "path",
    header: "path",
    enableSorting: true,
    size: 360,
    meta: { identifies: true },
    cell: ({ row, table }) => {
      const entry = row.original;
      if (entry.type === "total")
        return <span className={styles.group}>Total: {filesText(entry.groups)}</span>;
      if (entry.type === "group") return <GroupName entry={entry} />;
      const { top } = looksOf(table.options.meta);
      return <Indented depth={row.depth - top}>{pathCell(entry)}</Indented>;
    },
  }),
  column.accessor((entry) => (entry.type === "change" ? changedLines(entry.change) : undefined), {
    id: "lines",
    header: "lines",
    enableSorting: true,
    sortDescFirst: true,
    enableResizing: false,
    meta: {
      width: "var(--lines-width)",
      align: "right",
      description: "Lines added and deleted; the size for binary or very large files",
    },
    cell: ({ row }) => {
      const entry = row.original;
      if (entry.type === "note") return "";
      if (entry.type !== "change") {
        const sum = totals(changesOf(entry));
        return (
          <span className={styles.total}>
            <Lines {...sum} />
          </span>
        );
      }
      const lines = counted(entry);
      if (lines === undefined)
        return <span className={styles.other}>{otherText(entry.change)}</span>;
      return <Lines {...lines} />;
    },
  }),
  column.display({
    id: "meter",
    enableResizing: false,
    // The row's room at its end, as in columns a row has no padding there (`list.module.css`).
    meta: { width: "calc(var(--meter-length) + var(--space-3))" },
    cell: ({ row, table }) => {
      const lines = counted(row.original);
      return lines && <Meter {...lines} most={looksOf(table.options.meta).most} />;
    },
  }),
]);
