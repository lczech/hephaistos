// A short notice of what was just done, e.g. a path copied, shown in the status bar for a while.

import { createAtom } from "@tanstack/react-store";
import { errorMessage } from "./text";

export const NOTICE_TIME = 3000; // how long a notice shows, in milliseconds

/** The notice shown, if any. */
export const noticeAtom = createAtom<string | null>(null);

let clearing: ReturnType<typeof setTimeout> | undefined;

/** Shows `text` in the status bar for a while, instead of the one before. */
export function notify(text: string): void {
  noticeAtom.set(text);
  clearTimeout(clearing);
  clearing = setTimeout(() => noticeAtom.set(null), NOTICE_TIME);
}

/** Writes `text` to the clipboard: nothing if it did, else why it could not. */
export async function writeClipboard(text: string): Promise<string | null> {
  // Undefined outside a secure context, e.g. a page served over plain HTTP but not localhost.
  if (navigator.clipboard === undefined) return "this page has no clipboard";
  try {
    await navigator.clipboard.writeText(text);
    return null;
  } catch (error) {
    return errorMessage(error);
  }
}

/** Copies `text` to the clipboard, saying so, or that it could not. */
export async function copyText(text: string, what: string): Promise<void> {
  const failed = await writeClipboard(text);
  notify(failed === null ? `Copied ${what}` : `Could not copy ${what}`);
}
