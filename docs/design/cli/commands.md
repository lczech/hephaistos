# Commands

The CLI's commands, how they address entities, and what they print ([ADR 003](../../decisions/003-core.md)).

## Commands

```
hephaistos setup
hephaistos machine list | show
hephaistos repo list | show <name> | register <name> | rename <name> <new name>
                | unregister <name> [--clones] [--yes]
hephaistos clone register [path] [--repo <name>] [--import-history]
hephaistos clone list [--repo <name>] [--refresh] | show [--refresh] | unregister
                 | move <old> <new> [--nested]
hephaistos worktree list [--repo <name>] [--refresh] | show [path|name] [--refresh]
hephaistos terminal create [-n <name>] [-d <dir>] [--detached] [[--] <command>…] | attach <name>
                    | list | show <name> | rename <name> <new name> | close <name> | kill <name>
hephaistos event list [--kind <kind>] [--priority <min>] [--machine <name>] [--since <when>]
                     [--repo <name>] [--clone <path>] [--worktree <path|name>] [--reverse]
                     | show <id> | kinds
hephaistos observe [clones] [--clone <path>]…
hephaistos scan [dir] [--depth <n>] [-v] [--yes] [--import-history]
hephaistos files list [dir] [--fields size,modified,git] [--json]
                 | search <text> [dir] [--case] [--word] [--regex] [--no-hidden] [--ignored] [--json]
                 | paths [dir] [--no-hidden] [--ignored] [--json]
hephaistos db tables | dump <table> [-c <column>]… [--offset <n>] [--reverse] [--table|--blocks]
                                        [--short-ids]
hephaistos log show [--since <when>] [--until <when>] [--level <min>] [--process cli|daemon]
                    [--pid <pid>] [-n <count>] [--reverse] [--follow] [--brief] [--json] [--no-pager]
               | prune [--keep <days>d] [--yes]
hephaistos config show [<key>|<section>|--json] | defaults
hephaistos daemon run | status [--json] | token [--url] [--renew] [--yes]
                  | install [--linger] [--yes] | uninstall [--yes] | start | stop | restart
hephaistos status [--json]
hephaistos [--debug] …
```

