# Daemon

How the Daemon runs its parts, and how it is installed and checked ([ADR 002](../../decisions/002-technology-stack.md), [ADR 003](../../decisions/003-core.md)).
Its parts: the [Watcher](watcher.md) and the [Server](server.md); later Sync.
The checks of the setup on this Machine: [Status](status.md).

## Running

`hephaistos daemon run` runs the parts this Machine enables, in the foreground, until SIGINT or SIGTERM.
The Watcher's timer runs unless `watcher.interval` is 0; the Server runs if `server.enabled`.
systemd runs the Daemon this way.
One Daemon runs per Machine: it holds an exclusive `flock` on `daemon.lock` in the state directory, which the kernel releases however it ends.
As it starts, and every 24 h after, it forgets the Terminals gone for `terminals.forget_after_days`, logging which ([terminals](../core/terminals.md#observing)).
The 24 h are of the wall clock, which it looks at every hour, so that time the Machine is suspended counts: asyncio sleeps by the monotonic clock, which stops meanwhile.
It forgets also once the wall clock went back, e.g. set by hand.
They are timed in memory only: a restart forgets as it starts, and times them again from there.
While any Terminal is closing, as processes of it ignored SIGHUP, or one whose session went otherwise, with its server or by itself, has programs left, it looks at what is left of each every second (`daemon/closing.py`), so that a program that ends after 3 s or 3 min ends its Terminal within about a second ([terminals](../core/terminals.md#closing-and-killing)).
It looks as it starts, after each pass of the Watcher, when its Server closes or kills a Terminal, and when live connections find the database changed ([live](server.md#live)), and does nothing while none closes.
A look that fails, e.g. as the database is busy, says nothing of what closes, and one that cannot tell what is left of some, e.g. as systemd does not answer about their scope, says nothing of those, after it wrote what it found of the others: it looks again each second until one succeeds, logging the failure once for as long as it lasts, and once more when it passes.
The looks share a Keeper, which asks systemd once whether it has scopes; after a failed look, a new one asks again, so that a systemd that did not answer in time, e.g. under load, holds up nothing once it does.
Each look reads the cgroup of the scope of each, else the environment of the processes of the user, without a listing of tmux, and writes only what changed: one gone, the programs still running once `terminals.kill_after_seconds` passed, or those left of one whose session is gone; so live invalidations tell a GUI of that, and of nothing else.
A Terminal that `terminal close` left closing, the Daemon finds within about a second while a GUI is connected, as its write changes the database, and else at the next pass of the Watcher, up to `watcher.interval` later, as the CLI does not tell it.
A crashed part restarts after 1 s, doubling up to 60 s, and back to 1 s once it ran for 10 minutes.
A Daemon that cannot start exits with 78 (`EX_CONFIG`), which its systemd unit does not restart.
That is the case with a broken config, nothing to do, no setup, no git, or a Daemon already running.

## Stopping

Stopping is immediate, but for the gits that run then.
A pass cut short loses nothing, as git only reads and SQLite rolls back; requests waiting for it get 503.
The Watcher stops its worker, which stops its gits ([Watcher](watcher.md#the-worker)).
At the same time, the Daemon stops its own gits, those of requests and of commit-graph files, as a timeout stops one ([observation](../core/observation.md#clones)): each process group asked to stop (SIGTERM), killed if it still runs 5 s later; after that, it starts no git.
So a stop takes at most 8 s, however its gits and those of the Daemon behave: 7 s for the worker to end, and 1 s once killed; unless the worker outlives SIGKILL, stuck in a call to a hung filesystem, with a reply being read, whose read the Daemon waits for until it ends ([Watcher](watcher.md#the-worker)).
The commit-graph file is written apart from passes, by git, which either finishes or, asked to stop, leaves the file as it was ([server](server.md)).
The Server then stops as uvicorn does: open requests finish within 3 s, and live connections close with 1012; a request waiting for a git that does not stop when asked is cut off so, before that git is killed.
A second signal exits at once: the Daemon kills its own gits (SIGKILL), and sends the worker SIGINT, on which it kills its gits and ends, without waiting for either.
It logs nothing then, as a log write stalled in another thread, holding the lock of its handler, would hold up the exit: the log ends without `stopped`, and the next start logs that the previous Daemon did not shut down cleanly.

## Its file

`daemon.json` in the state directory tells how the Daemon runs:
- its pid;
- its version, from a checkout with its commit, e.g. `0.1.0 (bfc66f6-dirty)`;
- its start and stop;
- the Watcher's last pass: when, how long, any error, its problems, and what asked for it;
- the Server's address and counts of requests;
- the checks of the setup it ran last, and when ([Status](status.md#checks)).

It is written at most every 2 s, replaced as a whole and never half written.
A start that finds no stop time logs that the previous Daemon did not shut down cleanly.

## Log

- INFO: start (parts, interval, git and its version), stop, and passes that record Events.
- WARNING, or INFO for the others: the problems the checks find, at the start and as they change.
- DEBUG: passes that record none.
- ERROR: failed passes and crashes.

Passes say what asked for them: `trigger` is `watcher` or `api`.

## Installing

`daemon install` writes a systemd user unit, `~/.config/systemd/user/hephaistos.service`, then enables and starts it.
The unit runs the hephaistos instance that installed it, by the path it was run as.
A link such as `~/.local/bin/hephaistos` survives reinstalling the tool.
The unit gets `HEPHAISTOS_HOME` and the XDG directories from the shell.
Settings variables do not reach it, and `install` says so.
Run again, `install` rewrites a changed unit and restarts the Daemon; it leaves alone a unit it did not write.
A unit that runs another hephaistos instance, or names other directories, belongs to another installation, e.g. the real one for a shell with a scratch home.
`install` and `uninstall` show how it differs, and replace or remove it only if the user agrees, or with `--yes`; when not run interactively, they refuse.
`--linger` runs `loginctl enable-linger`, so the Daemon starts at boot and survives logout.
`uninstall` leaves linger as it is.

## Starting and stopping

`start`, `stop` and `restart` go through systemd.
`stop` also ends a Daemon run by hand, sending SIGTERM to the lock's holder.
`start` refuses while one runs.
Without systemd user services, `daemon run` in tmux takes their place.

## Status

`daemon status` shows:
- the unit;
- the Daemon, from the lock and `daemon.json`, and whether systemd runs it: whether the main process of the unit is this Daemon;
- the last pass, and what asked for it, with its error or problems;
- the Watcher's timer: `stalled` if the last pass is more than 3 intervals plus `git.timeout` ago;
- the Server.

It warns of the problems that the checks in this shell find with the systemd unit for the daemon: a unit not written by hephaistos, its program gone, or an environment that differs from that of this shell.
It exits with 0 if the Daemon runs, 3 if not.
`--json` gives what the Server's `/api/daemon` gives.
