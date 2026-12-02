import { EventEmitter } from "node:events";
import { mkdtempSync, rmSync, watch, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { followToken } from "./tokenFile.js";

const FILE = "/data/token";

const made: string[] = [];
afterEach(() => {
  for (const directory of made.splice(0)) rmSync(directory, { recursive: true });
});

/** A directory of the test, removed after it. */
function temporary(): string {
  const directory = mkdtempSync(join(tmpdir(), "token-"));
  made.push(directory);
  return directory;
}

/** The token file, changed by hand, and what following it told. */
function followed() {
  const file = { text: "a" as string | null };
  let listener: ((event: string, name: string | null) => void) | undefined;
  const changed = vi.fn();
  followToken(FILE, changed, {
    watch: (directory, listening) => {
      expect(directory).toBe("/data");
      listener = listening;
      return new EventEmitter();
    },
    read: () => file.text,
    stopped: vi.fn(),
  });
  const write = (text: string | null) => {
    file.text = text;
    listener?.("change", "token");
  };
  const other = (text: string) => {
    file.text = text; // as if read now: only another file changed
    listener?.("change", "token.tmp");
  };
  const unnamed = (text: string) => {
    file.text = text;
    listener?.("rename", null); // Node may give no name
  };
  return { write, other, unnamed, changed };
}

describe("following the token file", () => {
  it("tells each time its text changed", () => {
    const { write, changed } = followed();
    write("b");
    expect(changed).toHaveBeenCalledTimes(1);
    write("c");
    expect(changed).toHaveBeenCalledTimes(2);
  });

  it("tells nothing for the same text, or for another file", () => {
    const { write, other, changed } = followed();
    write("a"); // touched
    other("b");
    expect(changed).not.toHaveBeenCalled();
  });

  it("reads it again for a change of no name given", () => {
    const { unnamed, changed } = followed();
    unnamed("b");
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("follows nothing, and says nothing, where its directory is not yet", () => {
    const stopped = vi.fn();
    const file = join(temporary(), "missing", "token");
    expect(() => followToken(file, vi.fn(), { watch, read: () => null, stopped })).not.toThrow();
    expect(stopped).not.toHaveBeenCalled();
  });

  it("says that it stopped following where the watch cannot start", () => {
    const stopped = vi.fn();
    const plain = join(temporary(), "plain");
    writeFileSync(plain, "");
    const file = join(plain, "data", "token"); // below a file
    followToken(file, vi.fn(), { watch, read: () => null, stopped });
    expect(stopped).toHaveBeenCalledWith(expect.objectContaining({ code: "ENOTDIR" }));
  });

  it("says that it stopped following on an error of the watcher", () => {
    const watcher = new EventEmitter();
    const stopped = vi.fn();
    followToken(FILE, vi.fn(), { watch: () => watcher, read: () => null, stopped });
    const error = new Error("EMFILE");
    expect(() => watcher.emit("error", error)).not.toThrow(); // as Node, which then closed it
    expect(stopped).toHaveBeenCalledWith(error);
  });
});
