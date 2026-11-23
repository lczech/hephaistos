// The live connection to this Machine's Server: it hints at what changed, and the queries that
// show it are asked again. On connecting, everything shown is, as hints may have been missed.

import {
  focusManager,
  onlineManager,
  type Query,
  type QueryClient,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useSyncExternalStore } from "react";
import { forgetToken, token } from "../token";
import type { Schemas } from "./client";
import { KEYS, type KeyName, listingsAskedAgain, observe } from "./queries";
import { Backoff, REFUSED } from "./sockets";

export type Hint = Schemas["LiveHintsJson"]["hints"][number];

/** What each hint has asked again. */
export const HINTED: Record<Hint, KeyName[]> = {
  data: [
    "repositories",
    "terminals",
    "machines",
    "events",
    "db",
    "changes",
    "diff",
    "history",
    "graph",
    "files",
  ],
  daemon: ["daemon"],
  log: ["log"],
};

/** Asked again each time the page gains focus: what changes by hand, which no hint covers, e.g.
 * a file edited, the working tree of a Checkout, or a setting. */
export const ON_FOCUS: KeyName[] = [
  "config",
  "daemon",
  "status",
  "changes",
  "diff",
  "files",
  "paths",
];

/** Asked again on gaining focus with the pass, at most every FOCUS_GAP: what changes only with
 * git activity, e.g. a commit, which the pass finds and hints at too. */
export const ON_FOCUS_GAP: KeyName[] = ["history", "graph"];

/** Asked again only on connecting, as everything is: what changes only with the Daemon. */
export const ON_CONNECT: KeyName[] = ["info", "eventKinds"];

export const SILENCE = 25_000; // without any message, the connection counts as lost
export const FOCUS_GAP = 10_000; // between passes asked for on gaining focus, with ON_FOCUS_GAP
const WATCH_INTERVAL = 1_000;

export type Connection =
  | { state: "connecting" } // never connected yet
  | { state: "live"; since: number }
  | { state: "disconnected"; since: number; retryAt: number };

let connection: Connection = { state: "connecting" };
const listeners = new Set<() => void>();

