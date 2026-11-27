import { describe, expect, it } from "vitest";
import { type Found, find } from "./matcher";
import { findPattern, type Pattern } from "./pattern";

/** What finding the pattern found, once done, stopped after `timeout` ms if given. */
function found(lines: string[], pattern: Pattern, timeout?: number): Promise<Found> {
  return new Promise((done) => find(lines, pattern, done, "match", timeout));
}

function pattern(text: string, regex = false): Pattern {
  const made = findPattern({ text, matchCase: false, wholeWord: false, regex });
  if ("error" in made) throw new Error(made.error);
  return made;
}

// Where there are workers: not WebKit's tests (`test/browser.ts`).
describe.skipIf(typeof Worker === "undefined")("finding in a worker", () => {
  it("finds the pattern's matches", async () => {
    expect(await found(["a b a", "b"], pattern("a"))).toEqual({
      matches: [
        { line: 0, start: 0, end: 1 },
        { line: 0, start: 4, end: 5 },
      ],
      more: false,
    });
  });

  it("stops a regular expression taking too long, then finds again", async () => {
    // Each of the a's in one group or another: twice as many ways for each more, before the b.
    const runaway = pattern("^(a+)+$", true);
    const started = performance.now();
    // Stopped at the limit, or by the engine first: Firefox's gives up on its own under load.
    expect(await found([`${"a".repeat(40)}b`], runaway, 200)).toEqual({
      error: expect.stringMatching(
        /^(Timed out after 0.2 s: the expression takes too long|Could not search: too much recursion)$/,
      ),
    });
    expect(performance.now() - started).toBeLessThan(3_000); // its worker loaded, under load too
    expect(await found(["a"], pattern("a"))).toEqual({
      matches: [{ line: 0, start: 0, end: 1 }],
      more: false,
    });
  });

  it("stops one search for another", async () => {
    const results: Found[] = [];
    const stop = find([`${"a".repeat(40)}b`], pattern("^(a+)+$", true), (found) =>
      results.push(found),
    );
    stop();
    expect(await found(["aa"], pattern("a"))).toMatchObject({ matches: [{}, {}] });
    expect(results).toEqual([]);
  });
});
