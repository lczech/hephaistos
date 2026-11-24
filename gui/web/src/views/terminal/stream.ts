// The stream of a Terminal: one WebSocket per Terminal View, to the Server of its Machine
// (`/api/terminals/{id}/stream`, docs/design/daemon/server.md#terminals).

import { focusManager, onlineManager } from "@tanstack/react-query";
import type { Schemas } from "../../api/client";
import { AGAIN, REFUSED, Retry, Silence } from "../../api/sockets";
import { forgetToken, token } from "../../token";

export type Size = Schemas["SizeJson"];
/** The size of a Screen, and the lines its Terminal keeps above it at most, as tmux says. */
export type ScreenSize = Schemas["ScreenJson"];
export type Ending = Schemas["EndingJson"];
export type Colours = Schemas["ColoursJson"];
/** Why a Terminal shows nothing, as the Core says: closed, nothing of it left; closing, closed
 * while programs of it are left; ended, its session closed by itself while programs of it are
 * left; lost (to restore first); or ended, its last screen gone. */
export type Gone = Schemas["StreamGoneJson"]["gone"];
export type StreamState = "connecting" | "live" | "reconnecting" | "refused" | "stopped";

/**
 * What a stream shows, in the order it comes: a write resolves once its terminal emulator has
 * shown it, and only then is it acknowledged, which the Server's flow control waits for.
 */
export interface Shown {
  screen(size: ScreenSize, data: Uint8Array): Promise<void>; // all of it, for a fresh terminal
  output(data: Uint8Array): Promise<void>;
  resized(size: Size): void; // the output after it is for this size
  dropped(): void; // output was dropped while lagging: a Screen comes
  ended(ending: Ending): void; // its program ended; it shows its last screen
  gone(why: Gone): void; // nothing to show: the stream connects no more
  state(state: StreamState): void;
}

/** A Screen whose bytes come in binary messages after it (`SCREEN_PART` in
 * src/hephaistos/daemon/server/streams.py), as a WebSocket delivers only whole messages: so a
 * large one on a slow link brings a message before its silence counts as lost. */
interface Gathered {
  size: ScreenSize;
  bytes: Uint8Array; // all of them, `at` of them come
  at: number;
}

type Socket = Pick<WebSocket, "send" | "close"> & {
  binaryType: BinaryType;
  onopen: ((event: Event) => void) | null;
  onmessage: ((event: MessageEvent) => void) | null;
  onclose: ((event: CloseEvent) => void) | null;
};

/**
 * The stream of a Terminal: connects again until stopped or gone, ever later after each failure,
 * but at once as the page is shown or gains focus, e.g. after a suspend, or the network comes
 * back, as the `focusManager` and `onlineManager` of TanStack Query tell, which the live connection
 * follows too (`Retry`). A connection that does not open in time, or stalls once open, is
 * dropped and made again, as the live connection is (`Silence`). Output goes on whether the page
 * has focus or not.
 */
export class TerminalStream {
  private socket: Socket | null = null;
  private open = false;
  private readonly retry = new Retry(() => this.connect());
  private readonly silence = new Silence(() => {
    this.drop();
    if (!this.finished) this.later(false);
  });
  private unsubscribe: (() => void)[] = [];
  private screen: Gathered | null = null; // a Screen, while its bytes are to come
  private written: Promise<void> = Promise.resolve(); // what is shown, in order
  private finished = false; // stopped, or gone
  private stopped = false; // nothing more is shown
  private colouring: Colours | null = null;

  constructor(
    private readonly id: string,
    private size: Size,
    private readonly shown: Shown,
    private readonly connectTo: (url: URL) => Socket = (url) => new WebSocket(url),
  ) {}

  start(): void {
    this.shown.state("connecting");
    this.unsubscribe = [
      focusManager.subscribe((focused) => focused && this.reconnectNow()),
      onlineManager.subscribe((online) => online && this.reconnectNow()),
    ];
    this.connect();
  }

  stop(): void {
    this.finished = true;
    this.stopped = true;
    for (const unsubscribe of this.unsubscribe) unsubscribe();
    this.retry.stop();
    this.drop();
    this.shown.state("stopped");
  }

  /** Connects at once if waiting to, e.g. as the page gains focus after a suspend; one
   * connecting is left to its deadline. */
  reconnectNow(): void {
    this.retry.now();
  }

