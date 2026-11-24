// The lost Terminals of the saved Layout, restored as the GUI opens it, as opening the GUI
// restores those and only those: whether their Views were shown yet or not, as a hidden Panel
// builds its View only once shown (`layout/PanelView.tsx`), which `useLayoutRestored` in
// `views/index.ts` tells this of.

import { useEffect } from "react";
import { useTerminalActions, useTerminals } from "../../api/queries";
import { notify } from "../../notice";
import type { Address } from "../address";

/** Whether the Layout restored was looked at yet: once a page, also if the Workbench is built
 * again, as one lost after that is not of the Layout as the GUI opened it, and offers Restore
 * in its View. */
let looked = false;

/** Forgets that the Layout restored was looked at, as a new page would: for tests. */
export function forgetRestored(): void {
  looked = false;
}

/** The Terminals that these Views show, each once. */
function terminalsIn(views: readonly Address[]): string[] {
  const ids = views.flatMap(({ kind, params }) =>
    kind === "terminal" && typeof params.id === "string" ? [params.id] : [],
  );
  return [...new Set(ids)];
}

/**
 * Restores the lost Terminals that the Views of the Layout restored show, once it is restored
 * (`views` not null) and the Terminals are known; once a page. The Terminals are asked for only
 * if one of these Views shows one.
 *
 * The Core decides which are lost, as it observes them first: the Terminals listed are as last
 * observed, maybe a while ago, so each listed open is asked for too, which the Core leaves as it
 * is if it finds it open still. Only one open or lost can be lost now: one ended or closing stays
 * so, and the Core refuses to restore one closing, or ended with its last screen gone.
 */
export function useRestoreLost(views: readonly Address[] | null): void {
  const ids = views === null ? [] : terminalsIn(views);
  const terminals = useTerminals(ids.length > 0).data;
  const { mutateAsync: restore } = useTerminalActions().restore;
  useEffect(() => {
    if (looked || views === null || (ids.length > 0 && terminals === undefined)) return;
    looked = true;
    for (const { id, status } of terminals ?? []) {
      if (!ids.includes(id) || (status !== "open" && status !== "lost")) continue;
      // The Core names the Terminal where it refuses one, e.g. as programs of it are left.
      restore(id).catch((error: Error) => notify(`Could not restore a terminal: ${error.message}`));
    }
  }, [views, ids, terminals, restore]);
}
