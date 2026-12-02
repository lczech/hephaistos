import { useQueryClient } from "@tanstack/react-query";
import { type Atom, useAtom } from "@tanstack/react-store";
import { type ExpandedState, functionalUpdate } from "@tanstack/react-table";
import { Eye, EyeOff, FileSearch, FileXCorner } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import {
  filesQuery,
  KEYS,
  useFilesOf,
  useInfo,
  usePathsBelow,
  useRepositories,
} from "../../api/queries";
import { FindBar } from "../../components/find/FindBar";
import { useCurrentMatch, useFind } from "../../components/find/useFind";
import { IconButton } from "../../components/IconButton";
import { useListLayout } from "../../components/list/kept";
import { List, type ListHandle } from "../../components/list/List";
import { useHidden, useList } from "../../components/list/table";
import type { Loaded } from "../../components/list/tree";
import { useKeptSets } from "../../components/list/tree";
import { BarEnd, BarGroup, Refresh, Toggle, ViewBar, ViewPage } from "../../components/ViewBar";
import { FoldersFolded } from "../../drawnIcons";
import { keptAtom } from "../../kept";
import { basename, within } from "../../paths";
import { useNow } from "../../useNow";
import { paramValue, withParam } from "../address";
import { useKeptErrors } from "../CheckoutError";
import { checkoutState } from "../checkout";
import { ChangesLinks } from "../comparison/ChangesLinks";
import { findOf, NOTHING_TYPED, withFind } from "../find";
import type { ViewProps } from "../index";
import { useKeyTarget } from "../keys";
import { TerminalLink } from "../links";
import { useOpenView, useShownViews } from "../opening";
import { sortingOf, withSorting } from "../sorting";
import { useTerminalHere } from "../terminals/here";
import { useTitle } from "../title";
import { ViewLink } from "../ViewLink";
import { knownCheckouts, placeOf, RowActions, rowMenu, showsFile } from "./actions";
import { COSTLY, type ExplorerLooks, explorerColumns, FIELDS } from "./columns";
import styles from "./ExplorerView.module.css";
import {
  asked,
  below,
  DEFAULT_SORT,
  directories,
  type Entry,
  type FileEntry,
  type Listing,
  type Making,
  rows,
  SORTS,
  shownPaths,
} from "./rows";
import {
  bare,
  directoriesOf,
  foundPaths,
  inTreeOrder,
  linesOf,
  listedOf,
  searchNote,
  searchOf,
  useSearchLines,
} from "./search";

/** How Explorers show: hidden entries too, or not; for all of them, kept in this browser. */
function explorerLook(): Atom<{ hidden: boolean }> {
  return keptAtom("hephaistos.explorer", (saved) => {
    const { hidden } = (saved as { hidden?: unknown } | null) ?? {};
    return { hidden: typeof hidden === "boolean" ? hidden : true };
  });
}

const OPENED = "opened";
const NONE: ReadonlySet<string> = new Set();
const IGNORED = "ignored"; // in the fragment: a search finds what git ignores too

/**
 * The directories a search folded of those holding its matches, and opened of others, below which
 * Directory, for what it looks for (`pattern`): only while it searches that, apart from those
 * kept; another pattern starts with its directories open.
 */
interface SearchFolds {
  root: string | undefined;
  pattern: string | undefined;
  folded: ReadonlySet<string>;
  opened: ReadonlySet<string>;
}

/**
 * A path as an address may give it, typed by hand, without a final `/` and with its `.` and `..`
 * resolved: `/a/b/` is `/a/b`, `/a/b/../c` is `/a/c`; so that a root holds what it seems to.
 */
export function bareDir(path: string | undefined): string | undefined {
  if (path === undefined) return undefined;
  if (!path.startsWith("/")) return path.replace(/\/+$/, ""); // not a path the Server lists
  const parts: string[] = [];
  for (const part of path.split("/")) {
    if (part === "..") parts.pop();
    else if (part !== "" && part !== ".") parts.push(part);
  }
  return `/${parts.join("/")}`;
}

/**
 * The breadcrumbs of a path: its parts, each with the path it names: from `limit`, by its name, if given; else from
 * `~` if under `home`, else from `/`.
 */
export function breadcrumbs(
  path: string,
  home: string | undefined,
  limit?: string,
): [string, string][] {
  const inHome = home !== undefined && home !== "/" && within(path, home);
  const [first, start]: [string, string] =
    limit !== undefined && limit !== "/"
      ? [basename(limit), limit]
      : inHome
        ? ["~", home]
        : ["/", ""];
  const parts: [string, string][] = [[first, start || "/"]];
  let at = start;
  for (const name of path.slice(start.length).split("/").filter(Boolean)) {
    at = `${at}/${name}`;
    parts.push([name, at]);
  }
  return parts;
}

