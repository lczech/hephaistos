import { Ago } from "../../components/Ago";
import { ForgeLink } from "../../components/ForgeLink";
import { Chevron } from "../../components/list/List";
import { listColumnHelper } from "../../components/list/table";
import { forgePage } from "../../forges";
import type { Address } from "../address";
import type { Checkout } from "../checkout";
import { changesLinks } from "../comparison/ChangesLinks";
import { type Link, LinkOf, terminalLink } from "../links";
import styles from "./RepositoriesView.module.css";
import {
  activeAt,
  branchText,
  branchTitle,
  checkout,
  type Entry,
  nameKey,
  nameText,
  nameTitle,
  statusText,
  statusTitle,
} from "./rows";

const column = listColumnHelper<Entry>();

/** When the row was last active, to sort by; unknown ones go last either way. */
function activeTime(entry: Entry): number | undefined {
  const at = activeAt(entry);
  return at === null ? undefined : Date.parse(at);
}

/** Where the Events of the row are: those of the Repository, or those of the Checkout. */
function eventsAt(entry: Entry): Address {
  if (entry.type === "clone") return { kind: "events", params: { clone: entry.clone.id } };
  if (entry.type === "worktree") return { kind: "events", params: { worktree: entry.worktree.id } };
  return { kind: "events", params: { repository: entry.repository.id } };
}

/**
 * The buttons of a row, each in its place, `undefined` where it has none: Events for all; then
 * the Explorer, a new Terminal (where present), History and the Graph for a Checkout, the Graph
 * of the Clone of a Worktree at its HEAD; then Changes and Diff for one with a working tree. What
 * it is first, then what git has of it. Its menu holds the same.
 */
export function rowLinks(entry: Entry, home: string | undefined): (Link | undefined)[] {
  const name = nameText(entry, home);
  const state = checkout(entry);
  const params: Checkout | undefined =
    state && (entry.type === "worktree" ? { worktree: state.id } : { clone: state.id });
  const graph: Link | undefined =
    entry.type === "repository"
      ? undefined
      : {
          id: "graph",
          name: "Graph",
          label: `Graph of the branches of ${name}`,
          address: {
            kind: "graph",
            params:
              entry.type === "worktree"
                ? { clone: entry.clone.id, at: entry.worktree.id }
                : { clone: entry.clone.id },
          },
        };
  return [
    { id: "events", name: "Events", label: `Events of ${name}`, address: eventsAt(entry) },
    state && {
      id: "explorer",
      name: "Files",
      label: `Files of ${name}`,
      address: { kind: "explorer", params: { path: state.path, root: state.path } },
    },
    state?.present ? terminalLink(state.path, name) : undefined,
    params && {
      id: "history",
      name: "History",
      label: `Commit history of ${name}`,
      address: { kind: "history", params },
    },
    graph,
    ...(params && state?.staged !== null // not for a bare Clone
      ? changesLinks({ checkout: params, what: `changes in ${name}`, state })
      : [undefined, undefined]),
  ];
}

/** The buttons of a row, each in its column, an empty cell where it has none. */
function Views({ entry, home }: { entry: Entry; home: string | undefined }) {
  return (
    <span className={styles.views}>
      {rowLinks(entry, home).map((link, index) =>
        // biome-ignore lint/suspicious/noArrayIndexKey: each place holds the same button, or none
        link ? <LinkOf key={index} link={link} /> : <span key={index} />,
      )}
    </span>
  );
}

/**
 * The Repositories list's columns: Repository rows only name themselves and say when they were
 * last active; their Clones and Worktrees, within them, say the rest.
 */
export const columns = column.columns([
  column.display({
    id: "square",
    cell: Chevron,
    enableResizing: false,
    meta: { width: "var(--square)" },
  }),
  column.display({
    id: "remote", // a Repository's page on its forge, if a main remote is on one
    enableResizing: false,
    meta: { width: "calc(var(--icon-size) + 2 * var(--space-half))" }, // the logo, with its padding
    cell: ({ row }) => {
      if (row.original.type !== "repository") return "";
      const [page] = row.original.repository.remotes.flatMap((remote) => forgePage(remote) ?? []);
      return page && <ForgeLink page={page} />;
    },
  }),
  column.accessor(nameKey, {
    id: "name",
    header: "name",
    enableSorting: true,
    sortFn: "text",
    size: 280,
    meta: { identifies: true },
    cell: ({ row, table }) => {
      const name = nameText(row.original, table.options.meta?.home);
      return <span title={nameTitle(row.original)}>{name}</span>;
    },
  }),
  column.display({
    id: "views", // its Events, Explorer, Terminal, History, Graph, Changes and Diff, lined up
    enableResizing: false,
    meta: { width: "var(--views)" },
    cell: ({ row, table }) => <Views entry={row.original} home={table.options.meta?.home} />,
  }),
  column.display({
    id: "branch",
    header: "branch",
    size: 120,
    meta: { second: (entry: Entry) => entry.type !== "repository" }, // a Repository has none
    cell: ({ row }) => {
      const state = checkout(row.original);
      return state && <span title={branchTitle(state)}>{branchText(state)}</span>;
    },
  }),
  column.display({
    id: "status",
    header: "status",
    size: 110,
    cell: ({ row }) => {
      const state = checkout(row.original);
      if (state === undefined) return "";
      return <span title={statusTitle(state)}>{statusText(state)}</span>;
    },
  }),
  column.accessor(activeTime, {
    id: "active",
    header: "active",
    size: 88,
    enableSorting: true,
    sortFn: "basic",
    sortDescFirst: true,
    sortUndefined: "last",
    meta: {
      second: (entry: Entry) => entry.type !== "repository", // a Repository's on its one line
      figures: true,
      align: "right",
      description: "When HEAD last moved here; for a repository, in any of its checkouts",
    },
    cell: ({ row, table }) => <Ago at={activeAt(row.original)} now={table.options.meta?.now} />,
  }),
  column.display({
    id: "observed",
    header: "observed",
    size: 88,
    meta: { figures: true, align: "right", description: "When the checkout was last observed" },
    cell: ({ row, table }) => {
      const state = checkout(row.original);
      return state && <Ago at={state.observed_at} now={table.options.meta?.now} />;
    },
  }),
]);
