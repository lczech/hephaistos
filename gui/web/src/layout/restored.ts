// The Views the saved Layout held as the page opened: e.g. a Terminal View then restores its
// Terminal if lost, as the GUI opening restores those of its Layout, and only those.

import type { DockviewApi } from "dockview-react";
import { asAddress, viewKey } from "../views/address";

/** The Views restored, by their Panels' IDs; a Panel that shows another since is not. */
const restored = new Map<string, string>();

export function noteRestored(api: DockviewApi): void {
  for (const panel of api.panels) {
    const address = asAddress(panel.params);
    if (address) restored.set(panel.id, viewKey(address));
  }
}

/** Whether a Panel shows the View the saved Layout held there as the page opened. */
export function restoredWithLayout(panelId: string, params: unknown): boolean {
  const address = asAddress(params);
  return address != null && restored.get(panelId) === viewKey(address);
}
