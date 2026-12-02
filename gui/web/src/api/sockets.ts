// What the WebSockets of the GUI share: the close codes of the Server, when they connect again,
// and how they find a connection that stalls. The live connection and the streams of Terminals
// do so alike, as the same failures end both, e.g. the Daemon restarting or the laptop sleeping.
// Each is opened by a path relative to the page, which the browser resolves, `wss:` for `https:`.

/** A wrong or renewed token (`REFUSED` in src/hephaistos/daemon/server/live.py), as for HTTP 401. */
export const REFUSED = 4401;
/** A stream ended while its Terminal is still there, e.g. once its pane was killed by hand
 * beside another: connect again after the first wait (`AGAIN` in
 * src/hephaistos/daemon/server/streams.py). */
export const AGAIN = 4000;
/** "Service restart", the close code with which uvicorn closes each WebSocket as it shuts down,
 * e.g. as the Daemon stops or restarts (`shutdown` in
 * uvicorn/protocols/websockets/websockets_sansio_impl.py): connect again after the first wait. */
export const RESTART = 1012;

/** Whether a WebSocket closed with `code` connects again after the first wait, not ever later. */
export function soon(code: number): boolean {
  return code === AGAIN || code === RESTART;
}

export const FIRST_DELAY = 1_000; // before connecting again; doubles with each failure
export const MAX_DELAY = 30_000;

/**
 * When a WebSocket connects again: after FIRST_DELAY, doubling with each failure, to MAX_DELAY;
 * or at once while it waits to, e.g. as the page gains focus after a suspend, or the network
 * comes back. One connecting meanwhile is left to its deadline (`Silence`), so that a slow
 * connection is not cut and made again on each focus.
 */
export class Retry {
  private wait = FIRST_DELAY;
  private timer: ReturnType<typeof setTimeout> | undefined;

  /** `connect` makes a new WebSocket. */
  constructor(private readonly connect: () => void) {}

  /** Connects after the next wait, or after FIRST_DELAY if `soon`; the wait. */
  later(soon = false): number {
    const wait = soon ? FIRST_DELAY : this.wait;
    if (!soon) this.wait = Math.min(wait * 2, MAX_DELAY);
    this.stop();
    this.timer = setTimeout(() => {
      this.timer = undefined;
      this.connect();
    }, wait);
    return wait;
  }

  /** Connects at once, if waiting to, and from the first wait again. */
  now(): void {
    if (this.timer === undefined) return;
    this.stop();
    this.connected();
    this.connect();
  }

  /** From the first wait again, e.g. once connected. */
  connected(): void {
    this.wait = FIRST_DELAY;
  }

  /** Waits no more. */
  stop(): void {
    clearTimeout(this.timer);
    this.timer = undefined;
  }
}

/** Until it opens, a WebSocket has so long, then counts as lost: the Server accepts it before it
 * waits for the token, so only a network or a Server that is stuck takes longer. VS Code gives
 * its remote connection 10 s too, Orca 12 s. */
export const CONNECT = 10_000;
/** Once open, without any message for so long, a WebSocket counts as lost: over twice the time
 * between the heartbeats of the Server (`HEARTBEAT` in src/hephaistos/daemon/server/live.py). */
export const SILENCE = 25_000;
const WATCH_INTERVAL = 1_000; // between looks for a silence

/**
 * Finds a WebSocket that stalls without closing, which the browser may not notice for long:
 * stuck before it opens, or half open after a suspend. One that does not open within CONNECT,
 * or once open brings no message for SILENCE, is lost, as the Server sends a heartbeat whenever
 * it sends nothing else. Focus, the network coming back and typing cannot tell such a one from
 * one that is fine, so only its silence does.
 *
 * It counts by the monotonic clock of the page (`performance.now`), which a step of the wall
 * clock, e.g. by NTP, does not move. Whether that clock runs on over a suspend differs between
 * browsers and systems (https://developer.mozilla.org/en-US/docs/Web/API/Performance/now#ticking_during_sleep):
 * where it stops, a connection stays live on waking until a silence after it; where it runs on,
 * the connection counts as lost at the first look after waking, and is made again.
 */
export class Silence {
  private heardAt = 0;
  private opened = false;
  private watch: ReturnType<typeof setInterval> | undefined;

  /** `lost` is told of a silence, once for each `start`. */
  constructor(private readonly lost: () => void) {}

  /** Watches a new WebSocket, from now, until it opens. */
  start(): void {
    this.stop();
    this.opened = false;
    this.heardAt = performance.now();
    // A look each WATCH_INTERVAL; probing only after a silence would cost less
    // (docs/ideas/gui.md#live-updates).
    this.watch = setInterval(() => {
      if (performance.now() - this.heardAt <= (this.opened ? SILENCE : CONNECT)) return;
      this.stop();
      this.lost();
    }, WATCH_INTERVAL);
  }

  /** It opened: from now on, its silence counts. */
  open(): void {
    this.opened = true;
    this.heard();
  }

  /** It brought a message. */
  heard(): void {
    this.heardAt = performance.now();
  }

  /** It closed, or was dropped. */
  stop(): void {
    clearInterval(this.watch);
    this.watch = undefined;
  }
}
