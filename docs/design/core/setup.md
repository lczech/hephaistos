# Setup

How a Machine is set up, and where hephaistos keeps its files ([ADR 003](../../decisions/003-core.md)).

## Setting up

`hephaistos setup` is required once per Machine.
Every other command fails until then, except `--help` and `--version`.
Run again, `setup` keeps the database and updates the other parts.
Its core part is one transaction: directories, database, the Machine's record (named after the hostname), and its default Filesystem mounted at `/`.
Its other parts are commands of their own, which it runs after the core part: `daemon install` and, in a graphical session, `desktop install`.
`--no-daemon` and `--no-desktop` skip them.
A part that fails, or that the user declines, is skipped, naming its command.
A Machine set up twice, e.g. after deleting its data, gets a new ID; nothing links the two records, but the `os_machine_id` that both store.

## Chassis

A Machine's chassis comes from `hostnamectl chassis`, or from `Chassis:` in `hostnamectl status` before systemd 249.
The setting `machine.chassis` overrides it.
It is stored at setup and updated when the Daemon starts (`machine.changed`).

## Files

Files follow XDG.
Data and logs are in a per-Machine subdirectory, keyed by `/etc/machine-id`, with the hostname as fallback.
So home directories shared by several Machines need no configuration.
- config: `~/.config/hephaistos/`, optional files: `config.toml`, and `config.<hostname>.toml` for one Machine ([settings](settings.md));
- data: `~/.local/share/hephaistos/<machine>/`: the database, and the token of the Server;
- logs: `~/.local/state/hephaistos/<machine>/`, one file per UTC day, e.g. `2026-10-08.jsonl` ([logs](logs.md)), and `desktop.log`; with the files of the running Daemon (`daemon.json`, `daemon.lock`), the config of our tmux server, and the user data directory of the Desktop (`userData` of Electron) in `desktop/`: the storage and caches of Chromium, hundreds of MB.

`hephaistos status` and the Status View show these directories with the code, the checkout hephaistos runs from or else its installed package, and the sizes of data, logs and the user data directory of the Desktop ([status](../daemon/status.md#paths)); `machine show` shows them without sizes.
Until Machines sync, the data directory holds the only copy of the Registry: it is the one to back up, with the config directory unless the dotfiles keep it.
The logs and the user data directory of the Desktop can be lost, at the cost of the history of the log and the saved Layout.

`HEPHAISTOS_HOME`, if set, puts config, data and logs into that one directory instead.
A relative one is made absolute against the current directory once at start, so the systemd unit and the desktop entry get the absolute path.
Tests always set it, and so can experiments.
If the current directory was deleted, e.g. a Worktree removed under a shell still in it, a relative `HEPHAISTOS_HOME`, or a relative path given to a command, stops the run with an error; other commands run as usual.
A `HEPHAISTOS_HOME`, or an XDG directory, whose path is not UTF-8 stops every run at start with an error, as do a checkout or an executable of hephaistos so named when opening the Desktop: the Desktop gets them in its arguments and environment, which Node decodes with `�` for such bytes, naming other files.

Only the user may enter the data and log directories (mode 0700), as home directories on clusters are often open to others.
Each run makes them so, warning once, and refuses directories that belong to another user.
Symlinks are followed, e.g. to data on a local disk.
The config directory is left as the user keeps it.

## Database file

SQLite runs in WAL mode.
On a network filesystem, detected via `statfs`, it uses a rollback journal instead, as WAL needs shared memory between processes on one host.
