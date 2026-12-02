// The live connection to this Machine's Server: it invalidates what changed, and the queries that
// show it are asked again. On connecting, everything shown is, as invalidations may have been
// missed.

import {
  focusManager,
  onlineManager,
  type Query,
  type QueryClient,
  useQueryClient,
} from "@tanstack/react-query";
import { createAtom, useSelector } from "@tanstack/react-store";
import { useEffect } from "react";
import { forgetToken, token } from "../token";
import type { Schemas } from "./client";
import { KEYS, type KeyName, listingsAskedAgain, observe } from "./queries";
import { REFUSED, Retry, Silence, soon } from "./sockets";

export type Invalidation = Schemas["LiveInvalidateJson"]["invalidate"][number];

/** What each invalidation has asked again. */
export const INVALIDATED: Record<Invalidation, KeyName[]> = {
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

/** Asked again each time the page gains focus: what changes by hand, which no invalidation covers,
 * e.g. a file edited, the working tree of a Checkout, or a setting. */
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
 * git activity, e.g. a commit, which the pass finds and invalidates too. */
export const ON_FOCUS_GAP: KeyName[] = ["history", "graph"];

/** Asked again only on connecting, as everything is: what changes only with the Daemon. */
export const ON_CONNECT: KeyName[] = ["info", "eventKinds"];

export const FOCUS_GAP = 10_000; // between passes asked for on gaining focus, with ON_FOCUS_GAP

export type Connection =
  | { state: "connecting" } // never connected yet
  | { state: "live"; since: number }
  // `since` by the wall clock, for when; `retryAt` by the clock of the page (`performance.now`),
  // as the countdown to the next try, which setting the wall clock does not change.
  | { state: "disconnected"; since: number; retryAt: number };

const connection = createAtom<Connection>({ state: "connecting" });

/** The live connection's state, for showing it. */
export function useConnection(): Connection {
  return useSelector(connection);
}

/**
 * Asks again for the queries named, as invalidations and focus name them. One already loading anew
 * is not cut short, as invalidating does by default: an invalidation a second would do so to one
 * that takes longer, e.g. a list of many pages, which then never ended, its next page waiting for
 * it (`Paging`). It is asked again once that ends instead, for what changed meanwhile, once for all
 * the invalidations meanwhile.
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
        // All marked as maybe changed, as a directory asked for ahead is trusted only until then;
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

/** One live connection: reconnects until stopped, ever later after each failure, or a silence. */
class LiveConnection {
  private socket: WebSocket | null = null;
  private readonly retry = new Retry(() => this.connect());
  private readonly silence = new Silence(() => {
    this.drop();
    this.lost();
  });

  constructor(private readonly asking: AskAgain) {}

  start(): void {
    connection.set({ state: "connecting" });
    this.connect();
  }

  stop(): void {
    this.retry.stop();
    this.drop();
  }

  /** Connects at once if waiting to, e.g. as the page gains focus after a suspend, or the
   * network comes back; one connecting is left to its deadline. */
  reconnectNow(): void {
    this.retry.now();
  }

  private connect(): void {
    const socket = new WebSocket("/api/live");
    this.socket = socket;
    this.silence.start();
    const sent = token();
    socket.onopen = () => {
      socket.send(JSON.stringify({ token: sent }));
      this.silence.open();
      this.retry.connected();
      connection.set({ state: "live", since: Date.now() });
      // As invalidations are asked again: what is shown, letting what loads end.
      this.asking.names(Object.keys(KEYS) as KeyName[]);
    };
    socket.onmessage = (event: MessageEvent) => {
      this.silence.heard();
      const message = JSON.parse(String(event.data)) as Partial<Schemas["LiveInvalidateJson"]>;
      for (const invalidation of message.invalidate ?? [])
        this.asking.names(INVALIDATED[invalidation] ?? []);
    };
    socket.onclose = (event: CloseEvent) => {
      if (socket !== this.socket) return;
      this.socket = null;
      this.silence.stop();
      // Refused: the page then shows how to get the token; unless a newer one came meanwhile,
      // tried next.
      if (event.code === REFUSED) forgetToken(sent);
      if (event.code !== REFUSED || token() !== null) this.lost(soon(event.code));
    };
  }

  /** Closes the socket without waiting for its handshake, which a stuck one never finishes. */
  private drop(): void {
    const socket = this.socket;
    this.socket = null;
    this.silence.stop();
    if (socket === null) return;
    socket.onopen = socket.onmessage = socket.onclose = null;
    socket.close();
  }

  /** Connects again after the next wait, or after the first if `early`, e.g. as the Daemon
   * stops (`soon`). */
  private lost(early = false): void {
    const current = connection.get();
    const since = current.state === "disconnected" ? current.since : Date.now();
    const delay = this.retry.later(early);
    connection.set({ state: "disconnected", since, retryAt: performance.now() + delay });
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
 * `focusManager`): reconnects at once, asks again for what no invalidation covers, and, at most
 * every FOCUS_GAP, for the commits too and for a pass. It reconnects at once too as the network
 * comes back (`onlineManager`), as the streams of Terminals do.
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
      if (performance.now() - lastPass < FOCUS_GAP) return;
      lastPass = performance.now();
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
