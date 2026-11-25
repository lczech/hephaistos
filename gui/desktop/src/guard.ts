// What the window lets its page do: no Node, no permissions but those a feature needs; and, wired to its WebContents, where
// it may go, which keys it keeps, and loading again when a load of the Server fails.

import { join } from "node:path";
import type { Session, WebContents } from "electron";
import { allowed, destination, type KeyAction, keyAction } from "./rules.js";

const ABORTED = -3; // a load that a newer one replaced

/** The page gets no Node and runs in the sandbox of Chromium, the defaults of Electron, stated;
 * our preload script, beside this file once built (`preload.cts`), gives it what the Desktop adds. */
export const WEB_PREFERENCES = {
  sandbox: true,
  contextIsolation: true,
  nodeIntegration: false,
  preload: join(import.meta.dirname, "preload.cjs"), // Electron wants an absolute path
};

/** Every permission a page asks for is refused, e.g. the camera or notifications, except what a
 * feature of the page of the Server needs (`allowed`). */
export function limitPermissions(session: Session, server: () => string | null): void {
  session.setPermissionRequestHandler((_contents, name, answer, details) =>
    answer(allowed(name, details.requestingUrl, server())),
  );
  session.setPermissionCheckHandler((_contents, name, origin) => allowed(name, origin, server()));
}

/** What the guard acts through. */
export interface Guarding {
  server: () => string | null; // the origin of the Server whose GUI the window shows
  openExternal: (url: string) => void; // in the user's browser
  act: (action: KeyAction, contents: WebContents) => void;
  reconnect: (reason: string) => void; // after a load of the Server failed, for a reason
}

/** Keeps the page to the Server and our keys; other web pages open in the user's browser. */
export function guard(contents: WebContents, { server, openExternal, act, reconnect }: Guarding) {
  // The main frame goes to the Server only, whether the page navigates or a response redirects it,
  // so that our preload script never runs on a page elsewhere.
  const navigating = (event: { url: string; isMainFrame: boolean; preventDefault: () => void }) => {
    if (!event.isMainFrame) return;
    const where = destination(event.url, server());
    if (where === "window") return;
    event.preventDefault();
    if (where === "browser") openExternal(event.url);
  };
  contents.on("will-navigate", navigating);
  contents.on("will-redirect", navigating);
  contents.setWindowOpenHandler(({ url }) => {
    if (destination(url, server()) !== "none") openExternal(url);
    return { action: "deny" };
  });
  contents.on("will-attach-webview", (event) => event.preventDefault());
  contents.on("before-input-event", (event, input) => {
    const action = keyAction(input);
    if (action === null) return;
    event.preventDefault();
    act(action, contents);
  });
  // E.g. reloading while the Daemon is stopped: start it.
  contents.on("did-fail-load", (_event, code, description, url, isMainFrame) => {
    const at = server();
    if (isMainFrame && code !== ABORTED && at !== null && url.startsWith(at)) {
      reconnect(`the GUI did not load from the server (${description})`);
    }
  });
}
