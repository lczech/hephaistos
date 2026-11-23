import { functionalUpdate } from "@tanstack/react-table";
import { RotateCcwSquare, Skull, SquarePen, SquarePower } from "lucide-react";
import { useEffect, useState } from "react";
import type { Schemas } from "../../api/client";
import { useInfo, useTerminalActions, useTerminals } from "../../api/queries";
import { IconButton } from "../../components/IconButton";
import { useListLayout } from "../../components/list/kept";
import { LayoutToggle } from "../../components/list/LayoutToggle";
import { List } from "../../components/list/List";
import type { RowAction } from "../../components/list/RowMenu";
import { useList } from "../../components/list/table";
import { BarEnd, BarGroup, ViewBar, ViewPage } from "../../components/ViewBar";
import { SquareTerminalPlus } from "../../drawnIcons";
import { useNow } from "../../useNow";
import { loadErrorText } from "../CheckoutError";
import { columnFilters, filteredParams, filteredTitle } from "../filters";
import type { ViewProps } from "../index";
import { clickOpening, useOpenView } from "../opening";
import { useTitle } from "../title";
import { columns, whereText } from "./columns";
import { byActivity, KILL_AFTER, STATUSES, statusOf, statusText, toneOf } from "./status";
import { type Asked, runningIn, TerminalDialog } from "./TerminalDialog";
import styles from "./TerminalsView.module.css";

type Terminal = Schemas["TerminalJson"];

const NONE: Terminal[] = [];
const CHOICES = { status: STATUSES };

/** What an action that failed says: `Could not rename api: …`. */
function failedText(what: string, error: unknown): string {
  return `Could not ${what}: ${error instanceof Error ? error.message : String(error)}`;
}

/**
 * The Terminals of this Machine, as `hephaistos terminal list` shows them: the most recently
 * active first, filtered by status as its parameters say; with what can be done to each.
 */
