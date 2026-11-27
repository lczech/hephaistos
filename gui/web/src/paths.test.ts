import { describe, expect, it } from "vitest";
import { basename, pathParts, shortPath, within } from "./paths";

describe("shortPath", () => {
  it("shows the home directory as ~", () => {
    expect(shortPath("/home/me", "/home/me")).toBe("~");
    expect(shortPath("/home/me/Repos/x", "/home/me")).toBe("~/Repos/x");
  });

  it("leaves other paths, and look-alikes, as they are", () => {
    expect(shortPath("/home/meadow/x", "/home/me")).toBe("/home/meadow/x");
    expect(shortPath("/srv/x", "/home/me")).toBe("/srv/x");
    expect(shortPath("/home/me/x", undefined)).toBe("/home/me/x");
  });
});

describe("within", () => {
  it("is true of a directory and what lies below it, not of look-alikes", () => {
    expect(within("/home/me", "/home/me")).toBe(true);
    expect(within("/home/me/x", "/home/me")).toBe(true);
    expect(within("/home/meadow", "/home/me")).toBe(false);
    expect(within("/srv", "/")).toBe(true);
  });
});

describe("basename", () => {
  it("is the last part of a path, as basename gives it", () => {
    expect(basename("/home/me/rows.ts")).toBe("rows.ts");
    expect(basename("README.md")).toBe("README.md");
    expect(basename("src/new/")).toBe("new");
    expect(basename("/")).toBe("/");
    expect(basename("")).toBe("");
  });
});

describe("pathParts", () => {
  it("parts a path into its directory and name; a directory's name ends in /", () => {
    expect(pathParts("src/views/rows.ts")).toEqual(["src/views/", "rows.ts"]);
    expect(pathParts("README.md")).toEqual(["", "README.md"]);
    expect(pathParts("new/")).toEqual(["", "new/"]);
    expect(pathParts("src/new/")).toEqual(["src/", "new/"]);
  });
});
