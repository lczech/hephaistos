import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { redactedUrl } from "./redaction.js";

// Links as shown without their credentials, shared with the tests of `without_credentials` in
// src/hephaistos/core/utils/git.py.
const { cases } = JSON.parse(readFileSync(new URL("redaction.json", import.meta.url), "utf8")) as {
  cases: [string, string][];
};

describe("redactedUrl", () => {
  it.each(cases)("shows %j as %j, as the Core does", (url, shown) => {
    expect(redactedUrl(url)).toBe(shown);
  });

  it.each([
    ["http://127.0.0.1:8264/#token=abc", "http://127.0.0.1:8264/#token=…"],
    ["https://h/p?a=1&%74oken=abc&TOKEN%20=d#x", "https://h/p?a=1&token=…&TOKEN =…#x"],
    ["https://h/a?tokens=1&access_token=2#top", "https://h/a?tokens=1&access_token=2#top"],
    // Only its own parameters: a link held in the value of one is text, which is not scanned.
    ["https://h/?next=https://o/?token=s", "https://h/?next=https://o/?token=s"],
    ["mailto:someone@example.org", "mailto:someone@example.org"],
  ])("hides each token of its own in %j: %j", (url, shown) => {
    expect(redactedUrl(url)).toBe(shown);
  });

  it("shows nothing of what it cannot read as a link", () => {
    expect(redactedUrl("https://token@[broken/a")).toBeUndefined();
    expect(redactedUrl("not a link")).toBeUndefined();
  });
});
