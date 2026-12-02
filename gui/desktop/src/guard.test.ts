import { EventEmitter } from "node:events";
import { join } from "node:path";
import type { Session, WebContents } from "electron";
import { describe, expect, it, vi } from "vitest";
import { guard, limitPermissions, WEB_PREFERENCES } from "./guard.js";

const SERVER = "http://127.0.0.1:8264";

/** WebContents as far as the guard uses them, with what it was told. */
function guarded() {
  const contents = new EventEmitter() as EventEmitter & {
    opening?: (details: { url: string }) => { action: string };
  };
  Object.assign(contents, {
    setWindowOpenHandler: (handler: typeof contents.opening) => {
      contents.opening = handler;
    },
  });
  const deps = {
    server: () => SERVER,
    openExternal: vi.fn((_url: string) => Promise.resolve()),
    act: vi.fn(),
    reconnect: vi.fn(),
    tell: vi.fn(),
  };
  guard(contents as unknown as WebContents, deps);
  const event = (fields: object = {}) => ({ preventDefault: vi.fn(), ...fields });
  return { contents, deps, event };
}

describe("the guard of the window", () => {
  it("keeps the page to its Server, web pages to the browser, and the rest nowhere", () => {
    const { contents, deps, event } = guarded();
    for (const [url, prevented, external] of [
      [`${SERVER}/#token=x`, false, false],
      ["https://example.org/", true, true],
      ["file:///etc/passwd", true, false],
      ["vscode://file/x", true, false],
    ] as const) {
      deps.openExternal.mockClear();
      const navigating = event({ url, isMainFrame: true });
      contents.emit("will-navigate", navigating);
      expect(navigating.preventDefault).toHaveBeenCalledTimes(prevented ? 1 : 0);
      expect(deps.openExternal.mock.calls).toEqual(external ? [[url]] : []);
    }
  });

  it("keeps the page to its Server when a response redirects it, as when it navigates", () => {
    const { contents, deps, event } = guarded();
    for (const [url, prevented, external] of [
      [`${SERVER}/elsewhere`, false, false],
      ["https://example.org/", true, true],
      ["file:///etc/passwd", true, false],
    ] as const) {
      deps.openExternal.mockClear();
      const redirecting = event({ url, isMainFrame: true });
      contents.emit("will-redirect", redirecting);
      expect(redirecting.preventDefault).toHaveBeenCalledTimes(prevented ? 1 : 0);
      expect(deps.openExternal.mock.calls).toEqual(external ? [[url]] : []);
    }
  });

  it("leaves the redirects of a frame within the page to its own rules", () => {
    const { contents, deps, event } = guarded();
    const redirecting = event({ url: "https://example.org/", isMainFrame: false });
    contents.emit("will-redirect", redirecting);
    expect(redirecting.preventDefault).not.toHaveBeenCalled();
    expect(deps.openExternal).not.toHaveBeenCalled();
  });

  it("opens no window: web pages, its Server too, go to the browser", () => {
    const { contents, deps } = guarded();
    for (const url of [`${SERVER}/`, "https://example.org/", "file:///etc/passwd"]) {
      expect(contents.opening?.({ url })).toEqual({ action: "deny" });
    }
    expect(deps.openExternal.mock.calls).toEqual([[`${SERVER}/`], ["https://example.org/"]]);
  });

  it("tells the user of a link that the system could not open, and logs it", async () => {
    const { contents, deps } = guarded();
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    deps.openExternal.mockRejectedValueOnce(new Error("Failed to open"));
    contents.opening?.({ url: "https://example.org/" });
    await vi.waitFor(() => expect(deps.tell).toHaveBeenCalledOnce());
    expect(deps.tell).toHaveBeenCalledWith(
      contents,
      "Cannot open https://example.org/ in the browser",
      "Failed to open",
    );
    expect(logged.mock.calls).toEqual([
      ["error: cannot open https://example.org/ in the browser: Failed to open"],
    ]);
    logged.mockRestore();
  });

  it("shows and logs no token of a link it could not open", async () => {
    const { contents, deps } = guarded();
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const link = "http://127.0.0.1:9000/?Token=secret1&x=1#token=secret2";
    deps.openExternal.mockRejectedValueOnce(new Error(`Failed to open ${link}`));
    contents.opening?.({ url: link });
    await vi.waitFor(() => expect(deps.tell).toHaveBeenCalledOnce());
    const shown = "http://127.0.0.1:9000/?Token=…&x=1#token=…";
    expect(deps.tell).toHaveBeenCalledWith(
      contents,
      `Cannot open ${shown} in the browser`,
      `Failed to open ${shown}`,
    );
    expect(logged.mock.calls).toEqual([
      [`error: cannot open ${shown} in the browser: Failed to open ${shown}`],
    ]);
    logged.mockRestore();
  });

  it("attaches no webview", () => {
    const { contents, event } = guarded();
    const attaching = event();
    contents.emit("will-attach-webview", attaching);
    expect(attaching.preventDefault).toHaveBeenCalled();
  });

  it("keeps its own keys from the page, and passes on the others", () => {
    const { contents, deps, event } = guarded();
    const input = { type: "keyDown", control: true, shift: false, alt: false, meta: false };
    const reload = event();
    contents.emit("before-input-event", reload, { ...input, shift: true, key: "R", code: "KeyR" });
    expect(reload.preventDefault).toHaveBeenCalled();
    expect(deps.act).toHaveBeenCalledWith("reload", contents);
    const close = event();
    contents.emit("before-input-event", close, { ...input, key: "w", code: "KeyW" });
    expect(close.preventDefault).not.toHaveBeenCalled();
    expect(deps.act).toHaveBeenCalledTimes(1);
  });

  it("connects again when a load of its Server fails, not one replaced or elsewhere", () => {
    const { contents, deps } = guarded();
    const fail = (code: number, url: string, isMainFrame = true) =>
      contents.emit("did-fail-load", {}, code, "", url, isMainFrame);
    fail(-3, `${SERVER}/`); // replaced by a newer load
    fail(-102, "https://example.org/");
    fail(-102, `${SERVER}/frame`, false);
    expect(deps.reconnect).not.toHaveBeenCalled();
    fail(-102, `${SERVER}/`); // refused: the Daemon stopped
    expect(deps.reconnect).toHaveBeenCalledTimes(1);
  });
});

