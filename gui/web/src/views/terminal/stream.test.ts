import { focusManager, onlineManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONNECT, FIRST_DELAY, SILENCE } from "../../api/sockets";
import { FakeStreamSocket as FakeSocket } from "../../test/terminal";
import { forgetToken, takeTokenFromUrl } from "../../token";
import { type Shown, TerminalStream } from "./stream";

const last = () => FakeSocket.opened.at(-1) as FakeSocket;
const decoded = (data: Uint8Array) => new TextDecoder().decode(data);

/** A terminal emulator that notes what it is shown, each write shown at once. */
function recording(): { shown: Shown; seen: string[] } {
  const seen: string[] = [];
  const shown: Shown = {
    screen: async (size, data) =>
      void seen.push(
        `screen ${size.columns}x${size.rows} (${size.history_limit}) ${decoded(data)}`,
      ),
    output: async (data) => void seen.push(`output ${decoded(data)}`),
    resized: (size) => void seen.push(`resized ${size.columns}x${size.rows}`),
    discarded: () => void seen.push("discarded"),
    ended: (ending) => void seen.push(`ended ${ending.exit_status}`),
    gone: (why, asked) => void seen.push(`gone ${why.gone}${asked ? " as asked" : ""}`),
    state: (state) => void seen.push(`state ${state}`),
  };
  return { shown, seen };
}

/** Lets what was given be shown, without running on the watch for a silence of an open stream. */
const shownAll = () => vi.advanceTimersByTimeAsync(0);

const streams: TerminalStream[] = []; // stopped after each test, which else would act on focus

function started(shown: Shown): TerminalStream {
  const stream = new TerminalStream(
    "T1",
    { columns: 80, rows: 24 },
    shown,
    (url) => new FakeSocket(url),
  );
  stream.start();
  streams.push(stream);
  return stream;
}

beforeEach(() => {
  FakeSocket.opened = [];
  vi.useFakeTimers();
  takeTokenFromUrl({ hash: "#token=secret", pathname: "/", search: "" } as Location);
});

afterEach(() => {
  for (const stream of streams.splice(0)) stream.stop();
  vi.useRealTimers();
  forgetToken();
});

