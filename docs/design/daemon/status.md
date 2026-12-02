# Status

How the setup of this Machine is checked, and what `hephaistos status` and `/api/status` of the Server show: the checks, what runs, where the files are, and the recent warnings and errors in the log.
The GUI shows the same in its Status View ([views](../gui/views.md#status)).

## Checks

A check finds one thing ok, a problem, or a note.
A problem stops or degrades a feature until the user changes something: installs, upgrades, reinstalls or changes a setting; it says what to do.
A note is a choice that is fine, e.g. no systemd on a cluster, or the Daemon run by `hephaistos daemon run` rather than systemd.
What goes wrong for a while, e.g. a failed pass or a lost connection, is not a check: the status of the Daemon shows it ([Daemon](daemon.md#status)).

The checks, in `daemon/checks.py`, each part adding its own:
- git: found on the PATH, at least 2.31: before, `worktree list` gives no lock reasons, and reflogs word rebases and new worktrees otherwise; `scripts/test_git_versions.sh` tests that one too.
- tmux: at least 3.2a, as Terminals need it; a problem without it even on a Machine without Terminals, so that it shows before the first one is made ([Terminals](../core/terminals.md#versions)).
  A version tmux does not name, e.g. `master`, counts as new enough.
- SQLite: that of Python, at least 3.37.
- systemd: its version; a note without user services.
- The unit, with systemd: a note if not installed or disabled; a problem if a unit not written by hephaistos is in the way, as one that is not UTF-8 is not, its program is gone, or, asked from a shell, its environment differs from that of this shell.
  So is systemd failing to say how the unit is, after it answered, e.g. stuck under load: the Daemon still starts, and `daemon status` shows its unit as unknown.
  A Daemon does not compare its own: it is the one the unit runs, or another on purpose, e.g. a scratch one.
- Linger, with the unit enabled: a note if off, as the Daemon then stops at logout; fine where someone is logged in while it should run, as on a laptop, not on an always-on Machine.
- ionice: a note if missing, as passes then run at normal I/O priority.

The checks run in the process that asks, as the PATH may differ: in the Daemon for the GUI, in the shell for the CLI.
They cost a few `--version` calls and systemd queries, so nothing runs them on a timer.
The Daemon runs them at its start, and each time a client asks `/api/status`.
It records them in `daemon.json`, with the time, and logs those that changed: problems as warnings, the others as info.
`/api/daemon` gives the recorded ones, for the status bar, so that it does not run them.

## About

What runs, and on what, for reporting an issue:
- the version of hephaistos, with its commit from a checkout, e.g. `0.1.0 (bfc66f6-dirty)`;
- the API version and the database schema;
- the versions of Python, SQLite, git, tmux and systemd;
- the OS, the kernel, the desktop, the locale and the time zone.

A Daemon under systemd starts before any desktop, so it takes the desktop and locale from the systemd user environment where its own lacks them.
The time zone comes from `TZ`, else from where `/etc/localtime` links to.
It leaves out what identifies the user: paths, the name of the Machine, settings.

## Paths

Where hephaistos keeps its files ([setup](../core/setup.md#files)), as the process that answers sees them: the code, the config, data and log directories, and the user data directory of the Desktop.
Each says whether it exists.
The code is the checkout hephaistos runs from, or else its installed package.
Data, logs and the user data directory of the Desktop come with their sizes; that of the logs counts the log files alone, not the files of the Daemon beside them.
Measuring walks the user data directory of the Desktop, thousands of files, in tens of ms; so only `/api/status` measures, and `/api/machines` gives the same paths without sizes.
The Daemon records its own as it starts, in `daemon.json`, and `/api/daemon` gives them, as it does its checks.
Paths are not in About: they name the user.

## Log

The warnings and errors of the last 24 hours in the log are counted, errors including critical ones, from both kinds of process.

## The command

`hephaistos status` prints its own checks, under "Setup, checked in this shell".
While the Daemon runs, the problems and notes it recorded that the checks in the shell lack follow, under "Setup, checked by the daemon" and the time it ran them, e.g. git missing from its PATH.
Then come About, the paths, the lines of `daemon status`, and the counts of the log, naming the `log show` that lists them: the order of the Status View.
The paths come with their sizes, but not with what each holds, which the Status View says.
The paths of the running Daemon follow those of the shell where they differ, under "Paths of the daemon", e.g. its code in another checkout; whether each exists is checked then, not taken from its start.
`--json` gives what `/api/status` gives: the checks, About, the paths, the counts of the log, and `daemon status --json`.
It runs on the default settings if the config is broken, to look into that.
It exits with 0 whatever the checks find, as a report; `daemon status` exits by whether the Daemon runs.
