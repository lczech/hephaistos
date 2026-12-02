import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONNECT, Retry, SILENCE, Silence } from "./sockets";

const LONG = 60_000; // longer than any wait

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("connecting again", () => {
  it("waits double from the first to the last, and from the first again once connected", () => {
    const retry = new Retry(() => undefined);
    const waits = Array.from({ length: 7 }, () => retry.later());
    expect(waits).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000]);
    expect(retry.later(true)).toBe(1_000); // soon, which keeps the next wait
    expect(retry.later()).toBe(30_000);
    retry.connected();
    expect(retry.later()).toBe(1_000);
    retry.stop();
  });

  it("connects once after its wait, or at once, only while it waits", () => {
    let connects = 0;
    const retry = new Retry(() => connects++);
    retry.now(); // not waiting: e.g. connecting, or open
    expect(connects).toBe(0);
    retry.later();
    retry.later(); // the wait anew, not a second one
    vi.advanceTimersByTime(2_000);
    expect(connects).toBe(1);
    retry.now(); // connecting since
    expect(connects).toBe(1);
    expect(retry.later()).toBe(4_000);
    retry.now();
    expect(connects).toBe(2);
    expect(retry.later()).toBe(1_000); // from the first wait again
    retry.stop();
    vi.advanceTimersByTime(LONG);
    expect(connects).toBe(2);
  });
});

describe("a silence", () => {
  function watched(): { silence: Silence; lost: () => number } {
    let lost = 0;
    const silence = new Silence(() => lost++);
    silence.start();
    return { silence, lost: () => lost };
  }

  it("is lost when it does not open within CONNECT", () => {
    const { lost } = watched();
    vi.advanceTimersByTime(CONNECT);
    expect(lost()).toBe(0);
    vi.advanceTimersByTime(1_000);
    expect(lost()).toBe(1);
    vi.advanceTimersByTime(LONG);
    expect(lost()).toBe(1); // once
  });

  it("once open, is lost only after SILENCE without a message", () => {
    const { silence, lost } = watched();
    vi.advanceTimersByTime(CONNECT - 1_000);
    silence.open();
    vi.advanceTimersByTime(SILENCE - 1_000);
    silence.heard();
    vi.advanceTimersByTime(SILENCE);
    expect(lost()).toBe(0);
    vi.advanceTimersByTime(1_000);
    expect(lost()).toBe(1);
  });

  it("counts by the monotonic clock, which a step of the wall clock does not move", () => {
    const { silence, lost } = watched();
    silence.open();
    vi.setSystemTime(Date.now() + 10 * SILENCE); // also as over a suspend that clock stops in
    vi.advanceTimersByTime(1_000);
    expect(lost()).toBe(0);
  });

  it("is lost at the first look after a suspend, where the monotonic clock ran on over it", () => {
    const { silence, lost } = watched();
    silence.open();
    const now = vi.spyOn(performance, "now").mockReturnValue(performance.now() + 10 * SILENCE);
    vi.advanceTimersByTime(1_000); // the first look, none while suspended
    expect(lost()).toBe(1);
    now.mockRestore();
  });

  it("is not watched once stopped", () => {
    const { silence, lost } = watched();
    silence.stop();
    vi.advanceTimersByTime(LONG);
    expect(lost()).toBe(0);
  });
});
