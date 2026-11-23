// What the WebSockets of the GUI share: the close codes of the Server, and how long they wait
// before connecting again. The live connection and the streams of Terminals wait alike, as the
// same failures end both, e.g. the Daemon restarting or the laptop sleeping.

/** A wrong or renewed token (`REFUSED` in src/hephaistos/daemon/server/live.py), as for HTTP 401. */
export const REFUSED = 4401;
/** A stream ended while its Terminal is still there, e.g. as the Daemon stops: connect again
 * after the first wait (`AGAIN` in src/hephaistos/daemon/server/streams.py). */
export const AGAIN = 4000;

export const FIRST_DELAY = 1_000; // before connecting again; doubles with each failure
export const LAST_DELAY = 30_000;

/** The waits before connecting again: FIRST_DELAY, doubling with each failure, to LAST_DELAY. */
export class Backoff {
  private wait = FIRST_DELAY;

  /** The wait before this attempt; the next one waits twice as long. */
  next(): number {
    const wait = this.wait;
    this.wait = Math.min(wait * 2, LAST_DELAY);
    return wait;
  }

  /** From the first wait again, e.g. once connected. */
  reset(): void {
    this.wait = FIRST_DELAY;
  }
}
