import { onlineManager, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FakeSocket, lastSocket } from "../test/live";
import { renderWithQueries, serve } from "../test/server";
import { takeTokenFromUrl, token } from "../token";
import { retryText } from "../views/status/health";
import {
  FOCUS_GAP,
  INVALIDATED,
  ON_CONNECT,
  ON_FOCUS,
  ON_FOCUS_GAP,
  useConnection,
  useLiveUpdates,
} from "./live";
import { KEYS, type KeyName, listingsAskedAgain } from "./queries";
import { CONNECT, FIRST_DELAY, MAX_DELAY, SILENCE } from "./sockets";

function Live() {
  useLiveUpdates();
  return createElement("p", { "data-testid": "connection" }, JSON.stringify(useConnection()));
}

/** A View asking once for its answer, by the key `old`. */
function Answer({ ask }: { ask: () => string }) {
  useQuery({ queryKey: ["old"], queryFn: ask });
  return null;
}

function start() {
  const rendered = renderWithQueries(createElement(Live));
  const invalidated = vi.spyOn(rendered.client, "invalidateQueries");
  const connection = () => JSON.parse(rendered.getByTestId("connection").textContent ?? "");
  return { invalidated, connection };
}

// The listings are all marked as changed, and some asked again (`listingsAskedAgain`).
const keysOf = (names: KeyName[]) =>
  names.map((name): [object] | [object, object] =>
    name === "files"
      ? [{ queryKey: KEYS.files, refetchType: "none" }]
      : [{ queryKey: KEYS[name] }, { cancelRefetch: false }],
  );

function wait(ms: number): void {
  act(() => vi.advanceTimersByTime(ms));
}

