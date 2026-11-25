import type { ComponentType } from "react";
import type { Address, Params } from "./address";
import { ChangesView } from "./changes/ChangesView";
import { ConfigView } from "./config/ConfigView";
import { DbView } from "./db/DbView";
import { DiffView } from "./diff/DiffView";
import { EventsView } from "./events/EventsView";
import { ExplorerView } from "./explorer/ExplorerView";
import { GraphView } from "./graph/GraphView";
import { HistoryView } from "./history/HistoryView";
import type { KindName } from "./kinds";
import { LogView } from "./log/LogView";
import { RepositoriesView } from "./repositories/RepositoriesView";
import { StatusView } from "./status/StatusView";
import { useRestoreLost } from "./terminal/restoring";
import { TerminalView, UnshownTerminalView } from "./terminal/TerminalView";
import { TerminalsView } from "./terminals/TerminalsView";

/**
 * What a View gets: its address's parameters, what it shows, and its fragment, how it is looked at
 * (`views/address.ts`); ways to change them, and what its tab says.
 */
export interface ViewProps {
  params: Params;
  // Shows others instead, e.g. when filtered, keeping the fragment; `typed`: by a key, going on
  // with the step of the key before (`layout/visits.ts`).
  setParams: (params: Params, typed?: boolean) => void;
  fragment: Params;
  // Shows what it shows otherwise, e.g. sorted or searched; `typed` as for `setParams`.
  setFragment: (fragment: Params, typed?: boolean) => void;
  // Typing is done, e.g. on Enter or leaving the field: the next key is another step back.
  endTyping: () => void;
  setTitle: (title: string) => void; // if not just the kind's name
  setTooltip?: (text: string | undefined) => void; // below the title in its tab's tooltip
  close?: () => void; // closes what holds it, e.g. once the stream of its Terminal says it closed
  // How to focus it, e.g. where it takes keys, once what holds it becomes active or shown;
  // `undefined` once that is gone. Unless given, the focus stays where it is.
  focusWith?: (focus: (() => void) | undefined) => void;
  // What closing it would lose, while it would, else null: what holds it asks it before closing
  // it, or showing another View in its place, and keeps it from being replaced as a preview
  // (`layout/tabs.ts`); the same function while it is held.
  setLoss?: (loss: Loss | null) => void;
}

/** What closing a View would lose, as what holds it asks before closing it. */
export interface Loss {
  /**
   * Asked as it is about to close: lets go of what it holds where that loses nothing, e.g.
   * closes a Terminal at its prompt, and says so (`closed`); else what closing would lose, to ask
   * about; or `kept`, so that it stays, e.g. as the close failed, which the View shows itself.
   */
  closing: () => Promise<"closed" | "kept" | Lost>;
}

/** What closing a View would lose, as the question before closing names it. */
export interface Lost {
  question: CloseQuestion; // the same for all of a kind: one question for each
  key: string; // e.g. the ID of a Terminal
  label: string; // what the question names, e.g. the name of a Terminal
  detail?: string; // e.g. the program running in it
  /** Does what the user chose, one of `question.answers`: whether it may close then. */
  answer: (answer: string) => Promise<boolean>;
}

/** The question before closing, for one kind of loss, e.g. programs running in Terminals. */
export interface CloseQuestion {
  title: (lost: readonly Lost[]) => string;
  text: (lost: readonly Lost[]) => string; // below what it lists, e.g. what each answer does
  // The answers besides Cancel, which closes nothing, in their order: an ID, and the text of its
  // button, for one and for several.
  answers: readonly { id: string; label: string; several: string }[];
  focused: string; // the answer Enter takes, or "cancel"
}

type View = ComponentType<ViewProps>;

/**
 * What stands for a View whose Panel was never shown, as a Panel builds its View only once shown
 * (`layout/PanelView.tsx`): its parameters, and ways to tell what closing it would lose, as its
 * View would (`setLoss`), and to show its Panel, e.g. so that its View shows why it stays.
 */
export interface UnshownProps {
  params: Params;
  setLoss: (loss: Loss | null) => void;
  show: () => void;
}

/** For each kind whose Views tell what closing them would lose, what stands for one never
 * shown, drawing nothing: so that closing its Panel loses no more than closing it shown. */
const UNSHOWN: Partial<Record<KindName, ComponentType<UnshownProps>>> = {
  terminal: UnshownTerminalView,
};

/** Each kind's View. Views know nothing of Panels: `layout/` places them. */
export const VIEWS: Record<string, View> = {
  repositories: RepositoriesView,
  status: StatusView,
  events: EventsView,
  changes: ChangesView,
  diff: DiffView,
  history: HistoryView,
  graph: GraphView,
  explorer: ExplorerView,
  terminals: TerminalsView,
  terminal: TerminalView,
  log: LogView,
  config: ConfigView,
  db: DbView,
} satisfies Record<KindName, View>;

export function viewComponent(kind: string): View | undefined {
  return Object.hasOwn(VIEWS, kind) ? VIEWS[kind] : undefined;
}

export function unshownComponent(kind: string): ComponentType<UnshownProps> | undefined {
  return Object.hasOwn(UNSHOWN, kind) ? UNSHOWN[kind as KindName] : undefined;
}

/**
 * What the Views of a Layout restored need of it as a whole, by kind, not only those shown, as a
 * hidden Panel builds its View only once shown: `views`, the addresses of all its Views, once
 * `layout/` restored it, else null. Their lost Terminals are restored (`terminal/restoring.ts`).
 */
export function useLayoutRestored(views: readonly Address[] | null): void {
  useRestoreLost(views);
}
