import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetToken, takeTokenFromUrl } from "../../token";
import { FIRST_DELAY, type Shown, TerminalStream } from "./stream";

/** A stand-in for a WebSocket that the tests feed and drop by hand, binary messages too. */
class FakeSocket {
  static opened: FakeSocket[] = [];
  readonly sent: (string | Uint8Array)[] = [];
  binaryType: BinaryType = "blob";
  closed = false;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(readonly url: URL) {
    FakeSocket.opened.push(this);
  }

  send(data: string | Uint8Array): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
  }

  open(): void {
    this.onopen?.(new Event("open"));
  }

  json(message: unknown): void {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(message) }));
  }

  bytes(text: string): void {
    const data = new TextEncoder().encode(text).buffer;
    this.onmessage?.(new MessageEvent("message", { data }));
  }

  drop(code = 1006): void {
    this.closed = true;
    this.onclose?.({ code, reason: "" } as CloseEvent);
  }

  /** What it sent as JSON. */
  get messages(): unknown[] {
    return this.sent.filter((sent) => typeof sent === "string").map((sent) => JSON.parse(sent));
  }
}

const last = () => FakeSocket.opened.at(-1) as FakeSocket;
const decoded = (data: Uint8Array) => new TextDecoder().decode(data);

/** A terminal emulator that notes what it is shown, each write shown at once. */
function recording(): { shown: Shown; seen: string[] } {
  const seen: string[] = [];
  const shown: Shown = {
    screen: async (size, data) =>
      void seen.push(`screen ${size.columns}x${size.rows} ${decoded(data)}`),
    output: async (data) => void seen.push(`output ${decoded(data)}`),
    resized: (size) => void seen.push(`resized ${size.columns}x${size.rows}`),
    dropped: () => void seen.push("dropped"),
    ended: (ending) => void seen.push(`ended ${ending.status}`),
    gone: (why) => void seen.push(`gone ${why}`),
    state: (state) => void seen.push(`state ${state}`),
  };
  return { shown, seen };
}

function started(shown: Shown): TerminalStream {
  const stream = new TerminalStream(
    "T1",
    { columns: 80, rows: 24 },
    shown,
    (url) => new FakeSocket(url),
  );
  stream.start();
  return stream;
}

beforeEach(() => {
  FakeSocket.opened = [];
  vi.useFakeTimers();
  takeTokenFromUrl({ hash: "#token=secret", pathname: "/", search: "" } as Location);
});

afterEach(() => {
  vi.useRealTimers();
  forgetToken();
});

describe("the stream of a Terminal", () => {
  it("gives the token and size first, then shows the Screen and output, acknowledging both", async () => {
    const { shown, seen } = recording();
    started(shown);
    expect(last().url.pathname).toBe("/api/terminals/T1/stream");
    last().open();
    expect(last().messages).toEqual([{ token: "secret", columns: 80, rows: 24 }]);
    last().json({ screen: { columns: 80, rows: 24 } });
    last().bytes("all of it");
    last().json({ resized: { columns: 90, rows: 30 } });
    last().bytes("more");
    await vi.runAllTimersAsync();
    expect(seen).toEqual([
      "state connecting",
      "state live",
      "screen 80x24 all of it",
      "resized 90x30",
      "output more",
    ]);
    expect(last().messages.slice(1)).toEqual([{ ack: 9 }, { ack: 4 }]);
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
    last().json({ gone: "lost" });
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
    await vi.runAllTimersAsync();
    expect(last().messages).toHaveLength(1); // none acknowledged yet
    shownAt[0]?.();
    await vi.runAllTimersAsync();
    expect(last().messages.slice(1)).toEqual([{ ack: 3 }]);
    shownAt[1]?.();
    await vi.runAllTimersAsync();
    expect(last().messages.slice(1)).toEqual([{ ack: 3 }, { ack: 3 }]);
  });
});

const LONG = 60_000;
