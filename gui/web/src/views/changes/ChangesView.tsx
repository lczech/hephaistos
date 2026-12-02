import { useQueryClient } from "@tanstack/react-query";
import { useAtom } from "@tanstack/react-store";
import { LayoutList, List as ListIcon } from "lucide-react";
import { useState } from "react";
import { type ChangesQuery, refreshChanges, useChanges, useRepositories } from "../../api/queries";
import { List, type Opening } from "../../components/list/List";
import { BarEnd, BarGroup, Refresh, Toggle, ViewBar, ViewPage } from "../../components/ViewBar";
import { FoldersFolded, FoldersUnfolded } from "../../drawnIcons";
import { SINCE_HEAD, shortHash } from "../../revisions";
import { useNow } from "../../useNow";
import { type Address, type Params, paramValue } from "../address";
import { Gone, isGone, LoadNote, useKeptError } from "../CheckoutError";
import { checkoutName, checkoutOf } from "../checkout";
import { CommitBelow, CommitLine } from "../commits/CommitHeader";
import { ComparedPickers } from "../comparison/ComparedPickers";
import listStyles from "../comparison/changes.module.css";
import { useFolds } from "../comparison/folds";
import { changesLook, NestedToggle } from "../comparison/look";
import {
  arrowText,
  type Compared,
  comparison,
  DEFAULT_SORT,
  type Entry,
  isUntrackedDirectory,
  noChanges,
  SORTS,
} from "../comparison/rows";
import { useChangesTable } from "../comparison/table";
import type { ViewProps } from "../index";
import { clickOpening, useIsShown, useOpenView } from "../opening";
import { sortingOf, withSorting } from "../sorting";
import { useTitle } from "../title";
import { ViewLink } from "../ViewLink";
import styles from "./ChangesView.module.css";

/**
 * What changed in a Checkout, as git reads it now: from one Revision to another (its parameters
 * `from` and `to`, picked in its bar), without them since HEAD, in the groups `git status` shows
 * unless chosen together; or what a commit changed (`commit`), its line in the bar instead.
 * Groups and directories open and close, and so do untracked directories, whose files are asked for
 * once opened.
 */
