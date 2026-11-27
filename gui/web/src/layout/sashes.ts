// Double-clicking a sash between Groups distributes the sizes of the split it divides
// (`splits.ts`): all its parts, not only the two beside it. Dockview has no event for it, nor a
// way to name the split of a sash. So, alone in the GUI (`gui/lint/dock-elements.grit` keeps the
// rest to dockview's API), this reads dockview's elements: its sashes (`dv-sash`) and how its
// grid nests them, as dockview's own `getGridLocation` does. A browser test keeps watch on both
// (`sashes.browser.test.tsx`).

import type { DockviewApi } from "dockview-react";
import { distribute } from "./splits";

const SASH = "dv-sash";
const GRID = "dv-grid-view"; // what holds the top split
// A split's elements: its node, holding its own splitview's container (`dv-split-view-container`),
// whose views' container (`dv-view-container`) holds a view (`dv-view`) for each part.
const UP_A_PART = 3; // from a part's view to the node of the split it is in

/**
 * The location of the split whose node this is: the indexes of its parts down from the top, as
 * dockview's are; `undefined` where its elements are not nested as dockview's grid nests them.
 */
export function splitLocation(node: Element): number[] | undefined {
  const view = node.parentElement;
  if (view === null) return undefined;
  if (view.classList.contains(GRID)) return [];
  if (!view.classList.contains("dv-view") || view.parentElement === null) return undefined;
  let above: Element | null = view;
  for (let step = 0; step < UP_A_PART && above !== null; step++) above = above.parentElement;
  if (above === null) return undefined;
  const rest = splitLocation(above);
  return rest && [...rest, [...view.parentElement.children].indexOf(view)];
}

/** The split node a sash divides: its splitview's container's parent. */
function sashNode(sash: Element): Element | null {
  return sash.closest(".dv-split-view-container")?.parentElement ?? null;
}

/** Distributes the sizes of a split when one of its sashes is double-clicked, until disposed. */
export function distributeByDoubleClick(api: DockviewApi): { dispose: () => void } {
  const onDoubleClick = (event: MouseEvent) => {
    const sash = event.target instanceof Element ? event.target.closest(`.${SASH}`) : null;
    const node = sash && sashNode(sash);
    const location = node && splitLocation(node);
    if (location) distribute(api, location);
  };
  window.addEventListener("dblclick", onDoubleClick);
  return { dispose: () => window.removeEventListener("dblclick", onDoubleClick) };
}
