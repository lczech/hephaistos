// A stand-in for the WebSocket of a Terminal's stream, which sends binary messages too.

/** A stand-in for a WebSocket that the tests feed and drop by hand, binary messages too. */
export class FakeStreamSocket {
  static opened: FakeStreamSocket[] = [];
  readonly sent: (string | Uint8Array)[] = [];
  readonly url: string; // as given, e.g. relative to the page
  binaryType: BinaryType = "blob";
  closed = false;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: URL | string) {
    this.url = String(url);
    FakeStreamSocket.opened.push(this);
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

  /** A Screen of `size`, its bytes in the binary messages `parts`. */
  screen(size: { columns: number; rows: number; history_limit: number }, ...parts: string[]): void {
    const length = new TextEncoder().encode(parts.join("")).length;
    this.json({ screen: size, length });
    for (const part of parts) this.bytes(part);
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