describe("the stream of a Terminal", () => {
  it("gives the token and size first, then shows the Screen and output, acknowledging both", async () => {
    const { shown, seen } = recording();
    started(shown);
    expect(last().url).toBe("/api/terminals/T1/stream");
    last().open();
    expect(last().messages).toEqual([{ token: "secret", columns: 80, rows: 24 }]);
    last().screen({ columns: 80, rows: 24, history_limit: 500 }, "all of it");
    last().json({ resized: { columns: 90, rows: 30 } });
    last().bytes("more");
    await shownAll();
    expect(seen).toEqual([
      "state connecting",
      "state live",
      "screen 80x24 (500) all of it",
      "resized 90x30",
      "output more",
    ]);
    expect(last().messages.slice(1)).toEqual([{ ack: 9 }, { ack: 4 }]);
  });

  it("gathers the parts of a Screen, shows it once all came, and acknowledges them all", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().screen({ columns: 80, rows: 24, history_limit: 500 }, "all ", "of ", "it");
    last().bytes("more");
    last().screen({ columns: 80, rows: 24, history_limit: 500 }); // empty
    last().bytes("after");
    await shownAll();
    expect(seen.slice(2)).toEqual([
      "screen 80x24 (500) all of it",
      "output more",
      "screen 80x24 (500) ",
      "output after",
    ]);
    expect(last().messages.slice(1)).toEqual([{ ack: 9 }, { ack: 4 }, { ack: 0 }, { ack: 5 }]);
  });

  it("passes keys, sizes and colours, the colours again on connecting again", () => {
    const { shown } = recording();
    const stream = started(shown);
    stream.keys(new TextEncoder().encode("lost")); // not connected yet
    stream.colours({ foreground: "#d0d0d0", background: "#1e2024" });
    last().open();
    stream.keys(new TextEncoder().encode("ls\r"));
    stream.resize({ columns: 100, rows: 40 });
    const [first, colours, keys, size] = last().sent;
    expect(JSON.parse(first as string)).toEqual({ token: "secret", columns: 80, rows: 24 });
    expect(JSON.parse(colours as string)).toEqual({
      colours: { foreground: "#d0d0d0", background: "#1e2024" },
    });
    expect(decoded(keys as Uint8Array)).toBe("ls\r");
    expect(JSON.parse(size as string)).toEqual({ resize: { columns: 100, rows: 40 } });
    last().drop();
    vi.advanceTimersByTime(FIRST_DELAY);
    last().open();
    expect(last().messages).toEqual([
      { token: "secret", columns: 100, rows: 40 },
      { colours: { foreground: "#d0d0d0", background: "#1e2024" } },
    ]);
  });

  it("connects again ever later, soon after a stream that ended, never once gone", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().drop();
    vi.advanceTimersByTime(FIRST_DELAY - 1);
    expect(FakeSocket.opened).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(FakeSocket.opened).toHaveLength(2);
    last().drop();
    vi.advanceTimersByTime(FIRST_DELAY * 2);
    expect(FakeSocket.opened).toHaveLength(3);
    last().open();
    last().drop(4000); // the stream ended; its Terminal is there
    vi.advanceTimersByTime(FIRST_DELAY);
    expect(FakeSocket.opened).toHaveLength(4);
    last().open();
    last().json({ gone: "lost", gone_because: "server" });
    last().drop(1000);
    await vi.runAllTimersAsync();
    expect(FakeSocket.opened).toHaveLength(4);
    expect(seen.at(-1)).toBe("gone lost");
  });

  it("stops at a refused token, which it forgets", () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().drop(4401);
    vi.advanceTimersByTime(LONG);
    expect(FakeSocket.opened).toHaveLength(1);
    expect(seen.at(-1)).toBe("state refused");
  });

  it("acknowledges output only once shown, in order", async () => {
    const shownAt: (() => void)[] = [];
    const { shown } = recording();
    shown.output = () => new Promise<void>((resolve) => shownAt.push(resolve));
    started(shown);
    last().open();
    last().bytes("one");
    last().bytes("two");
    await shownAll();
    expect(last().messages).toHaveLength(1); // none acknowledged yet
    shownAt[0]?.();
    await shownAll();
    expect(last().messages.slice(1)).toEqual([{ ack: 3 }]);
    shownAt[1]?.();
    await shownAll();
    expect(last().messages.slice(1)).toEqual([{ ack: 3 }, { ack: 3 }]);
  });
});

const LONG = 60_000;

describe("connecting again after failing", () => {
  it("backs off also once connected, until a Screen came", () => {
    const { shown } = recording();
    started(shown);
    last().open();
    last().drop(1011); // tmux cannot show it
    vi.advanceTimersByTime(FIRST_DELAY);
    last().open();
    last().drop(1011);
    vi.advanceTimersByTime(FIRST_DELAY * 2 - 1);
    expect(FakeSocket.opened).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(FakeSocket.opened).toHaveLength(3);
  });

  it("shows nothing more once stopped, and sends sizes once", async () => {
    const { shown, seen } = recording();
    const stream = started(shown);
    last().open();
    stream.resize({ columns: 80, rows: 24 }); // as given: nothing to send
    expect(last().sent).toHaveLength(1);
    last().bytes("late");
    stream.stop();
    await vi.runAllTimersAsync();
    expect(seen).not.toContain("output late");
  });

  it("connects at once when asked, e.g. as the page gains focus, if waiting to", () => {
    const { shown } = recording();
    const stream = started(shown);
    stream.reconnectNow(); // connecting already
    expect(FakeSocket.opened).toHaveLength(1);
    last().drop();
    stream.reconnectNow();
    expect(FakeSocket.opened).toHaveLength(2);
    last().open();
    stream.reconnectNow(); // open
    expect(FakeSocket.opened).toHaveLength(2);
  });

  it("connects at once as the page gains focus or the network comes back, until stopped", () => {
    const { shown } = recording();
    const stream = started(shown);
    last().drop(); // waiting to connect again
    expect(FakeSocket.opened).toHaveLength(1);
    focusManager.onFocus(); // shown, as the page is in jsdom
    expect(FakeSocket.opened).toHaveLength(2);
    last().drop();
    onlineManager.setOnline(false);
    expect(FakeSocket.opened).toHaveLength(2); // gone offline: still waiting
    onlineManager.setOnline(true);
    expect(FakeSocket.opened).toHaveLength(3);
    last().drop();
    stream.stop();
    focusManager.onFocus();
    expect(FakeSocket.opened).toHaveLength(3);
  });

  it.each([
    [4000, "a stream that ended"],
    [1012, "the Daemon stopping"],
  ])("connects again soon after %i, %s, and waits no longer after it than before", (code) => {
    const { shown } = recording();
    started(shown);
    last().open();
    last().drop(code);
    vi.advanceTimersByTime(FIRST_DELAY);
    expect(FakeSocket.opened).toHaveLength(2);
    last().drop(); // the first failure: the first wait
    vi.advanceTimersByTime(FIRST_DELAY - 1);
    expect(FakeSocket.opened).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(FakeSocket.opened).toHaveLength(3);
  });

  it("listens to focus and the network no more once stopped", () => {
    const { shown } = recording();
    const stream = started(shown);
    expect([focusManager.hasListeners(), onlineManager.hasListeners()]).toEqual([true, true]);
    stream.stop();
    expect([focusManager.hasListeners(), onlineManager.hasListeners()]).toEqual([false, false]);
  });

  it("waits again from the first wait once it connected at once", () => {
    const { shown } = recording();
    started(shown);
    last().drop();
    vi.advanceTimersByTime(FIRST_DELAY);
    last().drop(); // the next wait is twice as long
    focusManager.onFocus();
    last().drop();
    vi.advanceTimersByTime(FIRST_DELAY);
    expect(FakeSocket.opened).toHaveLength(4);
  });
});

