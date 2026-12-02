import { useEffect, useState } from "react";

/** The clock of the page, which setting the wall clock does not change: for counting down. */
export const pageClock = () => performance.now();

/** The current time, updated every `interval` ms, so that ages shown keep counting; by the wall
 * clock, or by `clock`. */
export function useNow(interval = 1_000, clock: () => number = Date.now): number {
  const [now, setNow] = useState(clock);
  useEffect(() => {
    const timer = setInterval(() => setNow(clock()), interval);
    return () => clearInterval(timer);
  }, [interval, clock]);
  return now;
}
