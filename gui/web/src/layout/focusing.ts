import type { DockviewPanelApi } from "dockview-react";
import { type RefObject, useEffect, useRef } from "react";

/**
 * For how many frames the focus is tried, at most. dockview shows the content of a Panel (the
 * `always` renderer) only a frame after it says the Panel became active or shown, and makes a
 * tab of the active Group active a frame after the pointer goes down on it; the frames left are
 * to spare.
 */
export const FOCUS_FRAMES = 5;

/** A dialog or a menu, also a popover, which keeps the focus while open. */
const KEEPING = "[role=dialog], [role=alertdialog], [role=menu]";

/**
 * Whether the focus stays where it is: in a dialog or a menu, or on a tab that keys moved it
 * to, where dockview keeps it as keys make its Panel active, as WAI-ARIA tabs do. A click on a
 * tab focuses it too, but not visibly (`:focus-visible`).
 */
function kept(focused: Element | null): boolean {
  return focused !== null && (focused.closest(KEEPING) !== null || focused.matches(TAB_BY_KEYS));
}

const TAB_BY_KEYS = "[role=tab]:focus-visible";

/**
 * Puts the focus into the content of a Panel as it becomes active or shown, or as its View says
 * how while it is active, e.g. once built: by the focus its View gives (`focusWith` of its
 * `ViewProps`), if it gives one. Tried once a frame, for `FOCUS_FRAMES` at most, until the focus
 * is in `content`; never while the Panel is not active, nor where the focus is `kept`.
 *
 * A workaround kept (docs/development.md): dockview moves no focus into a Panel, whose content
 * it still hides for a frame as it says the Panel became active, and a click on its tab
 * focuses the tab after that.
 */
export function useFocusing(
  api: DockviewPanelApi,
  content: RefObject<HTMLElement | null>,
): (focus: (() => void) | undefined) => void {
  const focus = useRef<(() => void) | undefined>(undefined);
  const start = useRef(() => {});
  useEffect(() => {
    let frame = 0;
    let left = 0;
    const attempt = () => {
      const element = content.current;
      if (element === null || focus.current === undefined || !api.isActive || left <= 0) return;
      left -= 1;
      if (inside(element) || kept(element.ownerDocument.activeElement)) return;
      focus.current();
      if (!inside(element)) frame = requestAnimationFrame(attempt);
    };
    start.current = () => {
      cancelAnimationFrame(frame);
      left = FOCUS_FRAMES;
      frame = requestAnimationFrame(attempt);
    };
    const active = api.onDidActiveChange(({ isActive }) => {
      if (isActive) start.current();
    });
    const visible = api.onDidVisibilityChange(({ isVisible }) => {
      if (isVisible && api.isActive) start.current();
    });
    if (api.isActive) start.current(); // e.g. just opened: before this, its events went unheard
    return () => {
      cancelAnimationFrame(frame);
      start.current = () => {};
      active.dispose();
      visible.dispose();
    };
  }, [api, content]);
  return (given) => {
    focus.current = given;
    if (given !== undefined && api.isActive) start.current();
  };
}

/** Whether the focus is in `element`. */
function inside(element: HTMLElement): boolean {
  return element.contains(element.ownerDocument.activeElement);
}