describe("a connection that stalls without closing", () => {
  const heartbeat = () => ({ heartbeat: new Date().toISOString() });

  it("stays while heartbeats come, which show nothing", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().screen({ columns: 80, rows: 24, history_limit: 500 }, "all of it");
    for (let beat = 0; beat < 6; beat++) {
      vi.advanceTimersByTime(SILENCE - 1_000);
      last().json(heartbeat());
    }
    await vi.runOnlyPendingTimersAsync();
    expect(FakeSocket.opened).toHaveLength(1);
    expect(seen).toEqual(["state connecting", "state live", "screen 80x24 (500) all of it"]);
  });

  it("stays while the parts of a large Screen come, each within the silence", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().json({ screen: { columns: 80, rows: 24, history_limit: 500 }, length: 9 });
    for (const part of ["all ", "of ", "it"]) {
      vi.advanceTimersByTime(SILENCE - 1_000);
      last().bytes(part);
    }
    await shownAll();
    expect(FakeSocket.opened).toHaveLength(1);
    expect(seen.at(-1)).toBe("screen 80x24 (500) all of it");
  });

  it("is dropped after a silence, which focus, the network and typing do not end", () => {
    const { shown, seen } = recording();
    const stream = started(shown);
    last().open();
    last().screen({ columns: 80, rows: 24, history_limit: 500 }, "all of it");
    const stalled = last();
    vi.advanceTimersByTime(SILENCE - 1_000);
    focusManager.onFocus();
    onlineManager.setOnline(false);
    onlineManager.setOnline(true);
    stream.keys(new TextEncoder().encode("ls\r")); // sent to it, and lost
    expect(FakeSocket.opened).toHaveLength(1);
    vi.advanceTimersByTime(2_000);
    expect(stalled.closed).toBe(true);
    expect(seen.at(-1)).toBe("state reconnecting");
    vi.advanceTimersByTime(FIRST_DELAY); // the first wait, as a Screen came
    expect(FakeSocket.opened).toHaveLength(2);
    last().open();
    stream.keys(new TextEncoder().encode("pwd\r"));
    expect(decoded(last().sent.at(-1) as Uint8Array)).toBe("pwd\r");
    expect(decoded(stalled.sent.at(-1) as Uint8Array)).toBe("ls\r");
  });

  it("is dropped when it never opens, or never says anything after the token", () => {
    const { shown } = recording();
    const stream = started(shown);
    const stuck = last();
    vi.advanceTimersByTime(CONNECT - 1_000);
    focusManager.onFocus(); // connecting, left to its deadline
    onlineManager.setOnline(false);
    onlineManager.setOnline(true);
    stream.keys(new TextEncoder().encode("x"));
    expect([FakeSocket.opened, stuck.closed]).toEqual([[stuck], false]);
    vi.advanceTimersByTime(2_000);
    expect(stuck.closed).toBe(true);
    vi.advanceTimersByTime(FIRST_DELAY);
    expect(FakeSocket.opened).toHaveLength(2);
    const silent = last();
    silent.open(); // the token sent, and then nothing
    vi.advanceTimersByTime(SILENCE + 1_000);
    expect(silent.closed).toBe(true);
    vi.advanceTimersByTime(FIRST_DELAY * 2); // no Screen came: the next wait
    expect(FakeSocket.opened).toHaveLength(3);
  });

  it("connects no more once gone, also when the Server never closes", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().json({ gone: "closed", gone_because: null });
    vi.advanceTimersByTime(SILENCE + 1_000);
    await vi.runAllTimersAsync();
    expect(last().closed).toBe(true);
    expect(FakeSocket.opened).toHaveLength(1);
    expect(seen.at(-1)).toBe("gone closed");
  });

  it("closes its Terminal over the connection, answering what became of it", async () => {
    const { shown, seen } = recording();
    const stream = started(shown);
    expect(await stream.close(true)).toBe("unanswered"); // not connected
    last().open();
    const refusing = stream.close(true);
    expect(stream.close(false)).toBe(refusing); // asked again before the answer came
    expect(last().messages.slice(1)).toEqual([{ close: { only_at_prompt: true } }]);
    last().json({ refused: { message: "'vim' is running in api", running: true } });
    expect(await refusing).toEqual({
      refused: { message: "'vim' is running in api", running: true },
    });
    const closing = stream.close(false);
    expect(last().messages.at(-1)).toEqual({ close: { only_at_prompt: false } });
    last().json({ gone: "closed", gone_because: null });
    last().drop(1000);
    expect(await closing).toEqual({ gone: "closed", gone_because: null });
    await shownAll();
    expect(seen.at(-1)).toBe("gone closed as asked");
    await vi.advanceTimersByTimeAsync(FIRST_DELAY * 100);
    expect(FakeSocket.opened).toHaveLength(1);
  });

  it("only detaches, connecting no more, where another client shows its Terminal", async () => {
    const { shown, seen } = recording();
    const stream = started(shown);
    last().open();
    const closing = stream.close(true);
    last().json({ detached: true });
    last().drop(1000);
    expect(await closing).toEqual({ detached: true });
    await vi.advanceTimersByTimeAsync(FIRST_DELAY * 100);
    expect(FakeSocket.opened).toHaveLength(1);
    expect(seen.some((each) => each.startsWith("gone"))).toBe(false);
  });

  it("leaves a close unanswered once the connection goes first, or it stops", async () => {
    const { shown } = recording();
    const stream = started(shown);
    last().open();
    const dropped = stream.close(true);
    last().drop();
    expect(await dropped).toBe("unanswered");
    await vi.advanceTimersByTimeAsync(FIRST_DELAY);
    last().open();
    const stopped = stream.close(true);
    stream.stop();
    expect(await stopped).toBe("unanswered");
  });

  it("connects no more while its Terminal closes otherwise, then again unless stopped", async () => {
    const { shown } = recording();
    const stream = started(shown);
    const connecting = last();
    let done: (answer: string) => void = () => {};
    const closing = stream.apart(() => new Promise<string>((resolve) => (done = resolve)));
    expect(connecting.closed).toBe(true); // before it gave its token
    connecting.open();
    expect(connecting.sent).toEqual([]);
    stream.reconnectNow(); // e.g. as the page gains focus
    await vi.advanceTimersByTimeAsync(CONNECT + FIRST_DELAY * 100);
    expect(FakeSocket.opened).toHaveLength(1);
    done("closing");
    expect(await closing).toBe("closing");
    expect(FakeSocket.opened).toHaveLength(2);
    const stopping = stream.apart(async () => stream.stop());
    await stopping;
    expect(FakeSocket.opened).toHaveLength(2);
  });

  it("says a Terminal closed otherwise is gone, not as asked", async () => {
    const { shown, seen } = recording();
    started(shown);
    last().open();
    last().json({ gone: "closed", gone_because: null });
    await shownAll();
    expect(seen.at(-1)).toBe("gone closed");
  });
});