describe("the page of the window", () => {
  it("gets no Node, runs sandboxed, and loads our one preload script", () => {
    expect(WEB_PREFERENCES).toEqual({
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      preload: join(import.meta.dirname, "preload.cjs"), // built from preload.cts beside it
    });
  });

  it("is refused every permission it asks for, or checks, but what a feature needs", () => {
    type Request = (
      contents: object,
      name: string,
      answer: (granted: boolean) => void,
      details: { requestingUrl: string },
    ) => void;
    type Check = (contents: object, name: string, origin: string) => boolean;
    const handlers: { request?: Request; check?: Check } = {};
    const session = {
      setPermissionRequestHandler: (handler: Request) => {
        handlers.request = handler;
      },
      setPermissionCheckHandler: (handler: Check) => {
        handlers.check = handler;
      },
    };
    const server = "http://127.0.0.1:8264";
    limitPermissions(session as unknown as Session, () => server);
    const granted = (name: string, origin: string) => {
      const answer = vi.fn();
      handlers.request?.({}, name, answer, { requestingUrl: `${origin}/` });
      const given = answer.mock.calls[0]?.[0];
      expect(handlers.check?.({}, name, origin)).toBe(given);
      return given;
    };
    for (const name of ["media", "notifications", "geolocation"]) {
      expect(granted(name, server)).toBe(false);
    }
    expect(granted("clipboard-sanitized-write", server)).toBe(true);
    expect(granted("clipboard-sanitized-write", "https://example.com")).toBe(false);
  });
});
