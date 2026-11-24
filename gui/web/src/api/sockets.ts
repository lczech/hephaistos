// What the WebSockets of the GUI share: the close codes of the Server, how long they wait before
// connecting again, and how they find a connection that stalls. The live connection and the
// streams of Terminals do so alike, as the same failures end both, e.g. the Daemon restarting or
// the laptop sleeping.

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

/** Without opening or any message for so long, a WebSocket counts as lost: over twice the time
 * between the heartbeats of the Server (`HEARTBEAT` in src/hephaistos/daemon/server/live.py). */
export const SILENCE = 25_000;
const WATCH_INTERVAL = 1_000; // between looks for a silence

/**
 * Finds a WebSocket that stalls without closing, which the browser may not notice for long:
 * stuck before it opens, or half open after a suspend. One that neither opens nor brings a
 * message for SILENCE is lost, connecting included, as the Server sends a heartbeat whenever it
 * sends nothing else. Focus, the network coming back and typing cannot tell such a one from one
 * that is fine, so only its silence does.
 *
 * It looks every WATCH_INTERVAL, for each WebSocket: a candidate to save CPU later, as the web
 * client of Orca does, probing only after a silence, and only while the page is visible.
 */
export class Silence {
  private heardAt = 0;
  private watch: ReturnType<typeof setInterval> | undefined;

  /** `lost` is told of a silence, once for each `start`. */
  constructor(private readonly lost: () => void) {}

  /** Watches a new WebSocket, from now. */
  start(): void {
    this.stop();
    this.heardAt = Date.now();
    this.watch = setInterval(() => {
      if (Date.now() - this.heardAt <= SILENCE) return;
      this.stop();
      this.lost();
    }, WATCH_INTERVAL);
  }

  /** It opened, or brought a message. */
  heard(): void {
    this.heardAt = Date.now();
  }

  /** It closed, or was dropped. */
  stop(): void {
    clearInterval(this.watch);
    this.watch = undefined;
  }
}
