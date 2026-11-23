import { describe, expect, it } from "vitest";
import { Backoff } from "./sockets";

describe("the waits before connecting again", () => {
  it("double from the first to the last, and start again once reset", () => {
    const backoff = new Backoff();
    const waits = Array.from({ length: 7 }, () => backoff.next());
    expect(waits).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000]);
    backoff.reset();
    expect(backoff.next()).toBe(1_000);
  });
});
