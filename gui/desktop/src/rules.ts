// What the Desktop lets its page do: where it may go, and which keys the window keeps.

import { letterOf } from "./letters.js";

/** Where a link or navigation from the page goes: on in the window, to the browser, or nowhere. */
export function destination(url: string, server: string | null): "window" | "browser" | "none" {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return "none";
  }
  if (server !== null && parsed.origin === server) return "window";
  // Web pages only: never files, or links that start other programs.
  return parsed.protocol === "https:" || parsed.protocol === "http:" ? "browser" : "none";
}

/**
 * A link as it may be shown or logged: the value of a `token` in its query or fragment as `…`,
 * as the Server logs a query; e.g. a link that opens a GUI, `http://127.0.0.1:8264/#token=…`.
 */
export function shownLink(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return url;
  }
  const hidden = (pairs: string) =>
    pairs
      .split("&")
      .map((pair) => {
        const [name = ""] = pair.split("=", 1);
        let decoded = name;
        try {
          decoded = decodeURIComponent(name.replaceAll("+", " "));
        } catch {} // malformed: as it is
        return decoded.trim().toLowerCase() === "token" ? `${name}=…` : pair;
      })
      .join("&");
  const { href, search, hash } = parsed;
  const base = href.slice(0, href.length - search.length - hash.length);
  return `${base}${search && `?${hidden(search.slice(1))}`}${hash && `#${hidden(hash.slice(1))}`}`;
}

// What the page may ask for, each for a feature that needs it: copying, e.g. About in the Status
// View; reading the clipboard, for Paste in the right-click menu of the Terminal View.
const ALLOWED = new Set(["clipboard-sanitized-write", "clipboard-read"]);

/** Whether the page from `origin` gets a permission; only ours, and only what a feature needs. */
export function allowed(permission: string, origin: string, server: string | null): boolean {
  let parsed: URL;
  try {
    parsed = new URL(origin);
  } catch {
    return false;
  }
  return server !== null && parsed.origin === server && ALLOWED.has(permission);
}

export type KeyAction =
  | "reload"
  | "zoomIn"
  | "zoomOut"
  | "zoomReset"
  | "fullScreen"
  | "devTools"
  | "quit";

/** A key as Electron reports it before the page sees it. */
export interface Key {
  type: string;
  key: string;
  code: string; // the place of the key, as on a US keyboard: `KeyR`
  control: boolean;
  shift: boolean;
  alt: boolean;
  meta: boolean;
}

// One key for each command, in every View; Ctrl+R, F5 and Ctrl+Q go to the page, e.g. to the
// reverse search of bash in a Terminal View.
const PLAIN: Record<string, KeyAction> = { F11: "fullScreen" };
const WITH_CONTROL: Record<string, KeyAction> = {
  "=": "zoomIn",
  "+": "zoomIn", // where + needs no Shift, e.g. on a German keyboard or the number pad
  "-": "zoomOut",
  "0": "zoomReset",
};
// Where the layout types another character in the place of 0 on the top row, e.g. à on AZERTY and
// é on a Czech layout, Ctrl+0 is taken by that place; =, + and - have keys there that type them.
const ZOOM_RESET_PLACE = "Digit0";
const WITH_CONTROL_SHIFT: Record<string, KeyAction> = {
  R: "reload",
  Q: "quit",
  I: "devTools",
  "+": "zoomIn", // where + takes Shift, e.g. on a US keyboard
};

/** What the window does for a key; all others go to the page, e.g. Ctrl+W to close a Panel. */
export function keyAction(key: Key): KeyAction | null {
  if (key.type !== "keyDown" || key.alt || key.meta) return null;
  if (!key.control) return key.shift ? null : (PLAIN[key.key] ?? null);
  // A letter in the case Shift gives it, whatever Caps Lock makes of it; any other key as it is.
  const letter = letterOf(key);
  if (key.shift) return WITH_CONTROL_SHIFT[letter?.toUpperCase() ?? key.key] ?? null;
  return WITH_CONTROL[letter ?? key.key] ?? (key.code === ZOOM_RESET_PLACE ? "zoomReset" : null);
}
