import { useQueryClient } from "@tanstack/react-query";
import { useAtom } from "@tanstack/react-store";
import {
  ListChevronsDownUp,
  ListChevronsUpDown,
  StretchHorizontal,
  StretchVertical,
  TableOfContents,
  TextSearch,
  TextWrap,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import type { Schemas } from "../../api/client";
import {
  type ChangesQuery,
  type DiffQuery,
  refreshComparison,
  useChanges,
  useChangesNow,
  useDiff,
  useDiffFiles,
  useDiffs,
  useDiffsOf,
  useRepositories,
  useSetting,
} from "../../api/queries";
import { LazyDiffScroll } from "../../components/diff/LazyDiff";
import { codeThemes } from "../../components/diff/themes";
import { foldedBy, unfolding, withFolded } from "../../components/files/folds";
import { FindBar } from "../../components/find/FindBar";
import { BarEnd, BarGroup, Refresh, Toggle, ViewBar } from "../../components/ViewBar";
import { FilesFolded, FilesUnfolded } from "../../drawnIcons";
import { pathParts } from "../../paths";
import { SINCE_HEAD, shortHash, WORKING_TREE } from "../../revisions";
import { capitalised, listText, plural, skippedText } from "../../text";
import { useColorScheme } from "../../theme";
import { useNow } from "../../useNow";
import { type Params, paramValue } from "../address";
import { Gone, isGone, LoadNote, useKeptError } from "../CheckoutError";
import { checkoutName, checkoutOf } from "../checkout";
import { CommitBelow, CommitLine } from "../commits/CommitHeader";
import { ComparedPickers } from "../comparison/ComparedPickers";
import { partFolded, useFolds, withPart } from "../comparison/folds";
import { changesLook, NestedToggle } from "../comparison/look";
import {
  type Compared,
  changesText,
  comparedText,
  comparison,
  groupName,
  isUntrackedDirectory,
  noChanges,
} from "../comparison/rows";
import { findOf, NOTHING_TYPED, withFind } from "../find";
import type { ViewProps } from "../index";
import { useKeyTarget } from "../keys";
import { useTitle } from "../title";
import { ViewLink } from "../ViewLink";
import styles from "./DiffView.module.css";
import { type FileText, useDiffFind } from "./diffFind";
import { type DiffShow, FileSection } from "./FileSection";
import { diffLook } from "./look";
import { STACK, StackedDiff, stackedPaths, UNTRACKED } from "./StackedDiff";

const NARROW = 48; // rem: below, a diff shows inline, as side by side its lines would be cut

/** The file's diff the parameters name: its Checkout, what is compared (a commit against its
 * first parent, or two revisions), and its path. */
function diffQuery(params: Params): DiffQuery | undefined {
  const checkout = checkoutOf(params);
  const commit = paramValue(params.commit);
  const compared = commit === undefined ? comparison(params) : { commit };
  const path = paramValue(params.path);
  if (checkout === undefined || compared === undefined || path === undefined) return undefined;
  return { ...checkout, ...compared, path };
}

/** The two revisions a query compares, unless it is a commit's. */
function revisionsOf({ from, to }: DiffQuery): Compared | undefined {
  return from && to ? { from, to } : undefined;
}

/** What a query compares, in words: `staged`, or a commit's short hash. */
function queryText(query: DiffQuery): string {
  const revisions = revisionsOf(query);
  return revisions ? comparedText(revisions) : shortHash(query.commit ?? "");
}

/** Whether the element is narrower than `rem`; false until measured. Hidden, e.g. in a tab not
 * shown, it is 0 wide: as it was, rather than all its diffs drawn anew, inline, and back. */
function useNarrow(element: React.RefObject<HTMLElement | null>, rem: number): boolean {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    if (element.current === null) return;
    const em = Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
    const observer = new ResizeObserver(([entry]) => {
      if (entry !== undefined && entry.contentRect.width > 0) {
        setNarrow(entry.contentRect.width < rem * em);
      }
    });
    observer.observe(element.current);
    return () => observer.disconnect();
  }, [element, rem]);
  return narrow;
}

