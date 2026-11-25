import {
  type DockviewApi,
  type DockviewGroupPanel,
  type DockviewTheme,
  type IDockviewGroupPanel,
  type IDockviewPanel,
  themeLight,
} from "dockview-react";
import { flash } from "../components/flash";
import { type Address, asAddress, viewKey } from "../views/address";
import type { KeyTarget } from "../views/keys";
import { previews, viewTitle } from "../views/kinds";
import type { Opening } from "../views/opening";
import { besideOf } from "./beside";

export const PANEL = "view"; // dockview's one component: every Panel shows the View its parameters name
export const PREVIEW = "preview"; // a Panel parameter, beside View parameters: true while a preview

/** dockview's light theme for sizes and behaviour; `dock.css` gives it our colours. */
export const THEME: DockviewTheme = {
  ...themeLight,
  name: "hephaistos",
  className: `${themeLight.className} hephaistos-dock`,
};

const REPOSITORIES: Address = { kind: "repositories", params: {} };
const EVENTS: Address = { kind: "events", params: {} };

/** Whether a Panel with these parameters shows a preview: never one of a kind that is never a
 * preview, also as a Layout saved before says so. */
export function isPreview(params: Record<string, unknown> | undefined): boolean {
  return params?.[PREVIEW] === true && previews(String(params.kind));
}

/** Makes a preview Panel an ordinary one, which the next preview no longer replaces. */
export function keep(panel: IDockviewPanel | undefined): void {
  if (isPreview(panel?.params)) panel?.api.updateParameters({ [PREVIEW]: undefined });
}

// The tab of each Panel, ours within that of dockview, by Panel ID; see `ViewTab`.
const tabs = new Map<string, HTMLElement>();

/** Notes a Panel's tab, or that it is gone. */
export function noteTab(panel: string, element: HTMLElement | null): void {
  if (element === null) tabs.delete(panel);
  else tabs.set(panel, element);
}

/** Marks a Panel's tab for a moment, to show where a View already open is. */
function flashTab(panel: IDockviewPanel): void {
  flash(tabs.get(panel.id));
}

// Where keys go in each Panel's View, by the Panel's ID; see `views/keys.ts`.
const keyTargets = new Map<string, Map<KeyTarget, HTMLElement>>();

/** Notes where a key goes in a Panel's View, or that it no longer goes there. */
export function noteKeyTarget(panel: string, target: KeyTarget, element: HTMLElement | null) {
  const targets = keyTargets.get(panel) ?? new Map<KeyTarget, HTMLElement>();
  if (element === null) targets.delete(target);
  else targets.set(target, element);
  if (targets.size === 0) keyTargets.delete(panel);
  else keyTargets.set(panel, targets);
}

/** Where a key goes in a Panel's View, if it says. */
export function keyTarget(panel: IDockviewPanel | undefined, target: KeyTarget) {
  return panel && keyTargets.get(panel.id)?.get(target);
}

// The run of keys going on in each Panel's View, e.g. typing a search, by its number; see
// `layout/visits.ts`.
const typing = new WeakMap<object, number>();
let runs = 0;

/**
 * Notes whether a Panel's View is changed by a key: a run of them is one step back, until
 * something else changes it or typing is done, e.g. on leaving the field.
 */
export function noteTyped(panel: Pick<IDockviewPanel, "api">, typed: boolean): void {
  if (!typed) typing.delete(panel.api);
  else if (!typing.has(panel.api)) typing.set(panel.api, ++runs);
}

/** The run of keys a Panel's View was last changed by, while it goes on. */
export function typingRun(panel: Pick<IDockviewPanel, "api">): number | undefined {
  return typing.get(panel.api);
}

// How many Views each Panel showed before its own, by its API; see `showIn`.
const shown = new WeakMap<object, number>();

/** Which of the Views shown in a Panel its own is, to build each anew; 0 for its first. */
export function shownCount(panel: Pick<IDockviewPanel, "api">): number {
  return shown.get(panel.api) ?? 0;
}

/**
 * Shows another View in a Panel, as its address looks at it. Another View is built anew, so it
 * starts at its top, not at the last one's scroll positions; the same one, looked at otherwise,
 * stays as it is.
 */
export function showIn(panel: IDockviewPanel, { kind, params, fragment }: Address): void {
  noteTyped(panel, false);
  const was = asAddress(panel.params);
  if (was === null || viewKey(was) !== viewKey({ kind, params }))
    shown.set(panel.api, shownCount(panel) + 1);
  panel.api.updateParameters({ kind, params, fragment });
  panel.api.setTitle(viewTitle({ kind, params }));
}

/** The Group beside `from`, if it is not alone; see `besideOf`. */
function besideGroup(api: DockviewApi, from: IDockviewGroupPanel): DockviewGroupPanel | undefined {
  const others = api.groups.filter(
    (group) => group.id !== from.id && group.api.location.type === "grid",
  );
  const box = api.groups.find((group) => group.id === from.id)?.api.boundingBox;
  const boxes = others.flatMap((group) => {
    const other = group.api.boundingBox;
    return other ? [{ item: group, box: other }] : [];
  });
  return (box && besideOf(box, boxes)) ?? others[0]; // the first before the Groups have sizes
}

/**
 * Shows a View: focuses a Panel showing it, flashing its tab, or opens one in `from`'s Group (by
 * default the active one), or beside it. A preview replaces the View of that Group's preview
 * Panel, if any; a View of a kind that is never a preview opens as an ordinary Panel.
 */
export function openView(
  api: DockviewApi,
  address: Address,
  asked: Opening = {},
  from: IDockviewGroupPanel | undefined = api.activeGroup,
): IDockviewPanel {
  const opening = { ...asked, preview: asked.preview === true && previews(address.kind) };
  // The same View, however it is looked at there: as it is.
  const key = viewKey(address);
  const open = api.panels.find((panel) => {
    const shown = asAddress(panel.params);
    return shown !== null && viewKey(shown) === key;
  });
  if (open !== undefined) {
    if (!opening.preview) keep(open);
    open.api.setActive();
    flashTab(open);
    return open;
  }
  const { kind, params, fragment } = address;
  const title = viewTitle(address);
  const group = from && opening.beside ? besideGroup(api, from) : from;
  const replaced = opening.preview
    ? group?.panels.find((panel) => isPreview(panel.params))
    : undefined;
  if (replaced !== undefined) {
    showIn(replaced, address);
    replaced.api.setActive();
    return replaced;
  }
  return api.addPanel({
    id: crypto.randomUUID(), // a Panel's View can change, so its ID does not name it
    component: PANEL,
    title,
    params: { kind, params, fragment, ...(opening.preview && { [PREVIEW]: true }) },
    position:
      group !== undefined
        ? { referenceGroup: group.id }
        : from && { referenceGroup: from.id, direction: "right" }, // beside, from a Group alone
  });
}

/** The Layout a new GUI starts with, and falls back to. */
export function defaultLayout(api: DockviewApi): void {
  api.clear();
  const repositories = openView(api, REPOSITORIES);
  openView(api, EVENTS, { beside: true }, repositories.group);
}
