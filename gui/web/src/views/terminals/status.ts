import {
  type LucideIcon,
  SquareCheck,
  SquareChevronRight,
  SquareChevronsRight,
  SquareDashed,
  SquareExclamationPoint,
  SquareX,
} from "lucide-react";
import type { Schemas } from "../../api/client";
import type { Choice } from "../../components/list/filters";
import type { Tone } from "../../components/list/List";

type Terminal = Schemas["TerminalJson"];

/** What a Terminal does, as its row shows it: by its State, and its program for an open one. */
export type Status = "prompt" | "running" | "ended" | "failed" | "signalled" | "lost";

// The shells a Terminal may run; an open shell Terminal running another program runs that.
const SHELLS = new Set(["bash", "zsh", "fish", "sh", "dash", "ksh", "mksh", "tcsh", "csh", "nu"]);

export function statusOf(terminal: Terminal): Status {
  if (terminal.status === "lost") return "lost";
  if (terminal.status === "ended") {
    if (terminal.exit_status === 0) return "ended";
    return terminal.exit_status === null ? "signalled" : "failed";
  }
  return terminal.command === null && SHELLS.has(terminal.program) ? "prompt" : "running";
}

/** The icon of a status. */
export const STATUS_ICONS: Record<Status, LucideIcon> = {
  prompt: SquareChevronRight,
  running: SquareChevronsRight,
  ended: SquareCheck,
  failed: SquareX,
  signalled: SquareExclamationPoint,
  lost: SquareDashed,
};

/** What the status filter offers. */
export const STATUSES: Choice[] = [
  { value: "prompt", label: "at its prompt" },
  { value: "running", label: "a program runs" },
  { value: "ended", label: "ended" },
  { value: "failed", label: "ended with another status" },
  { value: "signalled", label: "ended by a signal" },
  { value: "lost", label: "lost" },
];

/** What a Terminal's status says: `at its prompt`, `vim runs`, `ended with status 3`, `lost`. */
export function statusText(terminal: Terminal): string {
  switch (statusOf(terminal)) {
    case "prompt":
      return "at its prompt";
    case "running":
      return `${terminal.program} runs`;
    case "ended":
      return "ended";
    case "failed":
      return `ended with status ${terminal.exit_status}`;
    case "signalled":
      return terminal.exit_signal === null
        ? "ended by a signal"
        : `ended by signal ${terminal.exit_signal}`;
    case "lost":
      return terminal.lost_because === "reboot" ? "lost, as the machine restarted" : "lost";
  }
}

/** Ended and lost rows are dimmed. */
export function toneOf(terminal: Terminal): Tone | undefined {
  return terminal.status === "open" ? undefined : "muted";
}

/** The most recently active first. */
export function byActivity(terminals: readonly Terminal[]): Terminal[] {
  return [...terminals].sort((a, b) => Date.parse(b.active_at) - Date.parse(a.active_at));
}

/** How long a Terminal may take to close before what closed it offers to kill it instead. */
export const KILL_AFTER = 5_000;