/**
 * The diffs of a comparison from one Revision to another (its parameters `from` and `to`, picked
 * in its bar), or of a commit (`commit`, its line in the bar instead), as git's patch has them,
 * highlighted: one file's (`path`), or all, one under the other, each asked for as it comes near.
 * More of a file shows on asking. Large diffs wait to be shown; untracked files, to be opened;
 * one file without changes says where its changes are now.
 */
export function DiffView({
  params,
  setParams,
  fragment,
  setFragment,
  endTyping,
  setTitle,
}: ViewProps) {
  const checkout = checkoutOf(params);
  const commit = paramValue(params.commit);
  const path = paramValue(params.path);
  const query = diffQuery(params);
  const compared = commit === undefined ? comparison(params) : undefined;
  const base = checkout && (commit === undefined ? compared : { commit });
  // All files' changes, for the stack; a commit's file, for the commit's line.
  const listQuery: ChangesQuery =
    checkout === undefined || base === undefined || (path !== undefined && commit === undefined)
      ? {}
      : { ...checkout, ...base, ...(path !== undefined && { path }) };
  const listed = useChanges(listQuery);
  const branch = listed.data?.branch; // that of HEAD, naming it in the pickers
  const error = useKeptError(listed, listQuery);
  // One file's diff, as its section asks for it: also says whether the Checkout is gone.
  const fileQuery = path === undefined ? undefined : query;
  const fileDiff = useDiff(fileQuery);
  const fileError = useKeptError(fileDiff, fileQuery);
  const gone = [error, fileError].find(isGone);
  const shown = commit === undefined ? undefined : listed.data?.commit;
  const [details, setDetails] = useState(false);
  const now = useNow(10_000);
  const { from: _, to: __, commit: ___, ...others } = params;
  const compare = (next: Compared) => setParams({ ...others, ...next });
  const [parent] = shown?.commit?.parents ?? [];
  const parentToCommit =
    parent && shown?.commit ? { from: parent, to: shown.commit.hash } : undefined;
  const client = useQueryClient();
  const repositories = useRepositories();
  const [look, setLook] = useAtom(diffLook());
  const [{ nested }] = useAtom(changesLook());
  const view = useRef<HTMLElement>(null);
  const finding = findOf(fragment);
  const setFinding = (next: typeof finding, typed = false) =>
    setFragment(withFind(fragment, next), typed);
  const findKey = useKeyTarget(finding ? undefined : "search"); // the field's, once open
  const findButton = useRef<HTMLButtonElement>(null); // focused again once the bar closes
  const narrow = useNarrow(view, NARROW);
  const [themes, unknown] = codeThemes({
    light: textSetting(useSetting("gui.code.theme_light")),
    dark: textSetting(useSetting("gui.code.theme_dark")),
  });
  const large = useSetting("gui.diff.large_lines");
  const show: DiffShow = {
    look: { ...look, split: look.split && !narrow },
    themes,
    scheme: useColorScheme(),
    large: typeof large === "number" ? large : undefined,
  };
  const what = commit !== undefined ? shortHash(commit) : compared && comparedText(compared);
  const name = checkout && checkoutName(repositories.data, checkout);
  const title = query
    ? `Diff: ${pathParts(query.path)[1]}, ${queryText(query)}`
    : name && what && `Diff: ${name}, ${what}`;
  useTitle(setTitle, title);
  const groups = path === undefined ? (listed.data?.groups ?? []) : [];
  // Files and directories (their paths ending in `/`) folded in the Checkout's stacks, in
  // every comparison; a directory's files keep theirs. All files, to fold at once: not
  // untracked ones, which are listed.
  const [folded, setFolded] = useFolds("diff", checkout);
  const of = JSON.stringify(listQuery);
  const stackedFiles = groups
    .flatMap((group) => group.changes)
    .filter((change) => change.status !== "?" && !isUntrackedDirectory(change))
    .map((change) => change.path);
  const stackFolded = partFolded(folded, STACK);
  const hidden = stackedFiles.filter((file) => foldedBy(stackFolded, file) !== undefined);
  // Finding in the diff's lines (`diffFind.ts`). One file's: all of them once its versions came,
  // as its section asked for them (read here only), the patch's until then. A stack's: all its
  // files', asked for at once as the find row opens, in the stack's order; untracked ones only
  // while open, after them. A match stepped to in a folded file unfolds it, for good.
  const versions = useDiffFiles(fileQuery, fileDiff, false);
  // The new version as last known with its patch: each answer to the diff, e.g. refetched as the
  // Checkout changes, asks for its versions again, and finding must not start over meanwhile.
  const [known, setKnown] = useState<{ path: string; patch: string; text: string | null }>();
  const stack = query === undefined && checkout && base ? { ...checkout, ...base } : undefined;
  const all = useDiffs(finding && stack);
  const [untrackedOpen, setUntrackedOpen] = useState<readonly string[]>([]);
  const untrackedDiffs = useDiffsOf(stack ?? {}, finding ? untrackedOpen : []);
  let files: FileText[] | undefined;
  if (query !== undefined) {
    // Not that of another file, shown while this one loads: finding waits for it.
    const patch = fileDiff.isPlaceholderData ? undefined : fileDiff.data?.patch;
    if (patch === null) files = [];
    else if (patch !== undefined) {
      let newText = versions.data?.new;
      if (newText !== undefined) {
        if (known?.path !== query.path || known.patch !== patch || known.text !== newText) {
          setKnown({ path: query.path, patch, text: newText });
        }
      } else if (known?.path === query.path && known.patch === patch) {
        newText = known.text; // asked again, the patch the same
      }
      files = [{ path: query.path, patch, newText }];
    }
  } else if (all.data) {
    const { diffs, texts } = all.data;
    const patches = new Map(diffs.map((diff) => [diff.change?.path, diff.patch]));
    const tracked = stackedPaths(groups, nested).flatMap((path) => {
      const patch = patches.get(path);
      return patch ? [{ path, patch, newText: texts[path] }] : [];
    });
    const opened = untrackedOpen.flatMap((path, at) => {
      const patch = untrackedDiffs[at]?.data?.patch;
      return patch ? [{ path, patch, newText: undefined }] : [];
    });
    files = [...tracked, ...opened];
  }
  // In the part it shows in: an untracked file while open, listed below the stack.
  const reveal = (path: string) => {
    const part = untrackedOpen.includes(path) ? UNTRACKED : STACK;
    const paths = partFolded(folded, part);
    if (foldedBy(paths, path) === undefined) return;
    setFolded(withPart(folded, part, withFolded(paths, path, false)));
  };
  const found = useDiffFind(files, finding, show.look.whole, reveal);
  // Why it cannot search the stack, its files not loaded, rather than searching on.
  const unsearched = query === undefined && all.error ? all.error.message : undefined;

  const sinceHead = compared?.from === SINCE_HEAD.from && compared?.to === SINCE_HEAD.to;
  const toSinceHead = (
    <button type="button" className={styles.action} onClick={() => compare(SINCE_HEAD)}>
      Since HEAD
    </button>
  );

  let body: ReactNode;
  if (checkout === undefined || base === undefined) {
    body = <p className={styles.note}>Nothing compared: open a Diff from Changes.</p>;
  } else if (query !== undefined) {
    const revisions = revisionsOf(query);
    body = (
      <FileSection
        alone
        query={query}
        show={show}
        find={found.findIn(query.path)}
        // One file of a comparison asks for no list, whose error would offer it above.
        failed={commit === undefined && !sinceHead && toSinceHead}
        unchanged={
          revisions ? (
            <Unchanged query={{ ...query, ...revisions }} params={params} setParams={setParams} />
          ) : (
            <p className={styles.note}>No changes to this file in {queryText(query)}.</p>
          )
        }
      />
    );
  } else if (listed.data === undefined) {
    // An error: above it.
    body = error ? null : <p className={styles.note}>Loading changes…</p>;
  } else if (groups.length === 0) {
    // None listed: none changed, or each one changed is left out, as its path is not UTF-8.
    const { skipped } = listed.data;
    body = (
      <p className={styles.note}>
        {skipped
          ? `${skippedText(skipped, "file")}.`
          : noChanges(compared ?? { commit: commit ?? "" })}
      </p>
    );
  } else {
    body = (
      <StackedDiff
        key={of} // untracked files opened for this comparison only
        groups={groups}
        query={listQuery}
        base={{ ...checkout, ...base }}
        show={show}
        nested={nested}
        folded={folded}
        onFoldedChange={setFolded}
        findIn={found.findIn}
        onUntrackedOpen={setUntrackedOpen}
        skipped={listed.data.skipped}
      />
    );
  }

  const choose = (key: keyof typeof look) => (on: boolean) => setLook({ ...look, [key]: on });
  if (gone) {
    return (
      <section ref={view} className={styles.view}>
        <Gone error={gone} />
      </section>
    );
  }
  // The list, or one file whose patch is that of the comparison before, while it loads.
  const stale = error !== null || listed.isPlaceholderData || fileDiff.isPlaceholderData;
  return (
    <section ref={view} className={styles.view} data-stale={stale || undefined}>
      <ViewBar>
        {checkout && compared && (
          <ComparedPickers
            checkout={checkout}
            compared={compared}
            onChange={compare}
            known={branch ? { head: branch.head, branch: branch.branch, refs: [] } : undefined}
          />
        )}
        {checkout && shown && (
          <CommitLine
            shown={shown}
            checkout={checkout}
            open={details}
            onToggle={() => setDetails(!details)}
            onCompare={parentToCommit && (() => compare(parentToCommit))}
          />
        )}
        <BarEnd>
          <BarGroup>
            {checkout && base && (
              <Toggle
                ref={(button) => {
                  findButton.current = button;
                  return findKey(button);
                }}
                label="Find in this diff"
                on={finding !== undefined}
                onChange={(on) => setFinding(on ? NOTHING_TYPED : undefined)}
                ways={[{ icon: TextSearch, title: "Find in this diff (Ctrl+F)" }]}
              />
            )}
            <Toggle
              label="Side by side"
              on={look.split}
              data-waiting={(look.split && narrow) || undefined} // inline until the Panel is wider
              onChange={choose("split")}
              ways={[
                {
                  icon: StretchVertical,
                  title: narrow
                    ? "Show old and new side by side, once the panel is wide enough"
                    : "Show old and new side by side",
                },
                { icon: StretchHorizontal, title: "Show old and new inline" },
              ]}
            />
            <Toggle
              label="Wrap"
              on={look.wrap}
              onChange={choose("wrap")}
              ways={[
                { icon: TextWrap, title: "Wrap long lines" },
                { icon: TableOfContents, title: "Scroll long lines" },
              ]}
            />
            <Toggle
              label="Whole file"
              on={look.whole}
              onChange={choose("whole")}
              ways={[
                { icon: ListChevronsUpDown, title: "Show whole files" },
                { icon: ListChevronsDownUp, title: "Show context around changes only" },
              ]}
            />
            {/* All files: folded at once, to their headers; in Changes' order, which
                directories nested change. */}
            {!query && stackedFiles.length > 0 && (
              <Toggle
                label="All files unfolded"
                on={
                  hidden.length === 0
                    ? true
                    : hidden.length === stackedFiles.length
                      ? false
                      : undefined
                }
                onChange={(on) =>
                  setFolded(
                    withPart(
                      folded,
                      STACK,
                      on
                        ? unfolding(stackFolded, stackedFiles)
                        : new Set([...stackFolded, ...stackedFiles]),
                    ),
                  )
                }
                ways={[
                  { icon: FilesUnfolded, title: "Unfold all files and directories" },
                  { icon: FilesFolded, title: "Fold all files to their headers" },
                ]}
              />
            )}
            {!query && <NestedToggle />}
          </BarGroup>
          <BarGroup>
            {/* The list and every patch of the comparison: those of the files shown are not
                keyed by the list. One file: also where its changes are now (`Unchanged`). */}
            <Refresh
              busy={listed.isFetching || fileDiff.isFetching}
              onClick={() => refreshComparison(client, { ...checkout, ...base }, path)}
            />
          </BarGroup>
          <BarGroup>
            {/* One file: all files compared so, and its history; all files: the same links as
                Changes has, the other way to see them, and the Checkout's history. */}
            {query && checkout && base && (
              <>
                <ViewLink
                  address={{ kind: "diff", params: { ...checkout, ...base } }}
                  label="Diff of all changed files"
                />
                <ViewLink
                  address={{ kind: "history", params: { ...checkout, path: query.path } }}
                  label={`Commit history of ${query.path}`}
                />
              </>
            )}
            {!query && checkout && base && (
              <>
                <ViewLink
                  address={{ kind: "changes", params: { ...checkout, ...base } }}
                  label={capitalised(changesText(base))}
                />
                <ViewLink
                  address={{ kind: "history", params: checkout }}
                  label="Commit history of this checkout"
                />
              </>
            )}
          </BarGroup>
        </BarEnd>
      </ViewBar>
      {shown && checkout && (
        <CommitBelow shown={shown} checkout={checkout} now={now} open={details} />
      )}
      {finding && (
        <FindBar
          label="Find in the diff"
          query={finding}
          onChange={setFinding}
          onTypingEnd={endTyping}
          finding={
            unsearched === undefined
              ? found.finding
              : { error: `Could not search: ${unsearched}`, busy: false, in: [] }
          }
          count={found.count}
          current={found.current}
          onStep={found.step}
          onClose={() => {
            setFinding(undefined);
            findButton.current?.focus();
          }}
        />
      )}
      {unknown.length > 0 && (
        <p className={styles.problem}>
          Unknown code {plural(unknown.length, "theme")} {listText(unknown)}: the default shows
          instead. The settings <code>gui.code.theme_light</code> and{" "}
          <code>gui.code.theme_dark</code> name themes as Shiki does.
        </p>
      )}
      {error && (
        <LoadNote error={error}>{(commit !== undefined || !sinceHead) && toSinceHead}</LoadNote>
      )}
      <LazyDiffScroll className={styles.diff} themes={themes}>
        {body}
      </LazyDiffScroll>
    </section>
  );
}

