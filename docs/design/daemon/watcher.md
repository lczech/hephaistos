# Watcher

How the Watcher runs the Core's observation in passes ([ADR 002](../../decisions/002-technology-stack.md)).
What a pass does: [observation](../core/observation.md).

## Passes

A **pass** is one run of the observation of this Machine ([observation](../core/observation.md)): the Clones, then the Terminals, recorded as one, with how it went and its problems (`daemon.json`); the Daemon in one-shot mode runs a single pass.
The Watcher passes at start, then `watcher.interval` seconds (60) after each pass ends, and when the Server asks (`POST /api/observe`).
With interval 0, it passes only when asked.
Passes never overlap.
A request waits for a pass that starts after it arrives, so that the pass sees what the user just did.
Requests arriving during a pass share the next one.
Each pass observes the Clones, then the Terminals; one logs how many of each.

## The worker

Passes run in a worker process, so that git never competes with interactive work and the Daemon's other parts keep their priority.
The worker lowers its own CPU and I/O priority once, before starting threads, so its threads and git inherit it: nice 19, and `ionice -c2 -n7`.
It does not use the idle I/O class, which could starve a pass that a GUI waits for.
The worker leads its own process group, so Ctrl+C in a Terminal emulator does not reach it.
Each git it runs is in a process group of its own ([observation](../core/observation.md#clones)), which a signal to the group of the worker misses.
So the worker, sent SIGTERM, stops its gits as a timeout stops one, asked first, killed 5 s later if still running, and then ends; the Daemon kills it if it still runs 7 s after the signal, which leaves it 1 s to see its gits end once killed, and 1 s more.
More SIGTERMs change nothing, as systemd sends one to every process of the unit, the worker too; one may run the handler again within itself, between any two of its steps, so the handler marks the first without a lock.
At SIGINT, which the Daemon sends at its second signal, the worker kills its gits and ends at once.
Linux gives a signal sent to the worker to any of its threads, and Python runs its handler in the main thread, which a signal caught by another thread does not wake from a wait, e.g. for a lock.
The passes therefore run in a thread of their own, and the main thread waits only on file descriptors: for that thread to end, and on the wakeup fd of Python, to which each signal writes, whichever thread catches it; so it runs each handler at once.
The handler of SIGTERM stops the gits in a thread, so that the main thread goes on running handlers, and that thread raises SIGTERM again once they ended, whose handler then ends the worker.
A worker killed outright (SIGKILL) stops nothing: on Linux, systemd ends its gits with the cgroup of the Daemon as the Daemon stops; on macOS, launchd does not, as each git leads a group of its own, and they run until they end by themselves.
The Daemon reads each reply of the worker in a thread, as a reply may come in parts, e.g. one with a long traceback, which a read on the event loop would wait for whole.
Stopping the worker waits for that read, which ends with the worker, before it closes the pipe, so that the read cannot reach a file that takes its descriptor.
A dead worker is replaced.

## Failures

A failed pass is logged, and the next one runs on schedule.
A pass that cannot observe one part, e.g. Terminals with tmux not answering, or the Clones, observes the other, and records the problem with the pass: `daemon status`, the status bar and the Status View show it until a pass without it ([Terminals](../core/terminals.md#observing)); a pass that can observe neither fails, as for the Clones, and why the Terminals could not be observed is logged too, with its traceback if unexpected.
One Terminal that cannot be observed is a problem of the pass too, and keeps its row as it was.
A busy database is retried 3 times, after 1, 2 and 4 s, for Clones and for Terminals apart, so that Terminals retried do not observe the Clones again; Clones or Terminals that fail even so are a problem of the pass.
