import { useQueryClient } from "@tanstack/react-query";
import { functionalUpdate } from "@tanstack/react-table";
import { RotateCcwSquare, Skull, SquarePen, SquarePower } from "lucide-react";
import { useState } from "react";
import type { Schemas } from "../../api/client";
import { KEYS, useInfo, useObserve, useTerminalActions, useTerminals } from "../../api/queries";
import { IconButton } from "../../components/IconButton";
import { useListLayout } from "../../components/list/kept";
import { LayoutToggle } from "../../components/list/LayoutToggle";
import { List } from "../../components/list/List";
import type { RowAction } from "../../components/list/RowMenu";
import { useList } from "../../components/list/table";
import { BarEnd, BarGroup, Refresh, ViewBar, ViewPage } from "../../components/ViewBar";
import { SquareTerminalPlus } from "../../drawnIcons";
import { errorMessage } from "../../text";
import { useNow } from "../../useNow";
import { loadErrorText } from "../CheckoutError";
import { columnFilters, filteredParams, filteredTitle } from "../filters";
import type { ViewProps } from "../index";
import { clickOpening, useOpenView } from "../opening";
import { useTitle } from "../title";
import { columns, whereText } from "./columns";
import { byActivity, killable, leftText, STATUSES, statusOf, statusText, toneOf } from "./status";
import { type Asked, runningIn, TerminalDialog } from "./TerminalDialog";
import styles from "./TerminalsView.module.css";

type Terminal = Schemas["TerminalJson"];

const NONE: Terminal[] = [];
const CHOICES = { status: STATUSES };

/** What an action that failed says, in the words of the Core, which names the Terminal where
 * the failure is about it: `Could not restore a terminal: 'make' is still running in terminal api;
 * …`, as the GUI says of one not restored as it opens. */
function failedText(what: string, error: unknown): string {
  return `Could not ${what}: ${errorMessage(error)}`;
}

/**
 * The Terminals of this Machine, as `hephaistos terminal list` shows them: the most recently
 * active first, filtered by status as its parameters say; with what can be done to each.
 * They are as last observed, so Refresh asks for a pass, which observes them too.
 */
export function TerminalsView({ params, setParams, setTitle }: ViewProps) {
  const terminals = useTerminals();
  const actions = useTerminalActions();
  const client = useQueryClient();
  const observing = useObserve();
  const openView = useOpenView();
  const home = useInfo().data?.home;
  const [asked, setAsked] = useState<Asked | null>(null);
  const [failed, setFailed] = useState<string | null>(null); // the last action's, if it failed
  const now = useNow(10_000);
  const filters = columnFilters(columns, params);
  const chosen = filters.find((filter) => filter.id === "status")?.value as string[] | undefined;
  const all = terminals.data ?? NONE;
  const listed = byActivity(all).filter(
    (terminal) => !chosen?.length || chosen.includes(statusOf(terminal)),
  );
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

  /** Closes a Terminal, or with `force` kills it, or what is left of it. With `onRunning`, only
   * at its prompt: if the Core finds a program in it, it stays open, and `onRunning` gets what
   * the Server says runs. What ignores SIGHUP keeps it closing, as the Core says, and its row
   * offers Kill once the Core names what is still running. */
  function close(terminal: Terminal, force: boolean, onRunning?: (running: string) => void) {
    const what = `${force ? "kill" : "close"} a terminal`;
    actions.close.mutate(
      { id: terminal.id, force, onlyAtPrompt: onRunning !== undefined },
      {
        onSuccess: () => setFailed(null),
        onError: (error) => {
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

  /** What can be done to a Terminal: none to one closing, until Kill is offered; Kill, not
   * Close, where programs of it are left, e.g. of one lost as its tmux server ended. */
  function rowActions(terminal: Terminal): RowAction[][] | undefined {
    const kill: RowAction = {
      id: "kill",
      label: "Kill processes",
      icon: Skull,
      onAction: () => close(terminal, true),
    };
    if (terminal.status === "closing") return killable(terminal) ? [[kill]] : undefined;
    const ending: RowAction = killable(terminal)
      ? kill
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
      onAction: () => setAsked({ kind: "rename", id: terminal.id, name: terminal.name }),
    };
    const restore: RowAction[] =
      terminal.status === "lost"
        ? [
            {
              id: "restore",
              label: "Restore",
              icon: RotateCcwSquare,
              onAction: () => actions.restore.mutate(terminal.id, told("restore a terminal")),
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
          <BarGroup>
            <Refresh
              busy={terminals.isFetching || observing.isPending}
              onClick={() => {
                void client.invalidateQueries({ queryKey: KEYS.terminals });
                observing.mutate(undefined, told("observe the terminals"));
              }}
            />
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
        tone={toneOf}
        squareTitle={(terminal) =>
          killable(terminal) ? `${leftText(terminal)}; kill it from its menu` : ""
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
        menu={(terminal) => {
          const groups = rowActions(terminal);
          return groups && { label: `Actions on ${terminal.name}`, groups };
        }}
        opens={(terminal) => (click) =>
          openView({ kind: "terminal", params: { id: terminal.id } }, clickOpening(click))
        }
      />
      {asked && <TerminalDialog asked={asked} onClose={() => setAsked(null)} />}
    </ViewPage>
  );
}
