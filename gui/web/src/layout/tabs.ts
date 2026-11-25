// What the View in each Panel tells of itself (`ViewProps`): what closing it would lose. The
// Layout decides what follows, knowing nothing of what it is about: a preview kept, a question
// before closing, asked by every way of closing a Panel or showing another View in its place.
// Kept by the API of each Panel, as dockview keeps it while the Panel lasts, moved too: what a
// Panel closed told counts nowhere, and nothing is left for another, whatever its ID.

import type { DockviewApi, IDockviewPanel } from "dockview-react";
import { useSyncExternalStore } from "react";
import type { CloseQuestion, Loss, Lost } from "../views/index";
import { askToClose } from "./CloseDialog";

type Panel = Pick<IDockviewPanel, "api">;

/** How a Panel is told its facts by its View: the same functions for as long as it lasts. */
export interface Telling {
  setLoss: (loss: Loss | null) => void;
}

const told = new WeakMap<object, Loss>();
const tellings = new WeakMap<object, Telling>();
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of listeners) listener();
}

/** How a Panel is told its facts, by its View. */
export function tellingOf({ api }: Panel): Telling {
  let telling = tellings.get(api);
  if (telling === undefined) {
    telling = {
      setLoss: (loss) => {
        if (loss === told.get(api) || (loss === null && !told.has(api))) return;
        if (loss) told.set(api, loss);
        else told.delete(api);
        changed();
      },
    };
    tellings.set(api, telling);
  }
  return telling;
}

/** Forgets what the View in a Panel told, as another View shows in it, or it closes. */
export function forgetTold({ api }: Panel): void {
  if (told.delete(api)) changed();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Whether closing the View in a Panel would lose anything, as it tells. */
export function holdsLoss(panel: Panel): boolean {
  return told.has(panel.api);
}

/** Whether closing the View in a Panel would lose anything, as that changes. */
export function useHoldsLoss(panel: Panel): boolean {
  return useSyncExternalStore(subscribe, () => holdsLoss(panel));
}

/** What closing a Panel found, with the Panel. */
interface Found {
  panel: IDockviewPanel;
  found: "closed" | "kept" | Lost;
}

/**
 * Which of Panels may close, or show another View: those that lose nothing, as their Views find
 * as they are about to close, e.g. a Terminal at its prompt, which closes then; and those whose
 * loss the user chose to take. One question for each kind of loss, listing all of that kind,
 * each answer applying to all of it; Cancel keeps those asked about, and asks no further. With
 * `show`, a single Panel asked about is shown meanwhile, e.g. one behind another, closed by a
 * middle click; not where it is to show another View, which would be a step of its Group.
 */
export async function mayClose(closing: IDockviewPanel[], show = false): Promise<IDockviewPanel[]> {
  const found: Found[] = await Promise.all(
    closing.map(async (panel) => {
      const loss = told.get(panel.api);
      return { panel, found: loss ? await loss.closing() : "closed" };
    }),
  );
  const may = found.filter((each) => each.found === "closed").map((each) => each.panel);
  const asked = new Map<CloseQuestion, { panel: IDockviewPanel; lost: Lost }[]>();
  for (const { panel, found: lost } of found) {
    if (typeof lost !== "object") continue;
    asked.set(lost.question, [...(asked.get(lost.question) ?? []), { panel, lost }]);
  }
  const single = show && asked.size === 1 && [...asked.values()][0]?.length === 1;
  for (const [question, losses] of asked) {
    if (single) losses[0]?.panel.api.setActive();
    const answer = await askToClose(
      question,
      losses.map(({ lost }) => lost),
    );
    if (answer === "cancel") break;
    const done = await Promise.all(losses.map(({ lost }) => lost.answer(answer)));
    may.push(...losses.filter((_, index) => done[index]).map(({ panel }) => panel));
  }
  return may;
}

/** Closes a Panel: at once if its View told no loss, else once it may (`mayClose`), unless it
 * closed meanwhile, e.g. by its View, as its Terminal closed. */
export function closeAsked(api: DockviewApi, panel: IDockviewPanel): void {
  if (!holdsLoss(panel)) {
    panel.api.close();
    return;
  }
  void mayClose([panel], true).then((may) => {
    for (const each of may) if (api.getPanel(each.id) === each) each.api.close();
  });
}