`setup`: [setup](../core/setup.md); `daemon`: [Daemon](../daemon/daemon.md) and, for `token`, [Server](../daemon/server.md#token); `status`: [Status](../daemon/status.md).
Common options have one-letter short forms, e.g. `-r`, `-k` and `-n`.
Heavy imports happen only inside commands, to keep startup fast, e.g. for shell completion.

## Addressing

Entities are addressed by name.
Checkouts are addressed by path, `.` by default; that means the innermost Checkout containing the path, as git finds it.
Entities without a name are addressed by a short ID, the end of their UUID.
A path in a repository of its own inside a Checkout, nested or a submodule, is refused; git tells which repository a path is in.
Worktrees can also be addressed by name, asking which one if several Clones have one of that name.
`clone` commands accept a path in one of the Clone's Worktrees, except `clone unregister`.
A name, a command or text to search for that is not UTF-8 is refused as a usage error, naming the parameter (`utf8_only` in `cli/output.py`), as no name stored is otherwise; a path that is not is refused where it is used.

## Output

Output is plain aligned text.
`--json` on `list` and `show` prints the same JSON as the Server's API.
Times in lists are recent (`time_format = "auto"`): relative for the last 30 days (`now`, `3m`, `2h`, `5d`), then the day, which says more then (`2026-09-05`); full in `show` (`2026-10-05 14:03:21`); ISO 8601 in JSON.
`--time-format auto|relative|recent|short|full` and the setting `time_format` override this, in the GUI too.
`relative` goes on in months and years (`4mo`, `6y`); `short` is `14:03` today, `10-05 14:03` this year, and `2025-10-05` before.
Names and paths show control characters escaped, e.g. a newline as `\n`, so that each stays on its line; JSON keeps them as they are.

## Asking

Asking happens between a read and a write session, so no write transaction waits for input.

## clone

`clone register` registers a Clone in the Repository it matches, by root commits and remotes.
Else it registers it in a Repository without Clones of the suggested name, as `scan` does, else in a new one of that name ([names](../core/data.md#names)).
`--repo` names the Repository; a missing one is created.
Each case asks when run interactively; otherwise `--yes` takes it.
Matching several Repositories, it asks which when run interactively, and requires `--repo` otherwise.
A name taken by an unrelated Repository, or no name suggested, requires `--repo`.
It refuses:
- a Clone that shares no root commit with the Repository's other Clones; such Repositories do not count as matches either;
- a path inside a Worktree; the message names its Clone;
- a submodule; its superproject is the Clone.
- a path that is not UTF-8, which the database cannot hold as text; `scan` skips such a Clone, saying so.

`clone unregister` says when it leaves a Repository without Clones.

`clone move` records a move already made on disk; the Clone keeps its ID and history.
The old path must no longer be a repository, and the new one must share the Clone's history.
It refuses while links to its Worktrees are broken, as an observation would take them as removed; it prints the `git worktree repair` command.
With `--nested`, Clones inside it move along, all or nothing; without it, their commands are printed.

## repo

`repo unregister` refuses while the Repository has Clones.
`--clones` also unregisters them, on every Machine, after asking.
Files stay untouched.

## terminal

`terminal create` starts a shell in a directory, the current one by default, or the command after its options; `--` marks where that starts.
Without `-n`, its name is the directory name, numbered: `proj-1`, `proj-2`.
Run interactively, it then attaches to the Terminal, unless `--detached`; otherwise it prints how to attach later.
It says what it was given (`Created terminal build in ~/proj, with command: make test`), not that it runs: a command may end any moment, e.g. a typo, and then stays, ended, showing its message.
Detached, it adds how one ended already ended, and how to see its last screen; attached, that screen shows.
A shell that closed already is refused, with what to check: `terminal api closed: its shell, /bin/false, exited; check SHELL, or the profile of that shell`.
`terminal attach` becomes `tmux attach-session` to the Terminal: plain tmux, with its status bar and keys, so Ctrl+B d detaches, and leaves the Terminal running.
It runs only interactively, input and output both a tty, and not at a tty that the Terminal shows, e.g. inside it ([terminals](../core/terminals.md#actions)).
It logs its end before it becomes tmux.
Attaching to a lost Terminal restores it first ([terminals](../core/terminals.md#actions)).
Attaching to an ended one shows its last screen, with a line on how and when it ended; Ctrl+D closes it then, as `close` does, and Ctrl+B d leaves it ended.
Once that screen is gone too, e.g. after a reboot, attaching says so, and how to remove it.
`list` and `show` observe the Terminals of this Machine first, as they change between the passes of the Watcher, e.g. by `exit`.
The repository of a Terminal is that of the innermost Checkout containing the directory it started in.
`list` and `show` give the status of an ended one with how it ended, in the words of the line in it: `ended (finished)` for status 0, `ended (status 1)`, `ended (signal 15, SIGTERM)`, and `ended (status 1, screen gone)` once its last screen was lost; of a lost one, with why: `lost (machine restarted)`, `lost (tmux server exited)`.
Where tmux cannot be asked, `list` and `show` show the Terminals as stored, with a warning that says when they were last observed, and why tmux could not be asked, with what to do: `warning: showing terminals as last observed at 2026-11-16 18:44:25: tmux is not installed (…); install tmux 3.2a or later, or set terminals.tmux.path to one`; the other commands fail with that reason.
One Terminal that cannot be observed, e.g. as systemd does not answer about its scope, shows as it was, with a warning that says why, and nothing to do, as it was only listed: `warning: cannot list the processes left in terminal api: systemctl --user cannot connect to the user manager`.
`show` gives when it ended (`ended`), and when its session was found gone (`noticed`); for one whose session is gone, what to do (`next`): `attach` restores a lost one, `close` removes it.
`close` closes a Terminal as a terminal emulator closes a tab: what runs in it gets SIGHUP (`Closed terminal api`).
Run interactively, input and output both a tty, it closes an open one only at its prompt, as the Core finds it right then, and otherwise asks: `'vim' is running in api (lucas@laptop:~/api). Close it? [y/N]`, or `cannot determine which program runs in api. Close it? [y/N]`; once confirmed, it closes the Terminal it asked about, by its ID, also if renamed meanwhile.
From a script, it closes without asking; so it does in the Terminal it closes, by `HEPHAISTOS_TERMINAL`, as it is itself what runs there then.
What ignores SIGHUP runs on: `close` waits up to `terminals.kill_after_seconds` (5) for it to end, then says what is still running and how to end it: ``Closed terminal api; 'python3' is still running in it; `hephaistos terminal kill api` kills it``.
The Terminal stays, closing, until nothing of it is left: `list` shows it as `closing ('python3' is still running)`, `show` with when its session closed and the command that kills it.
`kill` is for one that does not close: what runs in it gets SIGKILL first, which none can ignore (`Killed terminal api`); so does what is left of one closing.
What it cannot kill, e.g. a process of root in its scope, it names, and fails: `terminal api is closing, and 'python3' is still running in it, which could not be killed`.
Where the systemd user manager does not answer, as in some `sudo` or container shells, either fails at once for a Terminal of this boot that ran in a scope, and so does `attach` for one lost, saying where to do it instead, which the Core does not know: `terminal api runs in a systemd scope, and systemctl --user cannot connect to the user manager, as in some sudo or container shells; close it from the GUI, or from a login shell` ([actions](../core/terminals.md#actions)).
Where it did not answer within 5 s, e.g. under heavy load, either says to try again: `… and systemctl --user timed out after 5 s; try again`.
Either closes an ended one, its last screen with it (`Closed ended terminal build`), and removes what is left of one whose session is gone (`Removed lost terminal api`, `Removed ended terminal build`); but `kill` of a lost one kills only what is left of it, and it stays lost, to be restored (``Killed the processes left in lost terminal api; `hephaistos terminal attach api` restores it``, or ``No processes were left in lost terminal api to kill; …``).
Of one whose session went with its tmux server, processes may be left, e.g. a program that ignored SIGHUP: `list` shows it as `lost (tmux server exited; 'python3' is still running)`, and `show` says that `kill` kills what is still running in it, then `attach` restores it; `close` leaves it closing (``Closed lost terminal api; 'python3' is still running in it; `hephaistos terminal kill api` kills it``).
So it is for one that closed by itself, e.g. its shell exited while a job it started with `nohup` runs on, or its session was killed by hand: `ended (session closed; 'python3' is still running)`, or `ended (status 2, session closed; …)` for one ended before.
A name that an ended, closing or lost Terminal holds stays taken until then, and the message says so: ``run `hephaistos terminal close build` to close it``, ``run `hephaistos terminal kill api` to kill it``.
Attaching to a closing one is refused, as nothing of it is left to show.
How Terminals work: [terminals](../core/terminals.md).

## scan

`scan` registers the clones under a directory, `scan.depth` levels deep (3 by default), in one transaction.
It shows the plan first and asks once.
Each clone joins the Repository it matches, else a Repository without Clones by name, else a new one.
Clones found together match each other too.
A new Repository is named after the first of its clones' remotes that is not a local path, else as `clone register` suggests.
A Worktree brings its Clone, wherever that is; a Worktree not observed yet has its Clone observed.
`scan` stops at clones without searching inside them, and skips hidden directories.
It follows symlinks, preferring real paths.
It refuses to start inside a Clone or at a submodule.
A clone that may be a missing Clone, moved, is skipped, with the commands for either case.
Nothing is guessed.
A clone matching several Repositories, or whose new Repository's name is taken, is skipped with the `clone register` command to register it by hand.

## files

`files list` lists what a directory holds, by name, as the GUI's Explorer asks for it: one directory, not what is below its directories.
It lists any directory this user may, not only Checkouts, hidden entries too.
Names and kinds come with the listing; `--fields` asks for more, as each costs more: `size` and `modified` a `stat` each, and a directory's size, its number of entries, a listing of it; `git` one `git status` of the directory, inside a working tree.
git's letters are shown as `git status --short` shows them, staged then not: `M` modified, `A` added, `R` renamed, `U` unmerged, `??` untracked, `!!` ignored; `*` marks directories with changes below them.
Inside a directory git reports as a whole, untracked or ignored, as `build/`, every entry has its letters, as git would give each.
The JSON has both letters (`index`, `working_tree`) and the one a GUI shows (`status`): unmerged, else the working tree's, else the index's, as VS Code chooses.
A path git reports twice, staged as deleted and untracked again (after `git rm --cached`), has the staged letters; where `git status` fails, e.g. as too slow, the entries come without letters.
It lists the first `files.max_entries` entries by name and counts the rest.

`files search` finds files and directories below a directory by name, as the Explorer's find row does, one path below the directory per line, a directory's ending in `/`.
It matches what is typed within names, case ignored; with a `/` in it, within paths below the directory.
`--case` matches case, `--word` whole words, `--regex` takes it as a regular expression.
These are Python's, unlike the GUI's, which are JavaScript's made to know words in any script: Python's `\w` leaves out combining marks (`é` written as `e` and an accent) and connectors other than `_`.
`files paths` lists every path it looks through, unmatched.
Hidden ones come too, as `files list` and the Explorer show them, unless `--no-hidden`; inside working trees, git lists them, leaving out what it ignores unless `--ignored`, then a walk does.
Neither goes into `.git` directories below the directory, nor follows symlinks.
It stops at `files.max_paths` paths, or after `files.search_seconds`, saying so.

## event

`event list` shows the newest 20 (`--limit`), oldest first like `log show`; `--reverse` shows newest first.
Each comes with a summary of its payload.
`--repo` includes Events about its Clones and their Worktrees, and `--clone` those about its Worktrees.
`--kind` takes a kind, its leading parts (`clone`), or a glob (`'*.unregistered'`).
`--kind`, `--machine` and `--repo` repeat, for any of several.
`--since` takes a duration (`2h`) or a date.
`event kinds` lists the kinds this version records, with their priorities.

## log

`log show` shows the newest 50 records, oldest first, so the newest end next to the prompt, as in `journalctl`; `--reverse` shows newest first.
Times are local.
Tracebacks show below their record; `--brief` shows only their last line.
Extra fields show as `key=value`.
`--json` prints each record as stored, with its position: where its line starts, e.g. `2026-10-14:18734` for day file and byte.
A position stays the same while its file is only appended to.
`--follow` then waits for new records.
`log show` skips lines that are not records, such as one whose time has no offset, and says how many.
It pages like git: `$PAGER`, else `less` with `LESS=FRX`.
The log is not an entity, so `show` shows all of it.

`log prune` deletes whole days, older than `--keep` (default `log.retention_days`), after asking.
`log` commands log only what goes wrong, so that showing the log does not add to it.
An unexpected error's message names `log show --pid`.

## config

`config show` shows each setting, where its value comes from, `default`, a file, or a variable, and the value, last, so that only a long one, e.g. a palette, runs long.
Then it shows each source in the order it applies: files by full path, as read, broken or not found.
It also shows files for other hostnames, as not used here, and unknown `HEPHAISTOS_*` variables, each with the variable of the closest setting.
Ours that are not settings are known: `HEPHAISTOS_HOME`; `HEPHAISTOS_TERMINAL`, which a Terminal sets for its programs; and what `desktop open` tells the Desktop, which what it starts inherits, e.g. `hephaistos` for a link: `HEPHAISTOS_EXECUTABLE`, `HEPHAISTOS_DESKTOP_USER_DATA_DIR`, `HEPHAISTOS_TOKEN_FILE`, and `HEPHAISTOS_DESKTOP_LABEL`, which `scripts/worktree_gui.sh` sets.
Given a section, it shows that section's settings; given one setting, just its value.
A broken file or variable is left out and its error shown, and the command fails.
`config defaults` prints the shipped `defaults.toml`.

`--json` gives all of it, each setting also with:
- its type: `bool`, `int`, `float` or `text`;
- its description: the comment lines directly above it in `defaults.toml`;
- the value the process applies, which differs in the Daemon after an edit until it restarts.

Scripts take one value.

## db

`db` shows tables as stored, the newest rows, oldest first like `log show`.
`--reverse` shows newest first; `--offset` counts from the newest.
It also shows an outdated database, with a warning, and tables this version does not know.
Columns are decoded as their table's module declares ([data](../core/data.md#tables)).
Columns of unknown or outdated tables are decoded by name where all tables agree, else shown as stored.
All columns show one line per value; chosen columns (`-c`) show one line per row.
`--json` gives each column's name and type: `id`, `clock`, `time`, `json`, `hex` or `plain`, from its decoder, as its values are text there.
It puts warnings, e.g. an outdated schema, next to the rows; `--offset` pages.
