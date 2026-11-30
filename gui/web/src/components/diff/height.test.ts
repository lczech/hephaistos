import { describe, expect, it } from "vitest";
import { diffRows, guessedRows, lineCount } from "./height";

// Two hunks of a 20-line file: one changing line 3 (a line removed, two added), one removing line
// 10, each with a line around it.
const PATCH = `diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -2,3 +2,4 @@
 2
-3
+three
+3½
 4
@@ -9,3 +10,2 @@
 9
-10
 11
\\ No newline at end of file
`;

const look = { split: false, wrap: false, whole: false };

describe("a diff's height", () => {
  it("counts the patch's rows, inline or side by side", () => {
    expect(diffRows(PATCH, look).rows).toBe(8);
    expect(diffRows(PATCH, { ...look, split: true }).rows).toBe(7);
  });

  it("has separators before, between and after its hunks, where the file goes on", () => {
    expect(diffRows(PATCH, look)).toEqual({ rows: 8, separators: 2, ends: 1 }); // after: unknown
    // Known: line 1, alone before the first hunk, a row rather than a separator; so a line alone
    // after the last.
    expect(diffRows(PATCH, look, 20)).toEqual({ rows: 9, separators: 2, ends: 1 });
    expect(diffRows(PATCH, look, 11)).toEqual({ rows: 9, separators: 1, ends: 2 }); // ends with it
    expect(diffRows(PATCH, look, 12)).toEqual({ rows: 10, separators: 1, ends: 2 });
  });

  it("is the whole file, and the lines removed, once the file is shown whole", () => {
    expect(diffRows(PATCH, { ...look, whole: true }, 20)).toEqual({
      rows: 22,
      separators: 0,
      ends: 2,
    });
    expect(diffRows(PATCH, { ...look, split: true, whole: true }, 20)).toEqual({
      rows: 21,
      separators: 0,
      ends: 2,
    });
  });

  it("counts a text's lines, with or without a newline at its end", () => {
    expect([lineCount(""), lineCount("a\n"), lineCount("a\nb")]).toEqual([0, 1, 2]);
  });
});

describe("a diff's height, guessed before its patch comes", () => {
  // Ten lines, each with this sign.
  const lines = (sign: string) =>
    Array.from({ length: 10 }, (_, at) => `${sign}line ${at}`).join("\n");
  const added = `diff --git a/n.txt b/n.txt
new file mode 100644
--- /dev/null
+++ b/n.txt
@@ -0,0 +1,10 @@
${lines("+")}
`;
  const deleted = `diff --git a/d.txt b/d.txt
deleted file mode 100644
--- a/d.txt
+++ /dev/null
@@ -1,10 +0,0 @@
${lines("-")}
`;

  it("is exact for a file added, untracked or deleted, all patch", () => {
    for (const split of [false, true]) {
      const at = { ...look, split };
      for (const status of ["A", "?"]) {
        expect(guessedRows({ status, added: 10, deleted: 0 }, at)).toEqual(diffRows(added, at));
      }
      expect(guessedRows({ status: "D", added: 0, deleted: 10 }, at)).toEqual(
        diffRows(deleted, at),
      );
    }
  });

  it("leaves room around the changes of a file changed, for lines and separators", () => {
    expect(guessedRows({ status: "M", added: 2, deleted: 1 }, look)).toEqual({
      rows: 9,
      separators: 2,
      ends: 0,
    });
  });
});
