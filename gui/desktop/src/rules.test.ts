import { describe, expect, it } from "vitest";
import { allowed, destination, type Key, keyAction, shownLink } from "./rules.js";

const SERVER = "http://127.0.0.1:8264";

describe("where the page may go", () => {
  it("stays on its Server, sends web pages to the browser, and nothing else anywhere", () => {
    expect(destination(`${SERVER}/#token=abc`, SERVER)).toBe("window");
    expect(destination("http://127.0.0.1:8299/", SERVER)).toBe("browser");
    expect(destination("https://github.com/x/y", SERVER)).toBe("browser");
    expect(destination("https://github.com/x/y", null)).toBe("browser");
    expect(destination("file:///etc/passwd", SERVER)).toBe("none");
    expect(destination("vscode://file/x", SERVER)).toBe("none");
    expect(destination("not a url", SERVER)).toBe("none");
  });
});

describe("a link as shown", () => {
  it("hides the value of a token in its query or fragment, however spelt, and nothing else", () => {
    for (const [link, shown] of [
      ["http://127.0.0.1:8264/#token=abc", "http://127.0.0.1:8264/#token=…"],
      ["http://h/p?a=1&%74oken=abc&b#x", "http://h/p?a=1&%74oken=…&b#x"],
      ["http://h/?TOKEN%20=abc", "http://h/?TOKEN%20=…"],
      ["https://example.org/a?tokens=1#top", "https://example.org/a?tokens=1#top"],
      ["not a link", "not a link"],
    ]) {
      expect(shownLink(link as string)).toBe(shown);
    }
  });
});

describe("what the page may ask for", () => {
  it("is copying and reading the clipboard, for its own page only", () => {
    expect(allowed("clipboard-sanitized-write", `${SERVER}/#token=abc`, SERVER)).toBe(true);
    expect(allowed("clipboard-sanitized-write", SERVER, SERVER)).toBe(true); // checks give origins
    expect(allowed("clipboard-sanitized-write", "http://127.0.0.1:8299/", SERVER)).toBe(false);
    expect(allowed("clipboard-sanitized-write", SERVER, null)).toBe(false);
    expect(allowed("clipboard-read", SERVER, SERVER)).toBe(true); // Paste in a Terminal View
    expect(allowed("clipboard-read", "http://127.0.0.1:8299/", SERVER)).toBe(false);
    expect(allowed("media", SERVER, SERVER)).toBe(false);
    expect(allowed("clipboard-sanitized-write", "not a url", SERVER)).toBe(false);
  });
});

describe("the window's keys", () => {
  const key = (name: string, held: Partial<Key> = {}): Key => ({
    type: "keyDown",
    key: name,
    code: name.length === 1 ? `Key${name.toUpperCase()}` : name,
    control: false,
    shift: false,
    alt: false,
    meta: false,
    ...held,
  });
  const control = { control: true };
  const controlShift = { control: true, shift: true };

  it("are reload, quit, developer tools, full screen and zoom, one key each", () => {
    expect(keyAction(key("R", controlShift))).toBe("reload");
    expect(keyAction(key("Q", controlShift))).toBe("quit");
    expect(keyAction(key("I", controlShift))).toBe("devTools");
    expect(keyAction(key("F11"))).toBe("fullScreen");
    expect(keyAction(key("=", control))).toBe("zoomIn");
    expect(keyAction(key("+", control))).toBe("zoomIn"); // e.g. German, or the number pad
    expect(keyAction(key("+", controlShift))).toBe("zoomIn"); // US
    expect(keyAction(key("-", control))).toBe("zoomOut");
    expect(keyAction(key("0", control))).toBe("zoomReset");
  });

  it("zoom on layouts that type other characters in the places of 0, = and -", () => {
    const placed = (name: string, code: string, held = control) => ({ ...key(name, held), code });
    // AZERTY: à in the place of 0, - in that of 6, = and + (with Shift) in that of =.
    expect(keyAction(placed("à", "Digit0"))).toBe("zoomReset");
    expect(keyAction(placed("=", "Equal"))).toBe("zoomIn");
    expect(keyAction(placed("+", "Equal", controlShift))).toBe("zoomIn");
    expect(keyAction(placed("-", "Digit6"))).toBe("zoomOut");
    expect(keyAction(placed(")", "Minus"))).toBeNull(); // in the place of -: to the page
    // Czech: é in the place of 0, + in that of 1, = in that of -, and - in that of /.
    expect(keyAction(placed("é", "Digit0"))).toBe("zoomReset");
    expect(keyAction(placed("+", "Digit1"))).toBe("zoomIn");
    expect(keyAction(placed("=", "Minus"))).toBe("zoomIn");
    expect(keyAction(placed("-", "Slash"))).toBe("zoomOut");
    // US: as typed.
    expect(keyAction(placed("0", "Digit0"))).toBe("zoomReset");
    expect(keyAction(placed("0", "Numpad0"))).toBe("zoomReset");
  });

  it("are the same with Caps Lock on, which turns the case of letters", () => {
    expect(keyAction(key("r", controlShift))).toBe("reload");
    expect(keyAction(key("q", controlShift))).toBe("quit");
    expect(keyAction(key("i", controlShift))).toBe("devTools");
  });

  it("take the letter typed, or the place of the key where that letter is not Latin", () => {
    // Cyrillic: the keys in the places of R, Q and I type к, й and ш.
    expect(keyAction({ ...key("К", controlShift), code: "KeyR" })).toBe("reload");
    expect(keyAction({ ...key("Й", controlShift), code: "KeyQ" })).toBe("quit");
    expect(keyAction({ ...key("Ш", controlShift), code: "KeyI" })).toBe("devTools");
    expect(keyAction({ ...key("к", controlShift), code: "KeyR" })).toBe("reload"); // Caps Lock
    // AZERTY: the key in the place of Q types a, and that in the place of A types q.
    expect(keyAction({ ...key("A", controlShift), code: "KeyQ" })).toBeNull();
    expect(keyAction({ ...key("Q", controlShift), code: "KeyA" })).toBe("quit");
  });

  it("leave Ctrl+R, F5 and Ctrl+Q to the page, e.g. to the reverse search of bash", () => {
    expect(keyAction(key("r", control))).toBeNull();
    expect(keyAction(key("R", control))).toBeNull(); // Caps Lock
    expect(keyAction({ ...key("к", control), code: "KeyR" })).toBeNull(); // Cyrillic
    expect(keyAction(key("F5"))).toBeNull();
    expect(keyAction(key("q", control))).toBeNull();
    expect(keyAction(key("Q", control))).toBeNull(); // Caps Lock
    expect(keyAction({ ...key("q", control), code: "KeyA" })).toBeNull(); // AZERTY
  });

  it("leave all others to the page", () => {
    expect(keyAction(key("w", control))).toBeNull();
    expect(keyAction(key("W", controlShift))).toBeNull();
    expect(keyAction(key("t", control))).toBeNull();
    expect(keyAction(key("r"))).toBeNull();
    expect(keyAction(key("F11", { shift: true }))).toBeNull();
    expect(keyAction(key("i", control))).toBeNull();
    expect(keyAction(key("R", { control: true, shift: true, alt: true }))).toBeNull();
    expect(keyAction({ ...key("R", controlShift), type: "keyUp" })).toBeNull();
  });
});
