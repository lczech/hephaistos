import { functionalUpdate } from "@tanstack/react-table";
import { useLog } from "../../api/queries";
import { useListLayout } from "../../components/list/kept";
import { LayoutToggle } from "../../components/list/LayoutToggle";
import { List } from "../../components/list/List";
import { useList } from "../../components/list/table";
import { BarEnd, BarGroup, ViewBar, ViewPage } from "../../components/ViewBar";
import { useNow } from "../../useNow";
import { withParam } from "../address";
import { loadErrorText, useKeptError } from "../CheckoutError";
import type { ViewProps } from "../index";
import { useTitle } from "../title";
import { logChoices, logColumnFilters, logFilters, logParams, logTitle } from "./choices";
import { columns } from "./columns";
import { LogDetails } from "./LogDetails";
import styles from "./LogView.module.css";
import { type LogEntry, levelName, levelTone } from "./logText";

const NONE: LogEntry[] = [];

/**
 * What hephaistos did on this Machine, newest first: as `hephaistos log show --reverse` shows
 * it, filtered by its parameters as that is by its options.
 */
export function LogView({ params, setParams, setTitle }: ViewProps) {
  const filters = logFilters(params);
  const log = useLog(filters);
  const error = useKeptError(log, filters);
  const now = useNow(10_000);
  const pages = log.data?.pages;
  const listed = pages?.flatMap((page) => page.entries) ?? NONE;
  const columnFilters = logColumnFilters(params);
  const [layout, setLayout] = useListLayout("log");
  const table = useList("log", layout, {
    columns,
    data: listed,
    getRowId: (entry) => entry.position,
    // The Server filters: the filters are the View's parameters, and changing one changes those.
    manualFiltering: true,
    state: { columnFilters },
    onColumnFiltersChange: (change) =>
      setParams(logParams(params, functionalUpdate(change, columnFilters))),
    meta: { now },
  });
  const choices = logChoices(params);
  const title = logTitle(columnFilters, choices);
  useTitle(setTitle, title);
  let message: string | null = null;
  let problem = false;
  if (pages === undefined) {
    message = error ? loadErrorText(error) : "Loading the log…";
    problem = error !== null;
  } else if (listed.length === 0) {
    // None of the filters before says nothing of those asked for: theirs are still to come.
    if (log.isPlaceholderData) message = "Loading the log…";
    else message = columnFilters.length > 0 ? "No records match." : "No records yet.";
  } else if (pages.some((page) => page.skipped > 0)) {
    message = "Some lines in the log files are not records.";
    problem = true;
  }
  const onlyProcess = ({ record }: LogEntry) => {
    const pid = String(record.pid);
    if (record.pid === undefined || filters.pid === Number(pid)) return undefined;
    const process = typeof record.process === "string" ? [record.process] : [];
    return () => setParams(withParam(withParam(params, "process", process), "pid", [pid]));
  };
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
        label="Records"
        className={styles.log}
        layout={layout}
        choices={choices}
        message={message}
        problem={problem}
        stale={error !== null || log.isPlaceholderData}
        paging={log}
        older="records"
        tone={(entry) => levelTone(entry.record)}
        squareTitle={(entry) => levelName(entry.record)}
        detailsLabel="Record details"
        details={(entry) => <LogDetails entry={entry} now={now} onlyProcess={onlyProcess(entry)} />}
      />
    </ViewPage>
  );
}
