import { describe, expect, it } from "vitest";
import {
  atLeast,
  capitalised,
  counted,
  escaped,
  listText,
  nameOrId,
  numberText,
  plural,
  searchWords,
  shortId,
  sizeText,
  skippedOfText,
  skippedText,
} from "./text";

describe("text", () => {
  it("escapes names as the Core does, keeping all else", () => {
    expect(escaped("a\tb\nc\rd")).toBe("a\\tb\\nc\\rd");
    expect(escaped("bell\u0007 del\u007f")).toBe("bell\\x07 del\\x7f");
    expect(escaped("\udcff")).toBe("\\xff"); // a byte that is not UTF-8, as Python keeps it
    expect(escaped("\ud800")).toBe("\\xd800"); // another lone surrogate
    expect(escaped("a\u2028b\u2029")).toBe("a\\u2028b\\u2029");
    expect(escaped("ünï-😀 x")).toBe("ünï-😀 x");
  });

  it("says what a list left out, as its names are not UTF-8, of each kind it left out", () => {
    expect(skippedText(1, "file")).toBe("1 file not shown: its name is not UTF-8");
    expect(
      skippedOfText([
        [1, "branch", "branches"],
        [0, "tag"],
      ]),
    ).toBe("1 branch not shown: its name is not UTF-8");
    expect(
      skippedOfText([
        [2, "branch", "branches"],
        [1, "tag"],
      ]),
    ).toBe("2 branches and 1 tag not shown: their names are not UTF-8");
    expect(skippedOfText([[2, "checkout"]], ["path or branch", "paths or branches"])).toBe(
      "2 checkouts not shown: their paths or branches are not UTF-8",
    );
  });

  it("capitalises the first letter alone", () => {
    expect(capitalised("uncommitted changes")).toBe("Uncommitted changes");
    expect(capitalised("")).toBe("");
  });

  it("writes numbers with their thousands apart, and a + for more", () => {
    expect(numberText(1234567)).toBe("1,234,567");
    expect(atLeast(12, false)).toBe("12");
    expect(atLeast(1200, true)).toBe("1,200+");
  });

  it("counts things, singular for one alone", () => {
    expect(counted(1, "file")).toBe("1 file");
    expect(counted(0, "file")).toBe("0 files");
    expect(counted(1234, "new folder")).toBe("1,234 new folders");
    expect(counted(1, "file", true)).toBe("1+ files");
    expect(plural(1, "parent")).toBe("parent");
    expect(plural(2, "parent")).toBe("parents");
  });

  it("lists words as a sentence does", () => {
    expect(listText([])).toBe("");
    expect(listText(["row"])).toBe("row");
    expect(listText(["row", "view"])).toBe("row and view");
    expect(listText(["a", "b", "c"])).toBe("a, b and c");
  });

  it("shows an ID by its end, as the CLI does, where there is no name", () => {
    expect(shortId("0199e000-0000-7000-8000-0000deadbeef")).toBe("deadbeef");
    expect(nameOrId({ name: null, id: "0199e000-0000-7000-8000-0000deadbeef" })).toBe("deadbeef");
    expect(nameOrId({ name: "gaia", id: "0199e000-0000-7000-8000-0000deadbeef" })).toBe("gaia");
  });
});

describe("searchWords", () => {
  it("splits what is typed at any spaces, keeping no empty words", () => {
    expect(searchWords("row  view\tfold ")).toEqual(["row", "view", "fold"]);
    expect(searchWords("   ")).toEqual([]);
    expect(searchWords("")).toEqual([]);
    expect(searchWords(undefined)).toEqual([]);
  });
});

describe("sizeText", () => {
  it("gives sizes in bytes, kB, MB", () => {
    expect([512, 3400, 12_345, 1_200_000, 5e9].map(sizeText)).toEqual([
      "512 B",
      "3.4 kB",
      "12 kB",
      "1.2 MB",
      "5.0 GB",
    ]);
  });

  it("gives sizes in the unit they round to", () => {
    expect([999, 9_960, 999_499, 999_600, 9_960_000].map(sizeText)).toEqual([
      "999 B",
      "10 kB",
      "999 kB",
      "1.0 MB",
      "10 MB",
    ]);
  });
});