function set(next: Connection): void {
  connection = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The live connection's state, for showing it. */
export function useConnection(): Connection {
  return useSyncExternalStore(subscribe, () => connection);
}

/**
 * Asks again for the queries named, as hints and focus name them. One already loading anew is
 * not cut short, as invalidating does by default: a hint a second would do so to one that takes
 * longer, e.g. a list of many pages, which then never ended, its next page waiting for it
 * (`Paging`). It is asked again once that ends instead, for what changed meanwhile, once for all
 * the hints meanwhile.
 */
class AskAgain {
  private readonly waiting = new Set<Query>();
  private readonly unsubscribe: () => void;

  constructor(private readonly client: QueryClient) {
    this.unsubscribe = client.getQueryCache().subscribe(({ type, query }) => {
      if (!this.waiting.has(query)) return;
      if (type === "removed") this.waiting.delete(query);
      else if (query.state.fetchStatus === "idle") {
        this.waiting.delete(query);
        void client.invalidateQueries(
          { queryKey: query.queryKey, exact: true },
          { cancelRefetch: false },
        );
      }
    });
  }

  names(names: KeyName[]): void {
    const { client } = this;
    for (const name of names) {
      for (const query of client.getQueryCache().findAll({ queryKey: KEYS[name] })) {
        if (query.state.fetchStatus === "fetching") this.waiting.add(query);
      }
      if (name !== "files") {
        void client.invalidateQueries({ queryKey: KEYS[name] }, { cancelRefetch: false });
      } else {
        // All marked as maybe changed, as a folder asked for ahead is trusted only until then;
        // asked again, those `listingsAskedAgain` says.
        const predicate = listingsAskedAgain(client);
        void client.invalidateQueries({ queryKey: KEYS.files, refetchType: "none" });
        void client.refetchQueries(
          { queryKey: KEYS.files, type: "active", predicate },
          { cancelRefetch: false },
        );
      }
    }
  }

  stop(): void {
    this.unsubscribe();
    this.waiting.clear();
  }
}

/** One live connection: reconnects until stopped, ever later after each failure. */
class LiveConnection {
  private socket: WebSocket | null = null;
  private readonly backoff = new Backoff();
  private retry: ReturnType<typeof setTimeout> | undefined;
  private watch: ReturnType<typeof setInterval> | undefined;
  private heard = 0; // when a message last arrived

  constructor(private readonly asking: AskAgain) {}

  start(): void {
    set({ state: "connecting" });
    this.watch = setInterval(() => this.checkSilence(), WATCH_INTERVAL);
    this.connect();
  }

  stop(): void {
    clearTimeout(this.retry);
    clearInterval(this.watch);
    this.drop();
  }

  /** Tries again at once, if disconnected; e.g. as the page gains focus after a suspend, or the
   * network comes back. */
  reconnectNow(): void {
    if (connection.state !== "disconnected") return;
    clearTimeout(this.retry);
    this.backoff.reset();
    this.drop(); // one still connecting, maybe stuck: else both would act
    this.connect();
  }

  private connect(): void {
    const url = new URL("/api/live", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    this.socket = socket;
    const sent = token();
    socket.onopen = () => {
      socket.send(JSON.stringify({ token: sent }));
      this.heard = Date.now();
      this.backoff.reset();
      set({ state: "live", since: Date.now() });
      // As hints are asked again: what is shown, letting what loads end.
      this.asking.names(Object.keys(KEYS) as KeyName[]);
    };
    socket.onmessage = (event: MessageEvent) => {
      this.heard = Date.now();
      const message = JSON.parse(String(event.data)) as Partial<Schemas["LiveHintsJson"]>;
      for (const hint of message.hints ?? []) this.asking.names(HINTED[hint] ?? []);
    };
    socket.onclose = (event: CloseEvent) => {
      if (socket !== this.socket) return;
      this.socket = null;
      // Refused: the page then shows how to get the token; unless a newer one came meanwhile,
      // tried next.
      if (event.code === REFUSED) forgetToken(sent);
      if (event.code !== REFUSED || token() !== null) this.lost();
    };
  }

  /** Closes the socket without waiting for its handshake, which a stuck one never finishes. */
  private drop(): void {
    const socket = this.socket;
    this.socket = null;
    if (socket === null) return;
    socket.onopen = socket.onmessage = socket.onclose = null;
    socket.close();
  }

  private checkSilence(): void {
    if (connection.state === "live" && Date.now() - this.heard > SILENCE) {
      this.drop();
      this.lost();
    }
  }

  private lost(): void {
    const since = connection.state === "disconnected" ? connection.since : Date.now();
    const delay = this.backoff.next();
    set({ state: "disconnected", since, retryAt: Date.now() + delay });
    this.retry = setTimeout(() => this.connect(), delay);
  }
}

// The page has focus when shown, as TanStack's default has it, and also when its window gains
// it: coming back from another, e.g. the editor, while the page stayed shown.
focusManager.setEventListener((changed) => {
  const listener = () => changed();
  window.addEventListener("visibilitychange", listener);
  window.addEventListener("focus", listener);
  return () => {
    window.removeEventListener("visibilitychange", listener);
    window.removeEventListener("focus", listener);
  };
});

/**
 * Keeps the live connection while mounted, and acts on the page gaining focus (TanStack's
 * `focusManager`): reconnects at once, asks again for what no hint covers, and, at most every
 * FOCUS_GAP, for the commits too and for a pass. It reconnects at once too as the network comes
 * back (`onlineManager`), as the streams of Terminals do.
 */
export function useLiveUpdates(): void {
  const client = useQueryClient();
  useEffect(() => {
    const asking = new AskAgain(client);
    const live = new LiveConnection(asking);
    live.start();
    let lastPass = Number.NEGATIVE_INFINITY;
    const onFocus = () => {
      if (!focusManager.isFocused()) return;
      live.reconnectNow();
      asking.names(ON_FOCUS);
      if (Date.now() - lastPass < FOCUS_GAP) return;
      lastPass = Date.now();
      asking.names(ON_FOCUS_GAP);
      // A failed pass shows in the Daemon's status, like any other.
      void observe().catch(() => undefined);
    };
    onFocus();
    const unsubscribe = [
      focusManager.subscribe(onFocus),
      onlineManager.subscribe((online) => online && live.reconnectNow()),
    ];
    return () => {
      for (const each of unsubscribe) each();
      live.stop();
      asking.stop();
    };
  }, [client]);
}
