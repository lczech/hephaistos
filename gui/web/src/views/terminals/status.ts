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
import { listText, programText } from "../../text";

type Terminal = Schemas["TerminalJson"];

/** What a Terminal does, as its row shows it: by its State, and for an open one, whether the
 * Core found it at its prompt, which users read as idle. One whose ending the Core does not know (`ending_known`), e.g. a
 * shell that exited leaving a job, has nothing that says how it ended: it counts as ended. */
export type Status = "prompt" | "running" | "closing" | "ended" | "failed" | "signalled" | "lost";

export function statusOf(terminal: Terminal): Status {
  if (terminal.status === "lost") return "lost";
  if (terminal.status === "closing") return "closing";
  if (terminal.status === "ended") {
    if (terminal.exit_status === 0 || !terminal.ending_known) return "ended";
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
  { value: "prompt", label: "idle" },
  { value: "running", label: "a program is running" },
  { value: "closing", label: "closing" },
  { value: "ended", label: "ended" },
  { value: "failed", label: "exited with another status" },
  { value: "signalled", label: "killed by a signal" },
  { value: "lost", label: "lost" },
];

/** The names of the signals whose numbers Linux and macOS share, as Python's `signal` gives them,
 * which the Core names too (`ending_text` in src/hephaistos/core/state/terminals.py). */
const SIGNALS: Record<number, string> = {
  1: "SIGHUP",
  2: "SIGINT",
  3: "SIGQUIT",
  4: "SIGILL",
  5: "SIGTRAP",
  6: "SIGABRT",
  8: "SIGFPE",
  9: "SIGKILL",
  11: "SIGSEGV",
  13: "SIGPIPE",
  14: "SIGALRM",
  15: "SIGTERM",
};

/** How a signal ended a program, as the Core says it: `killed by signal 15 (SIGTERM)`, the
 * number alone where the name is not known here, `killed by a signal` where none is given. */
export function signalText(signal: number | null): string {
  if (signal === null) return "killed by a signal";
  const name = SIGNALS[signal];
  return `killed by signal ${signal}${name ? ` (${name})` : ""}`;
}

/** The text that names the programs given as still running, as the Core says it
 * (`still_running_text` in src/hephaistos/core/state/terminals.py), their names quoted and
 * escaped as there: `'python3' is still running`, `'a' and 'b' are …`, and `a program is still
 * running` where none is given. */
export function stillRunningText(programs: readonly string[]): string {
  const named = programs.length > 0 ? programs.map(programText) : ["a program"];
  return `${listText(named)} ${named.length === 1 ? "is" : "are"} still running`;
}

/** Whether Kill is offered for a Terminal: programs of it still running, as the Core names
 * them, which it decides: in one closing, once it gave them `terminals.kill_after_seconds` to
 * end; of one whose session went otherwise, with its tmux server or by itself, e.g. a shell that
 * exited leaving a job, at once, as nothing ends them. */
export function killable(terminal: Terminal): boolean {
  return terminal.still_running.length > 0;
}

/** What is left of a Terminal that Kill is offered for, and since when: `'python3' is still
 * running after closing`, `… after its tmux server ended`, `… after its session closed`. */
export function leftText(terminal: Terminal): string {
  let since = "its tmux server ended";
  if (terminal.status === "closing") since = "closing";
  else if (terminal.lost_because === "closed") since = "its session closed";
  return `${stillRunningText(terminal.still_running)} after ${since}`;
}

/** What a closing Terminal says: `closing…`, then what is still running, once Kill is offered. */
export function closingText(terminal: Terminal): string {
  return killable(terminal) ? stillRunningText(terminal.still_running) : "closing…";
}

/** What a Terminal's status says: `idle`, `'vim' is running`, `closing…`, `'python3' is still
 * running`, `exited with status 3`, `lost`; and of one whose session went otherwise, with its tmux
 * server or by itself, what is left of it, as the CLI says it: `lost; 'python3' is still
 * running`, `ended; 'make' is still running`. */
export function statusText(terminal: Terminal): string {
  const status = statusOf(terminal);
  if (status === "closing") return closingText(terminal);
  const own = ownText(terminal, status);
  return killable(terminal) ? `${own}; ${stillRunningText(terminal.still_running)}` : own;
}

function ownText(terminal: Terminal, status: Exclude<Status, "closing">): string {
  switch (status) {
    case "prompt":
      return "idle";
    case "running":
      return terminal.program
        ? `${programText(terminal.program)} is running`
        : "a program is running";
    case "ended":
      return "ended";
    case "failed":
      return `exited with status ${terminal.exit_status}`;
    case "signalled":
      return signalText(terminal.exit_signal);
    case "lost":
      return terminal.lost_because === "reboot" ? "lost, as the machine restarted" : "lost";
  }
}

/** Ended, lost and closing rows are dimmed; one closing that may be killed, as what hephaistos
 * closed did not end in `terminals.kill_after_seconds`, is a warning. One whose session went
 * otherwise with programs of it left, e.g. a shell that exited leaving a job, is as open ones
 * are: nothing went wrong, and something of it runs. */
export function toneOf(terminal: Terminal): Tone | undefined {
  if (killable(terminal)) return terminal.status === "closing" ? "warning" : undefined;
  return terminal.status === "open" ? undefined : "muted";
}

/** The most recently active first. */
export function byActivity(terminals: readonly Terminal[]): Terminal[] {
  return [...terminals].sort((a, b) => Date.parse(b.active_at) - Date.parse(a.active_at));
}
