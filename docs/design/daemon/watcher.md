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
The worker leads its own process group.
So Ctrl+C in a Terminal emulator does not reach it, and the Daemon stops it with its git in one signal.
A dead worker is replaced.

## Failures

A failed pass is logged, and the next one runs on schedule.
A pass that cannot observe one part, e.g. Terminals with tmux not answering, or the Clones, observes the other, and records the problem with the pass: `daemon status`, the status bar and the Status View show it until a pass without it ([Terminals](../core/terminals.md#observing)); a pass that can observe neither fails, as for the Clones, and why the Terminals could not be observed is logged too, with its traceback if unexpected.
One Terminal that cannot be observed is a problem of the pass too, and keeps its row as it was.
A busy database is retried 3 times, after 1, 2 and 4 s, for Clones and for Terminals apart, so that Terminals retried do not observe the Clones again; Clones or Terminals that fail even so are a problem of the pass.
