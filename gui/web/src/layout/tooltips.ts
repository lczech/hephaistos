// What a View adds to the tooltip of its tab, below its title, e.g. the title a program in a
// Terminal set; by Panel, while its View shows.

import { useSyncExternalStore } from "react";

const tooltips = new Map<string, string>();
const listeners = new Set<() => void>();

export function setTooltip(panelId: string, text: string | undefined): void {
  if (text) tooltips.set(panelId, text);
  else tooltips.delete(panelId);
  for (const listener of listeners) listener();
}

export function useTooltip(panelId: string): string | undefined {
  return useSyncExternalStore(
    (changed) => {
      listeners.add(changed);
      return () => listeners.delete(changed);
    },
    () => tooltips.get(panelId),
  );
}