export function TerminalsView({ params, setParams, setTitle }: ViewProps) {
  const terminals = useTerminals();
  const actions = useTerminalActions();
  const openView = useOpenView();
  const home = useInfo().data?.home;
  const [asked, setAsked] = useState<Asked | null>(null);
  const [closing, setClosing] = useState<ReadonlyMap<string, number>>(new Map());
  const [failed, setFailed] = useState<string | null>(null); // the last action's, if it failed
  const now = useNow(closing.size > 0 ? 1_000 : 10_000); // each second while a close waits
  const filters = columnFilters(columns, params);
  const chosen = filters.find((filter) => filter.id === "status")?.value as string[] | undefined;
  const all = terminals.data ?? NONE;
  const listed = byActivity(all).filter(
    (terminal) => !chosen?.length || chosen.includes(statusOf(terminal)),
  );
  // A close asked for ends once its Terminal is gone, or no longer open.
  useEffect(() => {
    const open = new Set(all.filter((terminal) => terminal.status === "open").map(({ id }) => id));
    if ([...closing.keys()].some((id) => !open.has(id))) {
      setClosing((was) => new Map([...was].filter(([id]) => open.has(id))));
    }
  }, [all, closing]);
  const [layout, setLayout] = useListLayout("terminals");
  const table = useList("terminals", layout, {
    columns,
    data: listed,
    getRowId: (terminal) => terminal.id,
    manualFiltering: true, // by statusOf, here
    state: { columnFilters: filters },
    onColumnFiltersChange: (change) =>
      setParams(filteredParams(columns, params, functionalUpdate(change, filters))),
    meta: { now, home },
  });
  useTitle(setTitle, filteredTitle("Terminals", columns, filters, CHOICES));

  /** What an action's `mutate` takes: the last failure shown until the next action is done. */
  function told(what: string) {
    return {
      onSuccess: () => setFailed(null),
      onError: (error: unknown) => setFailed(failedText(what, error)),
    };
  }

  /** Closes a Terminal, or with `force` kills it. With `onRunning`, only at its prompt: if the
   * Core finds a program in it, it stays open, and `onRunning` gets what the Server says runs.
   * A close that fails starts no Kill timer. */
  function close(terminal: Terminal, force: boolean, onRunning?: (running: string) => void) {
    if (!force) setClosing((was) => new Map(was).set(terminal.id, Date.now()));
    const what = `${force ? "kill" : "close"} ${terminal.name}`;
    actions.close.mutate(
      { id: terminal.id, force, onlyAtPrompt: onRunning !== undefined },
      {
        onSuccess: () => setFailed(null),
        onError: (error) => {
          setClosing((was) => new Map([...was].filter(([id]) => id !== terminal.id)));
          const running = runningIn(error);
          if (running === null || !onRunning) {
            setFailed(failedText(what, error));
            return;
          }
          setFailed(null);
          onRunning(running);
        },
      },
    );
  }

  /** Whether a close asked for has not ended its Terminal in time: then it may be killed. */
  function overdue(terminal: Terminal): boolean {
    const asking = closing.get(terminal.id);
    return asking !== undefined && now - asking >= KILL_AFTER;
  }

  function rowActions(terminal: Terminal): RowAction[][] {
    const kill = overdue(terminal);
    const ending: RowAction = kill
      ? { id: "kill", label: "Kill", icon: Skull, onAction: () => close(terminal, true) }
      : {
          id: "close",
          label: "Close terminal",
          icon: SquarePower,
          onAction: () =>
            close(terminal, false, (running) =>
              setAsked({
                kind: "close",
                name: terminal.name,
                running,
                onDone: () => close(terminal, false),
              }),
            ),
        };
    const rename: RowAction = {
      id: "rename",
      label: "Rename…",
      icon: SquarePen,
      onAction: () =>
        setAsked({
          kind: "rename",
          name: terminal.name,
          onDone: (name) => actions.rename.mutateAsync({ id: terminal.id, name }),
        }),
    };
    const restore: RowAction[] =
      terminal.status === "lost"
        ? [
            {
              id: "restore",
              label: "Restore",
              icon: RotateCcwSquare,
              onAction: () => actions.restore.mutate(terminal.id, told(`restore ${terminal.name}`)),
            },
          ]
        : [];
    return [[...restore, rename], [ending]];
  }

  let message: string | null = null;
  if (terminals.data === undefined) {
    message = terminals.isError ? loadErrorText(terminals.error) : "Loading terminals…";
  } else if (listed.length === 0) {
    message = filters.length > 0 ? "No terminals match." : "No terminals yet.";
  }
  return (
    <ViewPage>
      <ViewBar>
        <BarGroup>
          <IconButton
            icon={SquareTerminalPlus}
            label="New terminal"
            title="New terminal, in the home directory"
            onClick={() => actions.create.mutate({}, told("create a terminal"))}
            disabled={actions.create.isPending}
          />
        </BarGroup>
        {failed && (
          <span className={styles.failed} role="alert">
            {failed}
          </span>
        )}
        <BarEnd>
          <BarGroup>
            <LayoutToggle layout={layout} onChange={setLayout} />
          </BarGroup>
        </BarEnd>
      </ViewBar>
      <List
        table={table}
        label="Terminals"
        layout={layout}
        choices={CHOICES}
        message={message}
        problem={terminals.data === undefined && terminals.isError}
        stale={terminals.isError}
        older="terminals"
        tone={(terminal) => (overdue(terminal) ? "warning" : toneOf(terminal))}
        squareTitle={(terminal) =>
          overdue(terminal) ? "still open after closing; kill it from its menu" : ""
        }
        detailsLabel="Terminal details"
        details={(terminal) => (
          <dl className={styles.details}>
            <dt>status</dt>
            <dd>{statusText(terminal)}</dd>
            <dt>directory</dt>
            <dd>{whereText(terminal, home)}</dd>
            <dt>started in</dt>
            <dd>{whereText({ ...terminal, current_directory: null }, home)}</dd>
            {terminal.command && (
              <>
                <dt>command</dt>
                <dd>{terminal.command.join(" ")}</dd>
              </>
            )}
          </dl>
        )}
        menu={(terminal) => ({
          label: `Actions on ${terminal.name}`,
          groups: rowActions(terminal),
        })}
        opens={(terminal) => (click) =>
          openView({ kind: "terminal", params: { id: terminal.id } }, clickOpening(click))
        }
      />
      {asked && <TerminalDialog asked={asked} onClose={() => setAsked(null)} />}
    </ViewPage>
  );
}
