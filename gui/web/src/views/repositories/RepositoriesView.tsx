import { functionalUpdate } from "@tanstack/react-table";
import { useInfo, useRepositories } from "../../api/queries";
import { useListLayout } from "../../components/list/kept";
import { LayoutToggle } from "../../components/list/LayoutToggle";
import { List } from "../../components/list/List";
import { useList } from "../../components/list/table";
import { BarEnd, BarGroup, ViewBar, ViewPage } from "../../components/ViewBar";
import { useNow } from "../../useNow";
import { loadErrorText, useKeptError } from "../CheckoutError";
import type { ViewProps } from "../index";
import { type Link, linkAction } from "../links";
import { useOpenView } from "../opening";
import { useTerminalHere } from "../terminals/here";
import { columns, rowLinks } from "./columns";
import styles from "./RepositoriesView.module.css";
import { RepositoryDetails } from "./RepositoryDetails";
import { entries, entryId, nameText, sortFragment, sorting, tone } from "./rows";

/** The Links of a row about what it is, in the first group of its menu; what git has, after. */
const OWN = new Set(["events", "explorer", "terminal"]);

/**
 * The Repositories, each with its Clones and their Worktrees within it, as `repo show` lists
 * them; the most recently active first, or as its fragment's `sort` says.
 */
export function RepositoriesView({ fragment, setFragment }: ViewProps) {
  const repositories = useRepositories();
  const error = useKeptError(repositories, null);
  const home = useInfo().data?.home;
  const now = useNow(10_000);
  const openView = useOpenView();
  const terminalHere = useTerminalHere();
  const listed = entries(repositories.data ?? []);
  const sorted = sorting(fragment);
  const [layout, setLayout] = useListLayout("repositories");
  const table = useList("repositories", layout, {
    columns,
    data: listed,
    getRowId: entryId,
    getSubRows: (entry) => entry.subRows,
    state: { sorting: sorted, expanded: true },
    onSortingChange: (change) =>
      setFragment(sortFragment(fragment, functionalUpdate(change, sorted))),
    enableSortingRemoval: false,
    meta: { now, home },
  });
  let message: string | null = null;
  if (repositories.data === undefined) {
    message = error ? loadErrorText(error) : "Loading repositories…";
  } else if (listed.length === 0) {
    message =
      "No repositories yet: register them with `hephaistos scan` or `hephaistos clone register`.";
  }
  return (
    <ViewPage>
      <ViewBar>
        <BarEnd>
          <BarGroup>
            <LayoutToggle layout={layout} onChange={setLayout} />
          </BarGroup>
        </BarEnd>
      </ViewBar>
      <List
        table={table}
        label="Repositories"
        className={styles.repositories}
        grouped
        layout={layout}
        choices={{}}
        message={message}
        problem={repositories.data === undefined && error !== null}
        stale={error !== null}
        older="repositories"
        tone={tone}
        detailsLabel="Details"
        details={(entry) => <RepositoryDetails entry={entry} now={now} home={home} />}
        menu={(entry) => {
          // As the row shows them: what it is, then what git has of it.
          const links = rowLinks(entry, home).flatMap((link) => link ?? []);
          const action = (link: Link) => linkAction(link, { openView, terminalHere });
          const own = links.filter((link) => OWN.has(link.id)).map(action);
          const git = links.filter((link) => !OWN.has(link.id)).map(action);
          const groups = [own, git].filter((group) => group.length > 0);
          return { label: `Actions on ${nameText(entry, home)}`, groups };
        }}
      />
    </ViewPage>
  );
}
