import { describe, expect, it, vi } from "vitest";
import { followToken } from "./tokenFile.js";

const FILE = "/data/token";

/** The token file, changed by hand, and what following it told. */
function followed() {
  const file = { text: "a" as string | null };
  let listener: ((event: string, name: string | null) => void) | undefined;
  const changed = vi.fn();
  followToken(FILE, changed, {
    watch: (directory, listening) => {
      expect(directory).toBe("/data");
      listener = listening;
    },
    read: () => file.text,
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

  it("follows nothing where its directory is not yet", () => {
    const changed = vi.fn();
    const watch = () => {
      throw new Error("ENOENT");
    };
    expect(() => followToken(FILE, changed, { watch, read: () => null })).not.toThrow();
  });
});