function textSetting(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

interface UnchangedProps {
  query: DiffQuery & Compared;
  params: Params;
  setParams: (params: Params) => void;
}

/** A file without changes compared so: where its changes are now, to show them instead. */
function Unchanged({ query, params, setParams }: UnchangedProps) {
  const { path } = query;
  const now = useChangesNow(query);
  if (now.data === undefined) {
    return <p className={styles.note}>{noChanges(query)}</p>;
  }
  const groups = now.data.groups.filter((group) =>
    group.changes.some((change) => change.path === path),
  );
  const options: [string, Compared][] = groups.map((group: Schemas["ChangeGroupJson"]) => [
    groupName(group),
    { from: group.from, to: group.to },
  ]);
  if (groups.length > 0) options.push(["Since HEAD", { from: "HEAD", to: WORKING_TREE }]);
  const offered = options.filter(
    ([, compared], index) =>
      !(compared.from === query.from && compared.to === query.to) &&
      options.findIndex(([, other]) => other.from === compared.from && other.to === compared.to) ===
        index,
  );
  return (
    <p className={styles.note}>
      {noChanges(query)}{" "}
      {offered.length > 0 ? "The changes are now in:" : "Nothing left: committed or discarded."}{" "}
      {offered.map(([name, compared]) => (
        <button
          key={name}
          type="button"
          className={styles.action}
          onClick={() => setParams({ ...params, ...compared })}
        >
          {name}
        </button>
      ))}
    </p>
  );
}
