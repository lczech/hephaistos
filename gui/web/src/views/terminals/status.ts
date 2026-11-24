import {
  type LucideIcon,
  SquareCheck,
  SquareChevronRight,
  SquareChevronsRight,
  SquareDashed,
  SquareDot,
  SquareExclamationPoint,
  SquareX,
} from "lucide-react";
import type { Schemas } from "../../api/client";
import type { Choice } from "../../components/list/filters";
import type { Tone } from "../../components/list/List";
import { escaped, listText } from "../../text";

type Terminal = Schemas["TerminalJson"];

/** What a Terminal does, as its row shows it: by its State, and for an open one, whether the
 * Core found it at its prompt. */
export type Status = "prompt" | "running" | "closing" | "ended" | "failed" | "signalled" | "lost";

export function statusOf(terminal: Terminal): Status {
  if (terminal.status === "lost") return "lost";
  if (terminal.status === "closing") return "closing";
  if (terminal.status === "ended") {
    if (terminal.exit_status === 0) return "ended";
    return terminal.exit_status === null ? "signalled" : "failed";
  }
  return terminal.at_prompt ? "prompt" : "running";
}

/** The icon of a status. */
export const STATUS_ICONS: Record<Status, LucideIcon> = {
  prompt: SquareChevronRight,
  running: SquareChevronsRight,
  closing: SquareDot, // what is left in it
  ended: SquareCheck,
  failed: SquareX,
  signalled: SquareExclamationPoint,
  lost: SquareDashed,
};

/** What the status filter offers. */
export const STATUSES: Choice[] = [
  { value: "prompt", label: "at its prompt" },
  { value: "running", label: "a program is running" },
  { value: "closing", label: "closing" },
  { value: "ended", label: "ended" },
  { value: "failed", label: "ended with another status" },
  { value: "signalled", label: "ended by a signal" },
  { value: "lost", label: "lost" },
];

/** What still runs of a Terminal, as the Core says it (`still_running_text` in
 * src/hephaistos/core/state/terminals.py), its names escaped as there: `python3 is still
 * running`, `a and b are …`. */
export function stillRunningText(programs: readonly string[]): string {
  const named = programs.length > 0 ? programs.map(escaped) : ["a program"];
  return `${listText(named)} ${named.length === 1 ? "is" : "are"} still running`;
}

/** Whether Kill is offered for a Terminal: programs of it still running, as the Core names
 * them, which it decides: in one closing, once it gave them `terminals.kill_after_seconds` to
 * end; of one whose session went with its tmux server, e.g. lost, at once, as nothing ends them. */
export function killable(terminal: Terminal): boolean {
  return terminal.still_running.length > 0;
}

/** What is left of a Terminal that Kill is offered for, and since when: `python3 is still
 * running after closing`, `… after its tmux server ended`. */
export function leftText(terminal: Terminal): string {
  const since = terminal.status === "closing" ? "closing" : "its tmux server ended";
  return `${stillRunningText(terminal.still_running)} after ${since}`;
}

/** What a closing Terminal says: `closing…`, then what is still running, once Kill is offered. */
export function closingText(terminal: Terminal): string {
  return killable(terminal) ? stillRunningText(terminal.still_running) : "closing…";
}

/** What a Terminal's status says: `at its prompt`, `vim is running`, `closing…`, `python3 is
 * still running`, `ended with status 3`, `lost`; and of one whose session went with its tmux
 * server, what is left of it, as the CLI says it: `lost; python3 is still running`. */
export function statusText(terminal: Terminal): string {
  const status = statusOf(terminal);
  if (status === "closing") return closingText(terminal);
  const own = ownText(terminal, status);
  return killable(terminal) ? `${own}; ${stillRunningText(terminal.still_running)}` : own;
}

function ownText(terminal: Terminal, status: Exclude<Status, "closing">): string {
  switch (status) {
    case "prompt":
      return "at its prompt";
    case "running":
      return `${terminal.program} is running`;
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

/** Ended, lost and closing rows are dimmed; one that may be killed is a warning. */
export function toneOf(terminal: Terminal): Tone | undefined {
  if (killable(terminal)) return "warning";
  return terminal.status === "open" ? undefined : "muted";
}

/** The most recently active first. */
export function byActivity(terminals: readonly Terminal[]): Terminal[] {
  return [...terminals].sort((a, b) => Date.parse(b.active_at) - Date.parse(a.active_at));
}
