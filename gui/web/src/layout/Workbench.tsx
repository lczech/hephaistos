import "dockview-react/dist/styles/dockview.css";
import "./dock.css";
import { type DockviewApi, DockviewReact, type DockviewReadyEvent } from "dockview-react";
import { type RefObject, useEffect, useRef, useState } from "react";
import { letterOf } from "../../../desktop/src/letters";
import { useSetting } from "../api/queries";
import { useLayoutRestored } from "../views";
import { type Address, asAddress, viewKey } from "../views/address";
import { ShownContext } from "../views/opening";
import { CloseDialog } from "./CloseDialog";
import { evenOutByDoubleClick } from "./dividers";
import { defaultLayout, keep, keyTarget, PANEL, THEME } from "./dock";
import { GroupActions } from "./GroupActions";
import { PanelView } from "./PanelView";
import { Placeholder } from "./Placeholder";
import { savedLayout, saveLayout } from "./saved";
import { closeAsked } from "./tabs";
import { useDockRegistry } from "./ViewOpener";
import { ViewTab } from "./ViewTab";
import { keepVisits, type Visits, VisitsContext } from "./visits";

const SAVE_DELAY = 300; // ms: a drag or resize saves once, when it ends

/** Saves the Layout whenever it changes, until disposed; at once what is due as the page goes,
 * or it is disposed. */
function keepSaved(api: DockviewApi): { dispose: () => void } {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const flush = () => {
    if (timer === undefined) return;
    clearTimeout(timer);
    timer = undefined;
    saveLayout(api.toJSON());
  };
  const changes = api.onDidLayoutChange(() => {
    clearTimeout(timer);
    timer = setTimeout(flush, SAVE_DELAY);
  });
  window.addEventListener("pagehide", flush);
  return {
    dispose: () => {
      flush();
      window.removeEventListener("pagehide", flush);
      changes.dispose();
    },
  };
}

/**
 * The part of the page that is the GUI: the child of the body holding the Workbench, with the
 * title bar and the status bar (`#root`). React Aria portals its overlays to the body, beside it.
 */
function pageOf(element: HTMLElement): HTMLElement {
  const body = element.ownerDocument.body;
  let page = element;
  while (page.parentElement && page.parentElement !== body) page = page.parentElement;
  return page;
}

/**
 * Whether the focus is where the keys of the GUI run: in the GUI, or on nothing, e.g. once the
 * tab holding it closed; not in an overlay, a dialog, a menu or a popover, which keeps its keys.
 * Never while one is modal: React Aria makes the GUI `inert` then (`ariaHideOutside`), also while
 * the focus is on nothing for a moment, e.g. after a click on the dimmed page, until it puts the
 * focus back in the dialog at the next frame.
 */
function focusedIn(page: HTMLElement): boolean {
  if (page.inert) return false;
  const focused = page.ownerDocument.activeElement;
  return focused === null || focused === page.ownerDocument.body || page.contains(focused);
}

/**
 * Ctrl+W closes the active Panel, asking first where its View would lose something
 * (`closeAsked`), or the active Group once empty, unless it is the last; only the Desktop passes
 * it on, as browsers close their tab. So does Ctrl+Shift+W, which a Terminal View passes on too,
 * where Ctrl+W goes to the program, as xterm.js stops the keys it takes. Only with the focus in
 * the GUI holding `element`, that of the Workbench, or on nothing (`focusedIn`): not behind the
 * question before closing.
 */
function closeByKey(
  api: DockviewApi,
  element: RefObject<HTMLElement | null>,
): { dispose: () => void } {
  const onKey = (event: KeyboardEvent) => {
    const plain = !event.altKey && !event.metaKey;
    if (letterOf(event) !== "w" || !event.ctrlKey || !plain) return;
    event.preventDefault();
    if (element.current && !focusedIn(pageOf(element.current))) return;
    const group = api.activeGroup;
    if (api.activePanel) closeAsked(api, api.activePanel);
    else if (group && group.panels.length === 0 && api.groups.length > 1) group.api.close();
  };
  window.addEventListener("keydown", onKey);
  return { dispose: () => window.removeEventListener("keydown", onKey) };
}

/**
 * Ctrl+F goes to the active Panel's search field, the one its View names (`views/keys.ts`), its
 * text selected to type over, or presses the button opening one; without either, the browser
 * finds in the page as usual.
 */