/** The Directory's path in the bar, from `limit` if given: each breadcrumb shows that Directory
 * instead. */
function PathBar({
  path,
  home,
  limit,
  onShow,
}: {
  path: string;
  home?: string;
  limit?: string;
  onShow: (path: string) => void;
}) {
  const parts = breadcrumbs(path, home, limit);
  // After each breadcrumb a `/`, but the root's own.
  const after = (index: number) => index > 0 && parts[index - 1]?.[0] !== "/";
  return (
    <span className={styles.path}>
      {parts.map(([name, at], index) => (
        <span key={at}>
          {after(index) && <span className={styles.separator}>/</span>}
          <button type="button" className={styles.breadcrumb} onClick={() => onShow(at)} title={at}>
            {name}
          </button>
        </span>
      ))}
    </span>
  );
}

/**
 * What a Directory holds (`path`, else `root`, else the home directory), never above `root`, as a
 * tree: directories first, each
 * opened asked for then, what is opened kept per Directory in this browser. Hidden entries show
 * quieter, in italics, unless left out. Read anew on an invalidation, on focus, or by reloading.
 * Its find row finds files and directories below it by name (`search.ts`): the tree shows only
 * them, in the directories holding them, opened for the search; closed, it reveals the match
 * stepped to.
 */
export function ExplorerView({
  params,
  setParams,
  fragment,
  setFragment,
  endTyping,
  setTitle,
}: ViewProps) {
  const info = useInfo();
  const home = info.data?.home;
  const given = bareDir(paramValue(params.path));
  const limit = bareDir(paramValue(params.root)); // shown in the View, not kept from the Server
  const requested = given ?? limit ?? home;
  const root =
    limit !== undefined && requested !== undefined && !within(requested, limit) ? limit : requested;
  const showIn = (path: string) => setParams({ ...params, path });
  const name = root === undefined ? undefined : (root.split("/").filter(Boolean).at(-1) ?? "/");
  useTitle(setTitle, name && `Explorer: ${name}`);

  const [look, setLook] = useAtom(explorerLook());
  const [sets, setSets] = useKeptSets("explorer", root);
  const kept = sets[OPENED] ?? NONE;
  const setKept = (next: ReadonlySet<string>) => setSets({ ...sets, [OPENED]: next });
  const sorted = sortingOf(fragment, SORTS, DEFAULT_SORT);

  // Finding by name: every path below, listed once, matched as typed off the page.
  const finding = findOf(fragment);
  const ignoredToo = fragment[IGNORED] !== undefined;
  const findKey = useKeyTarget(finding ? undefined : "search"); // the field's, once open
  const findButton = useRef<HTMLButtonElement>(null); // focused again once the row closes
  const byPath = finding?.text.includes("/") ?? false;
  const listing = usePathsBelow(
    finding && root !== undefined
      ? { path: root, hidden: look.hidden, ignored: ignoredToo }
      : undefined,
  );
  const lines = useSearchLines(root, listing.data?.paths, byPath);
  // Its limit counts paths, as the tree shows paths, not matches.
  const searched = useFind(lines, finding?.text ? finding : undefined, "line");
  // While it finds again, what it found before, in the paths it found it in, if below the root.
  const searchedIn = searched && "in" in searched ? linesOf(searched.in) : undefined;
  const found =
    searched && "matches" in searched && searchedIn && searchedIn.root === root
      ? foundPaths(searchedIn.paths, searched.matches, {
          more: searched.more,
          byPath: searchedIn.byPath,
        })
      : undefined;
  // Something typed, nothing found yet: no rows, rather than the whole tree for a moment.
  const waiting = !!finding?.text && !found && !(searched && "error" in searched) && !listing.error;
  const search = found ? searchOf(found.paths) : waiting ? searchOf([]) : undefined;
  // What is looked for, as matched: typing anew is another search.
  const pattern =
    finding && [finding.text, finding.matchCase, finding.wholeWord, finding.regex].join("\0");
  const fresh: SearchFolds = { root, pattern, folded: NONE, opened: NONE };
  const [folds, setFolds] = useState<SearchFolds>(fresh);
  const own = folds.root === root && folds.pattern === pattern ? folds : fresh;
  const opened = search
    ? new Set([...[...search.directories].filter((id) => !own.folded.has(id)), ...own.opened])
    : kept;
  const setOpened = (next: ReadonlySet<string>) => {
    if (!search) return setKept(next);
    const folded = [...search.directories].filter((id) => !next.has(id));
    setFolds({ ...fresh, folded: new Set(folded), opened: new Set(next) });
  };
  const listedFound =
    found && search && root !== undefined && listedOf(root, found.paths, search.directories);

  // Registered Checkouts: their tops show on their own rows, never joined with others.
  const repositories = useRepositories();
  const known = knownCheckouts(repositories.data ?? []);
  const checkouts = new Set(known.flatMap(({ paths }) => paths));

  // What each directory holds is asked for twice: names and kinds, which come at once, to show;
  // then git's letters and what the shown columns need, which cost more, to fill in.
  const [layout] = useListLayout("explorer");
  const hiddenColumns = useHidden("explorer", layout, COSTLY, { sorting: sorted });
  const fields = FIELDS.filter((field) => field === "git" || !hiddenColumns.has(field));

  // The directories asked for: those the rows asked for, once the answers before show them.
  const [wanted, setWanted] = useState<string[]>([]);
  const named = wanted.map((path) => ({ path }));
  const answers = useFilesOf(named);
  const failures = useKeptErrors(answers, named); // also while asked again
  const details = useFilesOf(wanted.map((path) => ({ path, fields })));
  const loaded = new Map<string, Loaded<FileEntry>>(
    wanted.map((path, index) => {
      const answer = details[index]?.data ?? answers[index]?.data;
      if (answer) {
        return [path, { items: answer.entries, count: answer.count, skipped: answer.skipped }];
      }
      const failed = failures[index];
      return [path, failed ? { error: failed.message } : undefined];
    }),
  );
  const denied = new Set(
    wanted.filter((_, index) => {
      const failed = failures[index];
      return failed instanceof ApiError && failed.status === 403;
    }),
  );
  const client = useQueryClient();
  // Directories asked for ahead that show nothing, once told: to draw them anew, without a chevron.
  const [, setToldEmpty] = useState<ReadonlySet<string>>(NONE);
  const making: Making = {
    loaded: (path) => loaded.get(path) ?? (listedFound ? listedFound.get(path) : undefined),
    // Also what was asked for ahead, as a directory was pointed at, to tell it shows nothing; not
    // once an invalidation said it may have changed, as only listings in use are asked for again.
    known: (path) => {
      const asked = making.loaded(path);
      if (asked !== undefined) return asked;
      const ahead = client.getQueryState<Listing>(filesQuery({ path }).queryKey);
      if (ahead?.data === undefined || ahead.isInvalidated) return undefined;
      return { items: ahead.data.entries, count: ahead.data.count, skipped: ahead.data.skipped };
    },
    opened,
    hidden: look.hidden,
    sorted,
    search,
    apart: (path) => checkouts.has(path),
  };
  // While it searches, the directories holding matches show them at once from the paths listed;
  // what each holds is asked for once its row comes into view, not all at once.
  const [inView, setInView] = useState<{ root: string | undefined; paths: ReadonlySet<string> }>({
    root,
    paths: NONE,
  });
  const seenPaths = inView.root === root ? inView.paths : NONE;
  const holdingFound = new Set(
    search && root !== undefined ? [...search.directories].map((id) => below(root, id)) : [],
  );
  const unseen = (path: string) => holdingFound.has(path) && !seenPaths.has(path);
  const needed =
    root === undefined ? [] : asked(root, making, making.loaded).filter((path) => !unseen(path));
  if (needed.join("\0") !== wanted.join("\0")) setWanted(needed);

  const listed: Entry[] = root === undefined ? [] : rows(root, making);
  const holding = directories(listed);
  const expanded = Object.fromEntries([...holding.keys()].map((id) => [id, opened.has(id)]));

  // Stepping through the matches, in the tree's order, opens the directories holding the one
  // stepped to and scrolls to it; closing the find row reveals it among the directories kept open.
  const order =
    search && found && root !== undefined
      ? inTreeOrder(
          rows(root, { ...making, opened: search.directories }),
          new Set(found.paths.map(bare)),
        )
      : [];
  // The match stepped to stays current where the order moves it, e.g. once sizes sort it.
  const [current, step] = useCurrentMatch(`${root}\0${pattern}`, order.length, order);
  const currentPath = search ? order[current] : undefined;
  // The match revealed, below the root it was found in: another's paths are others.
  const [revealed, setRevealed] = useState<{ root: string | undefined; path: string }>();
  const shownCurrent = finding ? currentPath : revealed?.root === root ? revealed?.path : undefined;
  const list = useRef<ListHandle>(null);
  const scrolled = useRef<string | undefined>(undefined); // the root and path scrolled to
  const stepTo = (by: 1 | -1) => {
    const next = order[(current + by + order.length) % order.length];
    if (next === undefined) return;
    const holders = new Set(directoriesOf(next));
    setFolds({ ...own, folded: new Set([...own.folded].filter((id) => !holders.has(id))) });
    scrolled.current = undefined;
    step(by);
  };
  const setFinding = (next: typeof finding, typed = false) =>
    setFragment(withFind(fragment, next), typed);
  const openFind = () => {
    setRevealed(undefined);
    setFinding(NOTHING_TYPED);
  };
  const closeFind = () => {
    if (currentPath !== undefined) {
      setKept(new Set([...kept, ...directoriesOf(currentPath)]));
      setRevealed({ root, path: currentPath });
      scrolled.current = undefined;
    }
    setFolds(fresh);
    setFragment(withParam(withFind(fragment, undefined), IGNORED, []));
    findButton.current?.focus();
  };

  // The working tree each directory lies in, as git found it with its letters.
  const tops = new Map(wanted.map((path, index) => [path, details[index]?.data?.top ?? undefined]));
  const placeOfRow = (row: Extract<Entry, { type: "entry" }>) =>
    placeOf(row, tops.get(row.parent), known);
  // The Checkout the shown directory lies in, by the working tree git found it in, if registered.
  const shownTop = root === undefined ? undefined : tops.get(root);
  const shownIn =
    shownTop === undefined ? undefined : known.find(({ paths }) => paths.includes(shownTop));
  const checkoutName = basename(shownIn?.paths[0] ?? "");
  const openView = useOpenView();
  const terminalHere = useTerminalHere();
  const shownViews = useShownViews();
  const looks: ExplorerLooks = {
    open: (row) => opened.has(row.id),
    marked: (row) => {
      const marks = search && found?.marks.get(bare(row.id));
      return marks ? { marks, current: bare(row.id) === currentPath } : undefined;
    },
    current: (row) => shownCurrent !== undefined && shownPaths(row).includes(shownCurrent),
    checkout: (path) => checkouts.has(path),
    denied: (path) => denied.has(path),
  };
  const now = useNow(10_000);
  const table = useList("explorer", layout, {
    columns: explorerColumns,
    meta: { now, explorer: looks },
    data: listed,
    getRowId: (entry) => entry.id,
    getSubRows: (entry) => entry.subRows,
    // A directory closed, or open showing nothing yet; not one known to show nothing.
    getRowCanExpand: (row) =>
      row.original.type === "entry" && row.original.directory && !row.original.empty,
    state: { sorting: sorted, expanded },
    manualSorting: true, // the rows come in order, directories first
    onSortingChange: (change) =>
      setFragment(withSorting(fragment, functionalUpdate(change, sorted), DEFAULT_SORT)),
    enableSortingRemoval: false,
    autoResetExpanded: false,
    onExpandedChange: (change) => {
      const next: ExpandedState = functionalUpdate(change, expanded);
      if (next === true) return;
      const changed = new Set(opened);
      for (const id of holding.keys()) {
        if (next[id] === true) changed.add(id);
        else if (expanded[id]) changed.delete(id);
      }
      setOpened(changed);
    },
  });
  // The match shown brought into view, once, drawn first, as only the rows near the view are.
  useEffect(() => {
    const at = `${root}\0${shownCurrent}`;
    if (shownCurrent === undefined || scrolled.current === at) return;
    const row = table
      .getRowModel()
      .rows.find(
        ({ original }) => original.type === "entry" && shownPaths(original).includes(shownCurrent),
      );
    // Not yet listed, e.g. its directory still asked for: tried again as the rows change.
    if (row === undefined || !list.current?.scrollTo(row.id)) return;
    scrolled.current = at;
  });

  const rootLoaded = root === undefined ? undefined : loaded.get(root);
  let message: string | null = null;
  let problem = false;
  if (root === undefined) {
    message = info.isError ? "Could not get the home directory." : null;
    problem = info.isError;
  } else if (finding && listing.error) {
    message = `Could not search: ${listing.error.message}`;
    problem = true;
  } else if (search && listed.length === 0) {
    message = waiting ? "Searching…" : "No files or folders found.";
  } else if (rootLoaded !== undefined && !("error" in rootLoaded) && listed.length === 0) {
    message = "Empty.";
  }
  return (
    <ViewPage>
      <ViewBar>
        {/* Once the home directory is known, so that the path does not change from /home/me to ~. */}
        {root !== undefined && !info.isPending && (
          <PathBar path={root} home={home} limit={limit} onShow={showIn} />
        )}
        <BarEnd>
          <BarGroup>
            <Toggle
              ref={(button) => {
                findButton.current = button;
                return findKey(button);
              }}
              label="Find files and folders by name"
              on={finding !== undefined}
              onChange={(on) => (on ? openFind() : closeFind())}
              ways={[{ icon: FileSearch, title: "Find files and folders by name (Ctrl+F)" }]}
            />
            <Toggle
              label="Hidden files"
              on={look.hidden}
              onChange={(hidden) => setLook({ hidden })}
              ways={[
                { icon: Eye, title: "Show hidden files and folders, whose names start with a dot" },
                { icon: EyeOff, title: "Leave out hidden files and folders" },
              ]}
            />
          </BarGroup>
          <BarGroup>
            <IconButton
              icon={FoldersFolded}
              label="Close all folders"
              disabled={opened.size === 0}
              onClick={() => setOpened(NONE)}
            />
            <Refresh
              busy={[...answers, ...details].some((answer) => answer.isFetching)}
              onClick={() => {
                void client.invalidateQueries({ queryKey: KEYS.files });
                void client.invalidateQueries({ queryKey: KEYS.paths });
              }}
            />
          </BarGroup>
          <BarGroup>
            {root !== undefined && (
              <TerminalLink directory={root} label="New terminal in this folder" />
            )}
            {shownIn && (
              <>
                <ViewLink
                  address={{ kind: "history", params: shownIn.checkout }}
                  label={`Commit history of ${checkoutName}`}
                />
                <ChangesLinks
                  checkout={shownIn.checkout}
                  what={`changes in ${checkoutName}`}
                  state={checkoutState(repositories.data, shownIn.checkout)}
                />
              </>
            )}
          </BarGroup>
        </BarEnd>
      </ViewBar>
      {finding && (
        <FindBar
          label="Find files and folders by name"
          query={finding}
          onChange={setFinding}
          onTypingEnd={endTyping}
          finding={searched}
          count={order.length}
          current={current}
          onStep={stepTo}
          onClose={closeFind}
          busy={listing.isFetching}
          note={searchNote(found, listing.data)}
          more={
            <Toggle
              label="Include git-ignored files and folders"
              on={ignoredToo}
              onChange={(on) => setFragment(withParam(fragment, IGNORED, on ? ["1"] : []))}
              ways={[{ icon: FileXCorner, title: "Include git-ignored files and folders" }]}
            />
          }
        />
      )}
      <List
        table={table}
        label="Files"
        layout={layout}
        oneLine
        tree
        compact
        choices={{}}
        message={message}
        problem={problem}
        older="files"
        detailsLabel="Details"
        details={() => null}
        folds={(entry) => entry.type === "entry" && entry.directory && !entry.empty}
        plain={(entry) => entry.type !== "entry" || !entry.directory || entry.empty}
        showing={(entry) => {
          if (entry.type !== "entry" || entry.directory) return false;
          const place = placeOfRow(entry);
          return shownViews.some((shown) => showsFile(shown, place));
        }}
        actions={(entry) =>
          entry.type === "entry" ? <RowActions row={entry} place={placeOfRow(entry)} /> : null
        }
        menu={(entry) =>
          entry.type === "entry"
            ? rowMenu(entry, placeOfRow(entry), { openView, terminalHere }, showIn)
            : undefined
        }
        seen={
          search &&
          ((entry) => {
            if (entry.type !== "entry" || !entry.directory || !unseen(entry.path)) return;
            setInView((was) => ({
              root,
              paths: new Set([...(was.root === root ? was.paths : []), entry.path]),
            }));
          })
        }
        handle={list}
        ahead={(entry) => {
          // A closed directory pointed at or focused: what it holds shows at once once opened. One
          // showing nothing, as it turns out, loses its chevron at once: drawn anew for it alone.
          if (entry.type !== "entry" || !entry.directory || entry.empty || opened.has(entry.id)) {
            return;
          }
          const names = filesQuery({ path: entry.path });
          void client.prefetchQuery(names).then(() => {
            const found = client.getQueryData<Listing>(names.queryKey);
            if (found === undefined || found.count !== found.entries.length) return;
            if (found.entries.some((item) => look.hidden || !item.hidden)) return;
            setToldEmpty((told) => new Set([...told, entry.path]));
          });
          void client.prefetchQuery(filesQuery({ path: entry.path, fields }));
        }}
      />
    </ViewPage>
  );
}
