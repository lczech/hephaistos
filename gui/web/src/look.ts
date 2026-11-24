// The settings [gui.text] and [gui.code] as the custom properties of `theme.css`, which hold
// their defaults until the settings are known; and the look the App applied, for its Views, with
// the settings [gui.terminal].

import { createContext, useContext, useLayoutEffect } from "react";
import type { Schemas } from "./api/client";
import { useConfig } from "./api/queries";
import { type ColorScheme, systemScheme, useTheme } from "./theme";

const pixels = (value: unknown) => (typeof value === "number" ? `${value}px` : undefined);
const text = (value: unknown) => (typeof value === "string" ? value : undefined);

const PROPERTIES: [key: string, property: string, as: (value: unknown) => string | undefined][] = [
  ["gui.text.size", "--text-size", pixels],
  ["gui.text.font", "--font", text],
  ["gui.code.size", "--code-size", pixels],
  ["gui.code.font", "--font-mono", text],
];

/** The look the App applied to the page: light or dark, and the font and size of code, unless
 * `theme.css` holds them still, as the settings are not known; and the settings [gui.terminal],
 * by their names in it (`cursor`), which the Terminal View applies, none until known. */
export interface Look {
  scheme: ColorScheme;
  codeFont?: string;
  codeSize?: string;
  terminal: Readonly<Record<string, unknown>>;
}

const TERMINAL = "gui.terminal.";

/** Given by the App as it applies it; outside it, e.g. in tests, that of the system. */
export const LookContext = createContext<Look>({ scheme: systemScheme(), terminal: {} });

/**
 * The look the App applied to the page, for a View that reads it from the page, e.g. its colours
 * from `getComputedStyle`: it changes in the commit in which the App applies it, in layout
 * effects, so that the passive effects of the View that depend on it read the page as applied.
 * A View that asked for the settings itself could get them a commit before the App, as TanStack
 * Query tells each of its observers in turn.
 */
export function useAppliedLook(): Look {
  return useContext(LookContext);
}

/**
 * Applies the fonts and sizes the settings name, and light or dark, to the whole page: the look
 * the App gives its Views (`LookContext`). In layout effects, which run before any passive
 * effect of the same commit: those of Views, which are children of the App, run before its own.
 */
export function usePageLook(): Look {
  const settings = useConfig().data?.settings;
  useLayoutEffect(() => {
    const style = document.documentElement.style;
    for (const [key, property, as] of PROPERTIES) {
      const value = as(settings?.find((setting) => setting.key === key)?.applied);
      if (value !== undefined) style.setProperty(property, value);
    }
    return () => {
      for (const [, property] of PROPERTIES) style.removeProperty(property);
    };
  }, [settings]);
  const scheme = useTheme();
  const applied = (key: string) => settings?.find((setting) => setting.key === key)?.applied;
  const codeFont = text(applied("gui.code.font"));
  const codeSize = pixels(applied("gui.code.size"));
  // The same object while [gui.terminal] stays the same, and so the same look, which React's
  // compiler keeps while what it holds does: not a new one as any setting changes, e.g.
  // `gui.diff.context`, for each of which a Terminal View would restyle.
  const terminal = useConfig(terminalOf).data ?? NONE;
  return { scheme, codeFont, codeSize, terminal };
}

const NONE: Look["terminal"] = {};

/** The settings [gui.terminal], by their names in it. */
function terminalOf(config: Schemas["ConfigJson"]): Look["terminal"] {
  return Object.fromEntries(
    config.settings
      .filter((setting) => setting.key.startsWith(TERMINAL))
      .map((setting) => [setting.key.slice(TERMINAL.length), setting.applied]),
  );
}