function searchByKey(api: DockviewApi): { dispose: () => void } {
  const onKey = (event: KeyboardEvent) => {
    const plain = !event.altKey && !event.metaKey && !event.shiftKey;
    if (letterOf(event) !== "f" || !event.ctrlKey || !plain) return;
    const target = keyTarget(api.activePanel, "search");
    if (!(target instanceof HTMLElement)) return;
    event.preventDefault();
    if (!(target instanceof HTMLInputElement)) return target.click();
    target.focus();
    target.select();
  };
  window.addEventListener("keydown", onKey);
  return { dispose: () => window.removeEventListener("keydown", onKey) };
}

/** A preview dragged to another Group is kept there. */
function keepMoved(api: DockviewApi): { dispose: () => void } {
  return api.onDidMovePanel(({ panel, from, to }) => {
    if (from !== to) keep(panel);
  });
}

/** The Views shown, each Group's visible Panel's, by their keys (`viewKey`). */
function shownAddresses(api: DockviewApi): ReadonlySet<string> {
  return new Set(
    api.groups.flatMap((group) => {
      const address = asAddress(group.activePanel?.params);
      return address ? [viewKey(address)] : [];
    }),
  );
}

/** Keeps `set` given the Views shown, as Panels and Groups change. */
function keepShown(
  api: DockviewApi,
  set: (update: (shown: ReadonlySet<string>) => ReadonlySet<string>) => void,
): { dispose: () => void } {
  const update = () =>
    set((shown) => {
      const now = shownAddresses(api);
      const same = now.size === shown.size && [...now].every((address) => shown.has(address));
      return same ? shown : now;
    });
  update();
  const changes = [api.onDidLayoutChange(update), api.onDidActivePanelChange(update)];
  return {
    dispose: () => {
      for (const change of changes) change.dispose();
    },
  };
}

/** Restores the saved Layout, else gives the default one; the Views of the one restored. */
function restore(api: DockviewApi): Address[] {
  const saved = savedLayout();
  try {
    if (saved === null) defaultLayout(api);
    else {
      api.fromJSON(saved);
      return api.panels.flatMap((panel) => asAddress(panel.params) ?? []);
    }
  } catch {
    defaultLayout(api); // saved by a version that differs too much
  }
  return [];
}

/**
 * The Groups and Panels: the saved Layout, or the default one; telling Views which are shown.
 * A Group but the last closes with its last Panel, unless `gui.keep_empty_groups` keeps it.
 * What the Views of the Layout restored need of it as a whole, not only those shown, as a hidden
 * Panel builds its View only once shown (`PanelView`), the Views are told of here, by kind.
 */
export function Workbench() {
  const keepEmpty = useSetting("gui.keep_empty_groups") === true;
  const attached = useRef<{ dispose: () => void }[]>([]);
  const visits = useRef<Visits | null>(null);
  const element = useRef<HTMLDivElement>(null);
  const [shown, setShown] = useState<ReadonlySet<string>>(new Set());
  const [restored, setRestored] = useState<readonly Address[] | null>(null);
  useLayoutRestored(restored);
  const register = useDockRegistry();
  useEffect(
    () => () => {
      for (const part of attached.current) part.dispose();
      register(null);
    },
    [register],
  );
  const ready = ({ api }: DockviewReadyEvent) => {
    for (const part of attached.current) part.dispose();
    attached.current = [
      keepSaved(api),
      closeByKey(api, element),
      searchByKey(api),
      keepMoved(api),
      keepShown(api, setShown),
      evenOutByDoubleClick(api),
    ];
    setRestored(restore(api));
    visits.current = keepVisits(api); // from the Views restored
    attached.current.push(visits.current);
    register(api);
  };
  return (
    <ShownContext value={shown}>
      <VisitsContext value={visits}>
        <DockviewReact
          ref={element}
          components={{ [PANEL]: PanelView }}
          defaultTabComponent={ViewTab}
          rightHeaderActionsComponent={GroupActions}
          watermarkComponent={Placeholder}
          noPanelsOverlay="emptyGroup"
          closeEmptyGroups={!keepEmpty}
          defaultRenderer="always" // Views shown once stay drawn while hidden (`PanelView`)
          theme={THEME}
          onReady={ready}
        />
        <CloseDialog />
      </VisitsContext>
    </ShownContext>
  );
}
