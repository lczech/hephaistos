import { type HTMLAttributes, type ReactNode, useEffect, useEffectEvent, useRef } from "react";
import { useContextMenu } from "react-aria";
import { Menu, Popover } from "react-aria-components";
import popover from "./popover.module.css";

/** Where a right-click menu was asked for: on which element, at which point, and how. */
export interface MenuPlace {
  target: Element; // the element whose menu it is
  from: Element; // the element within it that was clicked, or focused for a key
  x: number; // in the viewport, as `clientX`
  y: number;
  keyboard: boolean; // by the menu key or Shift+F10: then its first item is focused
}

/**
 * The props for an element whose right-click menu `open` places: React Aria's `useContextMenu`,
 * which takes the right button, Shift+F10 and the menu key, a long press, and the keys of screen
 * readers, and keeps the browser's own menu from showing. Without `open`, or where `has` says
 * there is no menu as it is asked for, none: the event is left to the browser, which shows its
 * own menu, the Desktop none.
 */
export function useContextMenuTrigger(
  open: ((at: MenuPlace) => void) | undefined,
  has?: () => boolean,
): HTMLAttributes<HTMLElement> {
  // Whether the last key pressed asks for a menu, told apart by the key, as browsers place such a
  // menu at the element focused, as a click there; jsdom at (0, 0). And what was clicked in it.
  const menuKey = useRef(false);
  const asked = useRef<{ from: Element; keyboard: boolean } | null>(null);
  const { contextMenuProps } = useContextMenu({
    onContextMenu:
      open &&
      (({ target, x, y }) => {
        // Also for a long press on iOS and Ctrl+Enter on macOS, which React Aria takes itself.
        if (has?.() === false) return;
        const { from, keyboard } = asked.current ?? { from: target, keyboard: false };
        asked.current = null;
        const box = target.getBoundingClientRect();
        open({ target, from, x: box.left + x, y: box.top + y, keyboard });
      }),
  });
  if (open === undefined) return {};
  // Ours first, each then React Aria's own, as `mergeProps` would chain them; passed to it, they
  // would count for the React Compiler as reading refs while drawing.
  const { onKeyDown, onPointerDown, onContextMenu, ...others } = contextMenuProps;
  return {
    ...others,
    onKeyDown: (event) => {
      menuKey.current = event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey);
      onKeyDown?.(event);
    },
    onPointerDown: (event) => {
      menuKey.current = false;
      onPointerDown?.(event);
    },
    onContextMenu: (event) => {
      const keyboard = menuKey.current || (event.clientX === 0 && event.clientY === 0);
      menuKey.current = false;
      if (has?.() === false) return; // left to the browser, before React Aria keeps it from it
      asked.current = { from: event.target as Element, keyboard };
      onContextMenu?.(event);
    },
  };
}

interface Props {
  at: MenuPlace;
  label: string; // what the menu is of: `Actions on main.py`
  onClose: () => void;
  // A right-click elsewhere while it is open, at this point in the viewport: true where that
  // opens it anew; otherwise it closes, and the event is left to the browser.
  onElsewhere?: (x: number, y: number) => boolean;
  children: ReactNode; // its items
}

/**
 * A right-click menu, at the point it was asked for: React Aria's popover placed at that point
 * (`getTargetRect`), as its `MenuTrigger` places a menu opened by `trigger="contextMenu"`. It is
 * drawn over the page, so where the element asked on sits, e.g. in a Panel of dockview, does not
 * move it.
 */
export function ContextMenu({ at, label, onClose, onElsewhere, children }: Props) {
  // While it is open, React Aria makes the page inert, so that a click lands on what it lays
  // over the page, or the document, whose menu would show; a right-click within the menu is
  // taken by the menu itself.
  const elsewhere = useEffectEvent((event: globalThis.MouseEvent) => {
    if (event.defaultPrevented) return;
    if (onElsewhere?.(event.clientX, event.clientY)) event.preventDefault();
    else onClose();
  });
  useEffect(() => {
    document.addEventListener("contextmenu", elsewhere);
    return () => document.removeEventListener("contextmenu", elsewhere);
  }, []);
  return (
    <Popover
      key={`${at.x} ${at.y}`} // opened anew where asked for again
      className={popover.popover}
      triggerRef={{ current: at.target }}
      getTargetRect={() => new DOMRect(at.x, at.y, 0, 0)}
      offset={0} // at the point itself, as React Aria places a context menu
      isOpen
      onOpenChange={(open) => open || onClose()}
      placement="bottom start"
    >
      <Menu
        className={popover.menu}
        aria-label={label}
        autoFocus={at.keyboard ? "first" : true}
        onClose={onClose}
        onContextMenu={(event) => {
          event.preventDefault(); // nor is it for what lies below
          event.stopPropagation();
        }}
      >
        {children}
      </Menu>
    </Popover>
  );
}