beforeEach(() => {
  vi.useFakeTimers();
  window.history.replaceState(null, "", "/#token=secret");
  takeTokenFromUrl();
  serve({ "POST /api/observe": () => new Response(null, { status: 204 }) });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("the live connection", () => {
  it("sends the token first, then asks again for everything", () => {
    const { invalidated, connection } = start();
    expect(connection()).toEqual({ state: "connecting" });
    expect(lastSocket().url).toBe("/api/live");
    invalidated.mockClear();
    act(() => lastSocket().open());
    expect(lastSocket().sent).toEqual([JSON.stringify({ token: "secret" })]);
    expect(invalidated.mock.calls).toEqual(keysOf(Object.keys(KEYS) as KeyName[]));
    expect(connection()).toEqual({ state: "live", since: Date.now() });
  });

  it("asks again on connecting as invalidations do, cutting short nothing loading", async () => {
    let asked = 0;
    const waiting: (() => void)[] = [];
    const aborted: boolean[] = [];
    function History() {
      useQuery({
        queryKey: [...KEYS.history, "x"],
        queryFn: ({ signal }) => {
          asked += 1;
          signal.addEventListener("abort", () => aborted.push(true));
          return new Promise<number>((resolve) => waiting.push(() => resolve(asked)));
        },
      });
      return createElement(Live);
    }
    const { client } = renderWithQueries(createElement(History));
    const answer = async () => {
      await act(async () => {
        for (const done of waiting.splice(0)) done();
      });
    };
    await answer();
    // Loading anew, with an answer shown, as the connection opens.
    act(() => void client.refetchQueries({ queryKey: KEYS.history }));
    expect(asked).toBe(2);
    await act(async () => lastSocket().open());
    expect([asked, aborted]).toEqual([2, []]);
    await answer();
    expect([asked, aborted]).toEqual([3, []]); // once more, for what was missed meanwhile
  });

  it("asks again for what each invalidation names, and only that", () => {
    const { invalidated } = start();
    act(() => lastSocket().open());
    invalidated.mockClear();
    act(() => lastSocket().receive({ invalidate: ["daemon", "log"] }));
    expect(invalidated.mock.calls).toEqual(keysOf(["daemon", "log"]));
    invalidated.mockClear();
    act(() => lastSocket().receive({ heartbeat: new Date().toISOString() }));
    expect(invalidated).not.toHaveBeenCalled();
  });

  it("asks again on a data invalidation for what State and Events show, written out", () => {
    const { invalidated } = start();
    act(() => lastSocket().open());
    invalidated.mockClear();
    act(() => lastSocket().receive({ invalidate: ["data"] }));
    expect(invalidated.mock.calls).toEqual(
      keysOf([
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
      ]),
    );
  });

  it("lets what loads anew end, then asks again once for the invalidations meanwhile", async () => {
    let asked = 0;
    const waiting: (() => void)[] = [];
    const aborted: boolean[] = [];
    function History() {
      useQuery({
        queryKey: [...KEYS.history, "x"],
        queryFn: ({ signal }) => {
          asked += 1;
          signal.addEventListener("abort", () => aborted.push(true));
          return new Promise<number>((resolve) => waiting.push(() => resolve(asked)));
        },
      });
      return createElement(Live);
    }
    const { client } = renderWithQueries(createElement(History));
    act(() => lastSocket().open());
    const answer = async () => {
      await act(async () => {
        for (const done of waiting.splice(0)) done();
      });
    };
    while (client.isFetching() > 0) await answer();
    const before = asked;
    act(() => lastSocket().receive({ invalidate: ["data"] }));
    expect(asked).toBe(before + 1);
    // Loading anew, taking longer than the invalidations a second: not cut short, nor started over.
    act(() => lastSocket().receive({ invalidate: ["data"] }));
    act(() => lastSocket().receive({ invalidate: ["data"] }));
    expect([asked, aborted]).toEqual([before + 1, []]);
    await answer();
    expect(asked).toBe(before + 2); // once more, for what changed meanwhile
    await answer();
    wait(1_000);
    expect([asked, aborted, client.isFetching()]).toEqual([before + 2, [], 0]);
  });

  it("counts as lost after a silence, and reconnects", () => {
    const { connection } = start();
    act(() => lastSocket().open());
    wait(SILENCE - 5_000);
    act(() => lastSocket().receive({ heartbeat: new Date().toISOString() }));
    wait(SILENCE - 1_000);
    expect(connection().state).toBe("live");
    const silent = lastSocket();
    wait(2_000);
    expect(silent.closed).toBe(true);
    expect(connection()).toMatchObject({ state: "disconnected", since: Date.now() });
    wait(FIRST_DELAY);
    expect(lastSocket()).not.toBe(silent);
  });

  it("counts as lost when stalled, which focus and the network coming back do not end", () => {
    const { connection } = start();
    act(() => lastSocket().open());
    const stalled = lastSocket();
    wait(SILENCE - 1_000);
    act(() => window.dispatchEvent(new Event("focus")));
    act(() => onlineManager.setOnline(false));
    act(() => onlineManager.setOnline(true));
    expect([lastSocket(), connection().state]).toEqual([stalled, "live"]);
    wait(2_000);
    expect(stalled.closed).toBe(true);
    wait(FIRST_DELAY);
    expect(lastSocket()).not.toBe(stalled);
  });

  it("counts as lost when it never opens, also the first time", () => {
    const { connection } = start();
    const stuck = lastSocket();
    wait(CONNECT);
    expect(connection().state).toBe("connecting");
    wait(1_000);
    expect(stuck.closed).toBe(true);
    expect(connection()).toMatchObject({ state: "disconnected", since: Date.now() });
    wait(FIRST_DELAY);
    expect(lastSocket()).not.toBe(stuck);
  });

  it("tries again ever later, and from the start once connected", () => {
    const { connection } = start();
    const delays: number[] = [];
    for (let attempt = 0; attempt < 7; attempt++) {
      act(() => lastSocket().drop());
      const { retryAt } = connection();
      delays.push(retryAt - performance.now());
      wait(retryAt - performance.now());
    }
    expect(delays).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, MAX_DELAY, MAX_DELAY]);
    act(() => lastSocket().open());
    act(() => lastSocket().drop());
    expect(connection().retryAt - performance.now()).toBe(FIRST_DELAY);
  });

  it("connects again soon after the Daemon stopping, and waits no longer after it", () => {
    const { connection } = start();
    act(() => lastSocket().open());
    act(() => lastSocket().drop(1012)); // uvicorn shutting down: the Daemon restarts
    expect(connection().retryAt - performance.now()).toBe(FIRST_DELAY);
    wait(FIRST_DELAY);
    act(() => lastSocket().drop()); // not up yet: the first failure, the first wait
    expect(connection().retryAt - performance.now()).toBe(FIRST_DELAY);
  });

  it("counts down to the next try by the clock of the page, which setting the wall clock does not change", () => {
    const { connection } = start();
    act(() => lastSocket().drop());
    vi.setSystemTime(Date.now() - 60_000); // set back, e.g. by NTP
    expect(retryText(connection().retryAt, performance.now())).toBe("trying again in 1 s");
    wait(FIRST_DELAY);
    expect(retryText(connection().retryAt, performance.now())).toBe("trying again");
  });

  it("stays disconnected since it was first lost", () => {
    const { connection } = start();
    act(() => lastSocket().open());
    act(() => lastSocket().drop());
    const since = Date.now();
    wait(FIRST_DELAY);
    act(() => lastSocket().drop());
    expect(connection()).toMatchObject({ state: "disconnected", since });
  });

  it("reconnects at once when the page gains focus", () => {
    start();
    act(() => lastSocket().drop());
    const lost = lastSocket();
    act(() => window.dispatchEvent(new Event("focus")));
    expect(lastSocket()).not.toBe(lost);
  });

  it("reconnects at once when the network comes back", () => {
    start();
    act(() => lastSocket().drop());
    const lost = lastSocket();
    act(() => onlineManager.setOnline(false));
    expect(lastSocket()).toBe(lost); // offline: still waiting
    act(() => onlineManager.setOnline(true));
    expect(lastSocket()).not.toBe(lost);
  });

  it("leaves one connecting to its deadline when focused, then connects at once", () => {
    const { connection } = start();
    act(() => lastSocket().drop());
    wait(FIRST_DELAY); // tried again: connecting
    const retry = lastSocket();
    wait(CONNECT - 1_000);
    // Coming back to the page tells of focus twice: its window, and the page shown.
    act(() => window.dispatchEvent(new Event("focus")));
    act(() => document.dispatchEvent(new Event("visibilitychange", { bubbles: true })));
    act(() => onlineManager.setOnline(false));
    act(() => onlineManager.setOnline(true));
    expect([lastSocket(), retry.closed]).toEqual([retry, false]);
    wait(2_000); // past its deadline
    expect([retry.closed, connection().state]).toEqual([true, "disconnected"]);
    act(() => window.dispatchEvent(new Event("focus"))); // waiting: at once
    expect(lastSocket()).not.toBe(retry);
    const sockets = FakeSocket.opened.slice(FakeSocket.opened.indexOf(retry));
    expect(sockets.filter((socket) => !socket.closed)).toEqual([lastSocket()]);
    // One left behind cannot say it is live.
    act(() => retry.open());
    expect(connection().state).toBe("disconnected");
  });

  it("forgets a token the Server refuses", () => {
    start();
    act(() => lastSocket().open());
    act(() => lastSocket().drop(4401, "wrong token"));
    expect(token()).toBeNull();
  });

  it("keeps a newer token than the one refused, and connects with it", () => {
    const { connection } = start();
    act(() => lastSocket().open());
    window.history.replaceState(null, "", "/#token=renewed");
    takeTokenFromUrl();
    const refused = lastSocket();
    act(() => refused.drop(4401, "wrong token"));
    expect(token()).toBe("renewed");
    // Connected again with it, not live meanwhile.
    expect(connection().state).toBe("disconnected");
    wait(FIRST_DELAY);
    expect(lastSocket()).not.toBe(refused);
    act(() => lastSocket().open());
    expect(lastSocket().sent).toEqual([JSON.stringify({ token: "renewed" })]);
  });

  it("asks again on focus for what no invalidation covers", () => {
    const { invalidated } = start();
    invalidated.mockClear();
    wait(60_000); // past the gap since the page opened
    act(() => window.dispatchEvent(new Event("focus")));
    expect(invalidated.mock.calls).toEqual(keysOf([...ON_FOCUS, ...ON_FOCUS_GAP]));
  });

  it("asks again on focus for the settings and what editing a file changes, written out", () => {
    expect([...ON_FOCUS].sort()).toEqual(
      ["changes", "config", "daemon", "diff", "files", "paths", "status"].sort(),
    );
    expect([...ON_FOCUS_GAP].sort()).toEqual(["graph", "history"]);
  });

  it("asks nothing again for being old, however long it waits", async () => {
    const { invalidated } = start();
    act(() => lastSocket().open());
    invalidated.mockClear();
    for (let minute = 0; minute < 60; minute += 1) {
      wait(20_000);
      act(() => lastSocket().receive({ heartbeat: new Date().toISOString() }));
      wait(20_000);
      act(() => lastSocket().receive({ heartbeat: new Date().toISOString() }));
      wait(20_000);
      act(() => lastSocket().receive({ heartbeat: new Date().toISOString() }));
    }
    expect(invalidated).not.toHaveBeenCalled();

    // Another View showing the same an hour on takes the answer kept (`staleTime: Infinity`).
    const asked = vi.fn(() => "answer");
    const { client, rerender } = renderWithQueries(createElement(Answer, { ask: asked }));
    await act(async () => vi.advanceTimersByTimeAsync(3_600_000));
    expect(asked).toHaveBeenCalledTimes(1);
    rerender(
      createElement(
        QueryClientProvider,
        { client },
        createElement(Answer, { ask: asked }),
        createElement(Answer, { key: "other", ask: asked }),
      ),
    );
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(asked).toHaveBeenCalledTimes(1);
  });

  it("asks again on each focus for what no invalidation covers, and for commits and a pass only after the gap", async () => {
    // Passes asked for, as sent: their answers may come later than the timers here run.
    const requests = serve({ "POST /api/observe": () => new Response(null, { status: 204 }) });
    const passes = () => requests.filter((request) => request.method === "POST").length;
    const { invalidated } = start();
    wait(60_000);
    invalidated.mockClear();
    act(() => window.dispatchEvent(new Event("focus")));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(passes()).toBe(2); // on starting, and past the gap
    wait(FOCUS_GAP / 2);
    act(() => window.dispatchEvent(new Event("focus")));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(passes()).toBe(2);
    // Twice within the gap: the changes of a Checkout both times, its History once.
    const asked = (name: KeyName) =>
      invalidated.mock.calls.filter(([filters]) => filters?.queryKey === KEYS[name]).length;
    expect(asked("changes")).toBe(2);
    expect(asked("diff")).toBe(2);
    expect(asked("history")).toBe(1);
    expect(asked("graph")).toBe(1);
  });

  it("asks again when the page is shown, as when its window gains focus", () => {
    const { invalidated } = start();
    invalidated.mockClear();
    wait(60_000);
    act(() => document.dispatchEvent(new Event("visibilitychange", { bubbles: true })));
    expect(invalidated.mock.calls).toEqual(keysOf([...ON_FOCUS, ...ON_FOCUS_GAP]));
  });

  it("asks again for a directory's names alone only where none with fields is kept", async () => {
    const { client } = renderWithQueries(createElement("p"));
    const listing = { path: "", top: null, entries: [], count: 0 };
    client.setQueryData(["files", { path: "/a" }], listing);
    client.setQueryData(["files", { path: "/a", fields: ["git"] }], listing);
    client.setQueryData(["files", { path: "/b" }], listing);
    const again = listingsAskedAgain(client);
    const asked = client
      .getQueryCache()
      .findAll({ queryKey: ["files"] })
      .filter(again);
    expect(asked.map((query) => query.queryKey[1])).toEqual([
      { path: "/a", fields: ["git"] },
      { path: "/b" },
    ]);
  });

  it("keeps every query current somehow", () => {
    const covered = new Set([
      ...Object.values(INVALIDATED).flat(),
      ...ON_FOCUS,
      ...ON_FOCUS_GAP,
      ...ON_CONNECT,
    ]);
    expect(Object.keys(KEYS).filter((name) => !covered.has(name as KeyName))).toEqual([]);
  });
});