  /** Keys as the terminal emulator gives them, e.g. ESC [ A for Up; none while disconnected. */
  keys(data: Uint8Array): void {
    if (this.open) this.socket?.send(data);
  }

  resize(size: Size): void {
    if (size.columns === this.size.columns && size.rows === this.size.rows) return;
    this.size = size;
    if (this.open) this.socket?.send(JSON.stringify({ resize: size }));
  }

  /** The colours programs get when they ask, given again on each connection. */
  colours(colours: Colours): void {
    this.colouring = colours;
    if (this.open) this.socket?.send(JSON.stringify({ colours }));
  }

  private connect(): void {
    const url = new URL(`/api/terminals/${this.id}/stream`, window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = this.connectTo(url);
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    this.silence.start();
    this.screen = null;
    const sent = token();
    socket.onopen = () => {
      this.open = true;
      this.silence.open();
      socket.send(JSON.stringify({ token: sent, ...this.size }));
      if (this.colouring) socket.send(JSON.stringify({ colours: this.colouring }));
      this.shown.state("live");
    };
    socket.onmessage = (event: MessageEvent) => {
      this.silence.heard();
      this.take(socket, event.data);
    };
    socket.onclose = (event: CloseEvent) => {
      if (socket !== this.socket) return;
      this.socket = null;
      this.open = false;
      this.silence.stop();
      if (this.finished) return;
      if (event.code === REFUSED) {
        forgetToken(sent); // the page then shows how to get one, unless a newer one came
        if (token() === null) {
          this.shown.state("refused");
          return;
        }
      }
      this.later(event.code === AGAIN);
    };
  }

  /** Acts on a message in order with what is shown before it. */
  private take(socket: Socket, data: unknown): void {
    if (typeof data !== "string") {
      const bytes = new Uint8Array(data as ArrayBuffer);
      const screen = this.screen;
      if (screen === null) this.shownThen(() => this.show(socket, bytes));
      else {
        screen.bytes.set(bytes, screen.at);
        screen.at += bytes.length;
        if (screen.at >= screen.bytes.length) this.gathered(socket, screen);
      }
      return;
    }
    // A heartbeat, which only says that the connection is alive, is none of these.
    const message = JSON.parse(data) as Record<string, unknown>;
    if ("screen" in message) {
      const { screen, length } = message as Schemas["StreamScreenJson"];
      this.screen = { size: screen, bytes: new Uint8Array(length), at: 0 };
      if (length === 0) this.gathered(socket, this.screen);
    } else if ("resized" in message)
      this.shownThen(() => this.shown.resized(message.resized as Size));
    else if ("dropped" in message) this.shownThen(() => this.shown.dropped());
    else if ("ended" in message) this.shownThen(() => this.shown.ended(message.ended as Ending));
    else if ("gone" in message) {
      this.finished = true;
      this.shownThen(() => this.shown.gone(message.gone as Gone));
    }
  }

  /** Shows a Screen whose bytes all came. */
  private gathered(socket: Socket, { size, bytes }: Gathered): void {
    this.screen = null;
    this.retry.connected(); // shown: so it may fail again as soon as the first time
    this.shownThen(() => this.show(socket, bytes, size));
  }

  /** Shows output, or a Screen of `size`, then acknowledges its bytes. */
  private async show(socket: Socket, bytes: Uint8Array, size?: ScreenSize): Promise<void> {
    await (size ? this.shown.screen(size, bytes) : this.shown.output(bytes));
    if (socket === this.socket) socket.send(JSON.stringify({ ack: bytes.length }));
  }

  private shownThen(next: () => void | Promise<void>): void {
    const unlessStopped = () => (this.stopped ? undefined : next());
    this.written = this.written.then(unlessStopped, unlessStopped);
  }

  /** Connects again: soon for a stream that ended while its Terminal is there, else ever later. */
  private later(soon: boolean): void {
    this.shown.state("reconnecting");
    this.retry.later(soon);
  }

  /** Closes the socket without waiting for its handshake, which a stuck one never finishes. */
  private drop(): void {
    const socket = this.socket;
    this.socket = null;
    this.open = false;
    this.silence.stop();
    if (socket === null) return;
    socket.onopen = socket.onmessage = socket.onclose = null;
    socket.close();
  }
}