export function ChangesView({ params, setParams, fragment, setFragment, setTitle }: ViewProps) {
  const checkout = checkoutOf(params);
  const commit = paramValue(params.commit);
  const picked = comparison(params) ?? SINCE_HEAD;
  const sinceHead = picked.from === SINCE_HEAD.from && picked.to === SINCE_HEAD.to;
  // Since HEAD, staged changes apart as `git status` shows them, unless chosen together.
  const [look, setLook] = useAtom(changesLook());
  const grouped = commit === undefined && sinceHead && look.grouped;
  const compared = commit === undefined && !grouped ? picked : undefined;
  const query: ChangesQuery = { ...checkout, ...(commit === undefined ? compared : { commit }) };
  const changes = useChanges(query);
  const error = useKeptError(changes, query);
  const client = useQueryClient();
  const repositories = useRepositories();
  const now = useNow(10_000);
  const name = checkout && checkoutName(repositories.data, checkout);
  const shown = changes.data?.commit;
  const [details, setDetails] = useState(false); // a commit's, below the bar
  let comparing = compared && !sinceHead ? `, ${arrowText(compared)}` : "";
  if (commit !== undefined) {
    const subject = shown?.commit?.subject;
    comparing = `, ${shortHash(commit)}${subject ? ` ${subject}` : ""}`;
  }
  const title = name && `Changes: ${name}${comparing}`;
  useTitle(setTitle, title);
  const groups = changes.data?.groups ?? [];
  // The rows are of the query answered: while the next answer loads, the one before.
  const answered = changes.data?.query ?? query;
  const answeredCommit = answered.commit ?? undefined;

  const sorted = sortingOf(fragment, SORTS, DEFAULT_SORT);
  const [folded, setFolded] = useFolds("changes", checkout);
  const { table, vars, folds, layout, directories } = useChangesTable({
    query: answered,
    groups,
    folded,
    onFoldedChange: setFolded,
    sorted,
    onSortedChange: (next) => setFragment(withSorting(fragment, next, DEFAULT_SORT)),
    nested: look.nested,
    totalled: true,
    skipped: changes.data?.skipped,
  });
  // A file's row opens its diff, as a link does.
  const openView = useOpenView();
  const isShown = useIsShown();
  const diffOf = (entry: Entry): Address | undefined => {
    if (entry.type !== "change" || isUntrackedDirectory(entry.change) || checkout === undefined)
      return;
    const { group, change } = entry;
    const states: Params =
      answeredCommit === undefined
        ? { from: group.from, to: group.to }
        : { commit: answeredCommit };
    return { kind: "diff", params: { ...checkout, ...states, path: change.path } };
  };
  const opens = (entry: Entry) => {
    const diff = diffOf(entry);
    return diff && ((how: Opening) => openView(diff, clickOpening(how)));
  };
  const showing = (entry: Entry) => {
    const diff = diffOf(entry);
    return diff !== undefined && isShown(diff);
  };
  let message: string | null = null;
  // None listed but some left out, as their paths are not UTF-8: the last row says so.
  const none = groups.length === 0 && !changes.data?.skipped;
  if (checkout === undefined) {
    message = "No checkout: open Changes from a clone or worktree in Repositories.";
  } else if (changes.data === undefined) {
    message = error ? null : "Loading changes…"; // an error: above the table
  } else if (answeredCommit !== undefined) {
    if (none && shown?.commit) message = noChanges({ commit: answeredCommit });
  } else if (none) {
    const { from, to } = answered;
    message = noChanges(from && to ? { from, to } : SINCE_HEAD);
  }
  const { from: _, to: __, commit: ___, ...others } = params;
  // Since HEAD as no `from` and `to`: one address for it.
  const compare = (next: Compared) =>
    setParams(
      next.from === SINCE_HEAD.from && next.to === SINCE_HEAD.to ? others : { ...others, ...next },
    );
  const branch = changes.data?.branch;
  // A commit's changes, to compare other Revisions from: its first parent to it.
  const [parent] = shown?.commit?.parents ?? [];
  const ofCommit = parent && shown?.commit ? { from: parent, to: shown.commit.hash } : undefined;
  if (isGone(error)) {
    return (
      <ViewPage>
        <Gone error={error} />
      </ViewPage>
    );
  }
  return (
    <ViewPage>
      <ViewBar>
        {checkout && commit === undefined && (
          <ComparedPickers
            checkout={checkout}
            compared={picked}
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
            onCompare={ofCommit && (() => compare(ofCommit))}
          />
        )}
        {checkout && (
          <BarEnd>
            <BarGroup>
              {commit === undefined && sinceHead && (
                <Toggle
                  label="Groups"
                  on={look.grouped}
                  onChange={(on) => setLook({ ...look, grouped: on })}
                  ways={[
                    {
                      icon: LayoutList,
                      title:
                        "Show changes grouped like `git status`: staged, not staged, untracked, unmerged",
                    },
                    {
                      icon: ListIcon,
                      title: "Show all changes since the last commit in one list, each file once",
                    },
                  ]}
                />
              )}
              {directories && (
                <Toggle
                  label="All directories unfolded"
                  on={directories.open}
                  onChange={directories.setOpen}
                  ways={[
                    { icon: FoldersUnfolded, title: "Unfold all directories" },
                    { icon: FoldersFolded, title: "Fold all directories" },
                  ]}
                />
              )}
              <NestedToggle />
            </BarGroup>
            <BarGroup>
              <Refresh
                busy={changes.isFetching}
                // This query alone: its list and its untracked directories, not other comparisons
                // or Checkouts.
                onClick={() => refreshChanges(client, query)}
              />
            </BarGroup>
            <BarGroup>
              <ViewLink
                address={{
                  kind: "diff",
                  params: { ...checkout, ...(commit === undefined ? picked : { commit }) },
                }}
                label="Diff of these changes"
                quiet={changes.data !== undefined && groups.length === 0}
              />
              <ViewLink
                address={{ kind: "history", params: checkout }}
                label="Commit history of this checkout"
              />
            </BarGroup>
          </BarEnd>
        )}
      </ViewBar>
      {shown && checkout && (
        <CommitBelow shown={shown} checkout={checkout} now={now} open={details} />
      )}
      {error && (
        <LoadNote error={error}>
          {(commit !== undefined || !sinceHead) && (
            <button type="button" className={styles.action} onClick={() => compare(SINCE_HEAD)}>
              Since HEAD
            </button>
          )}
        </LoadNote>
      )}
      <List
        table={table}
        label="Changes"
        className={listStyles.columns}
        vars={vars}
        grouped
        tree
        layout={layout}
        oneLine
        choices={{}}
        message={message}
        stale={error !== null || changes.isPlaceholderData}
        older="changes"
        detailsLabel="Details"
        details={() => null}
        folds={folds}
        plain={(entry) => !folds(entry)}
        opens={opens}
        showing={showing}
      />
    </ViewPage>
  );
}
