// Whether the GUI is light or dark, decided in one place: the setting `gui.theme`, `system`
// following the scheme of the system as it changes. The page says it as `data-theme` on its
// root, which the colours of theme.css and the controls of the browser follow; diffs ask
// `useColorScheme`.

import { useLayoutEffect, useSyncExternalStore } from "react";
import { useSetting } from "./api/queries";

export type ColorScheme = "light" | "dark";

const DARK = "(prefers-color-scheme: dark)";

/** The scheme of the system now: light where it cannot say, e.g. in tests. */
export function systemScheme(): ColorScheme {
  return globalThis.matchMedia?.(DARK).matches ? "dark" : "light";
}

function onSystemChange(changed: () => void): () => void {
  const query = globalThis.matchMedia?.(DARK);
  query?.addEventListener("change", changed);
  return () => query?.removeEventListener("change", changed);
}

/** The scheme a `gui.theme` value chooses: its own, else that of the system (`system`, unknown). */
export function schemeOf(chosen: unknown, system: ColorScheme): ColorScheme {
  return chosen === "light" || chosen === "dark" ? chosen : system;
}

/** The scheme in effect, as the setting chooses it, that of the system followed as it changes. */
export function useColorScheme(): ColorScheme {
  const system = useSyncExternalStore(onSystemChange, systemScheme);
  return schemeOf(useSetting("gui.theme"), system);
}

/**
 * Says a scheme on the root of the page, for theme.css; that of the system before the first
 * render.
 */
export function showScheme(scheme: ColorScheme = systemScheme()): void {
  document.documentElement.dataset.theme = scheme;
  showThemeColour();
}

/** Says the colour of the title bar as the theme colour of the page: the Desktop colours its
 * window buttons with it, and browsers their own bars. */
function showThemeColour(): void {
  const colour = getComputedStyle(document.documentElement).getPropertyValue("--bar").trim();
  let meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta === null) {
    meta = document.createElement("meta");
    meta.name = "theme-color";
    document.head.append(meta);
  }
  meta.content = colour;
}

/** Keeps the scheme of the page as `useColorScheme` has it; the scheme shown. In a layout
 * effect, as the rest of the look (`usePageLook`). */
export function useTheme(): ColorScheme {
  const scheme = useColorScheme();
  useLayoutEffect(() => showScheme(scheme), [scheme]);
  return scheme;
}
