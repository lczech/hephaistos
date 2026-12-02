# Terminals

How the Core keeps Terminals alive and observes them ([ADR 002](../../decisions/002-technology-stack.md)).

## The Keeper

The Keeper holds the process of each Terminal and its output while nothing shows it.
The Core uses it through a small interface (`core/terminals/keeper.py`): check that it can run, list its sessions, create, adopt, rename and kill one, find and kill what is left of one closed, and stream one to a terminal emulator, e.g. a Terminal View.
It knows nothing of the database.
tmux is the only Keeper (`core/terminals/tmux.py`).

The snapshot of a session has the ID of its Terminal (none until adopted), its name, where it started, the current directory and program of its foreground process, the process it started, the clients attached, when it was created and last active, how many panes it has, the history limit of its first pane, and how its program ended, if it did.
A listing for an observation also has what runs in it, from the OS: the process group in the foreground of its terminal, whether in each pane the process started there is in the foreground, and else the program of the first pane that is not; other callers, e.g. one looking up a session by name, go without, as that takes a `ps`.

## tmux

Each Terminal is one tmux session with one pane.
Its ID is a session option, `@hephaistos_id`, set by the same command list that creates the session, so no one sees it without one.
The programs in each Terminal find its ID in `HEPHAISTOS_TERMINAL`.
It is a hint, never proof that a process runs in that Terminal: it spreads beyond it, e.g. into a tmux of the user whose server started inside it, and from there into every later session of that server.
What runs in a Terminal is told by state, e.g. by its tty or processes; what is left of one closed, where it has no scope, by that hint ([closing](#closing-and-killing)), as what started there carries it.
Our server starts without it, though started in a Terminal, e.g. by `terminal create` there: else it, and the job that reaps, would count as left in that one.
Renaming and killing target a session by the ID tmux gives it (`$3`), found by its name, as tmux may print a name otherwise than it takes it.
tmux reads some arguments specially, so each holding a name, a path or a value is written to be taken literally: one ending in `;` would end the command (`\;`), and a `#` in a name or directory starts a format (`##`), except in a run of them before `[`, which tmux keeps as it is.
tmux refuses a name that is taken, which settles races between creators.
A failed command is told apart by state, never by the message of tmux: whether the server answers on its socket, whether the session is still listed, whether the name is taken ([development](../../development.md#principles)).

### Socket and config

All our tmux commands use a socket of our own, `tmux -L hephaistos`, apart from the tmux of the user.
With `HEPHAISTOS_HOME` set, the socket gets a name unique to that directory, so tests and scratch Daemons never see the real Terminals.
`terminals.tmux.socket` names another; `terminals.tmux.path` names the tmux to run, e.g. one installed without root where the system tmux is older.

Every command passes our config with `-f`, so `~/.tmux.conf` never applies on our socket: a config of the user could change what the GUI shows, e.g. the terminal programs see, or restore sessions of its own by a plugin.
The config is generated from the settings and written to the state directory.
It keeps the defaults of tmux, its status bar and keys included, so that attaching from the CLI is plain tmux, but for Ctrl+D in a dead pane ([ends](#ends)) and the keys that make panes or windows ([one pane](#one-pane)); a client in control mode, as the GUI uses, shows no status bar and runs no key bindings.
On top, only what the server needs:
- `xterm-256color`, with 24-bit colour (`COLORTERM=truecolor`), as in GNOME Terminal: in the GUI, programs write to xterm.js and get its keys, and `ssh` from a Terminal finds the terminfo on any host, unlike that of `tmux-256color`;
  attached from the CLI, tmux draws and sends keys as itself, e.g. Home and End as `\E[1~` and `\E[4~`, not as `xterm-256color` says (`\EOH`, `\EOF`), so a program that takes them from terminfo alone misses them there;
- extended keys (e.g. Shift+Enter) and focus events;
- a short escape time, so Esc does not lag;
- the server staying after its last session, so that no server means it crashed or was killed;
- `history-limit` from `terminals.history_limit`, which a pane takes as it is made, and from tmux 3.7 also once it changes (the manual of tmux before 3.7 says so; a test checks both);
- `update-environment` with the variables of a desktop session, see below;
- `remain-on-exit`, and a hook for panes that end, see below.

It ends with a marker, `@hephaistos_config`, the hash of its text.
Listing the sessions finds a server whose marker differs, e.g. one started by hand or before a settings change, and loads our config into it.

### One pane

A Terminal has one pane, as far as keys go: our config binds the keys of the prefix table that tmux binds to make a pane or a window to a message instead, "one pane per terminal; open another with `hephaistos terminal create` or the GUI", shown for 4 s, as `display-time` of tmux, 750 ms, is too short to read it.
These are `"` and `%`, which split, `c`, which makes a window, and `!`, which breaks a pane out into one; from tmux 3.7, `*`, which makes a pane (`new-pane`); from 3.8, `Tab` and `BTab`, which make a floating pane, and `@`, which joins a floating pane or breaks one out.
A version that binds none of the later ones shows the message for them too, so the config is the same for each.
The keys that only arrange the panes there are, e.g. the layouts (`Space`, `M-1` to `M-7`), swapping and rotating them, stay those of tmux, as do those that kill them.
The prompt of tmux (`:`) and its CLI still split, and so do the items of the default menus (`<`, `>`), which our config leaves as they are.
So does the mouse from tmux 3.8, which turns it on by default: Ctrl and a drag make a floating pane (`new-pane -M`), a click on control range 7 joins a floating pane or breaks one out, and a right click opens menus with splits and new windows; before 3.8, the mouse is off, and its bindings never run.
So a Terminal may still have several panes, which the Keeper copes with: a listing counts them and reads the first.
tmux has no hook that runs before a split, nor an option against one; a hook after it, closing the new pane, would resize the program to half its width and back, which can erase its output, and on tmux 3.8 runs for a split by `-W` once its pane has closed.
A server loaded before with a config without these bindings gets them once its marker differs, as for any change of the config: `source-file` binds each key again.

### Ends

A Terminal ends as a terminal emulator does with a tab, except that a death is never hidden:
- a shell that exits, e.g. by `exit` or Ctrl+D, whatever its status, closes;
- a command, given at creation, that ends stays, showing its last screen and a line on how it ended;
- a program ended by a signal, e.g. by the OOM killer, stays too, in a shell Terminal as in a command one.

The exit status of a shell says nothing: after Ctrl+D, it is that of the last command run.
So tmux keeps every pane that ends (`remain-on-exit`), and the hook `pane-died` closes that of a shell that exited.
A command Terminal is told apart by a pane option, `@hephaistos_command`, set by the command list that creates it, also for one that ends at once; panes made by hand, and those split off by hand, count as shells.
The hook marks the panes it keeps, `@hephaistos_ended`.
tmux runs it once it knows how the program ended, which it may learn only after the pane counts as dead (`pane_dead`, its pty closed), so only a marked pane counts as ended.
How it ended comes from `pane_dead_status`, or `pane_dead_signal` and `pane_dead_time` since tmux 3.3; before, a pane without a status was ended by a signal, which tmux does not name, at a time it does not say.

Ctrl+D closes an ended Terminal, as it closes a shell: a key binding of our config kills a dead pane, and passes Ctrl+D on to any other, e.g. to a program as the end of its input.
Since tmux 3.3, `remain-on-exit-format` gives the line in a dead pane: what ended, how and when, and that Ctrl+D closes it, e.g. "Command exited with status 1 at 2026-11-16 18:03; press Ctrl+D to close it", "Command finished at …", "Shell was killed by signal 9 at …"; the CLI and the GUI name the signal too: "was killed by signal 9 (SIGKILL)".
It is short, as tmux cuts it at the width of the pane, and names a signal by its number, all that tmux gives.
tmux 3.2a shows its own line, "Pane is dead (status 1, …)", without the hint.
tmux draws the line on the bottom row, after scrolling the screen up one line: the rows between the output and the line stay empty, and the top line, e.g. the only line of the message for a typo, moves into the scrollback, unless a larger client pulls it back.
A client in control mode runs no key bindings, so its stream does the same itself ([streaming](#streaming)).

tmux before 3.6, built with utempter as Ubuntu's and Debian's are, sometimes never learns that the process of a pane ended ([tmux 4559](https://github.com/tmux/tmux/issues/4559)): utempter resets the handler of SIGCHLD while the pane closes.
About one exit in five left a pane dead and blank, its hook not run, until another child of the server ended.
So for those versions, our config starts one job in the server, guarded by `@hephaistos_reaping`, which sends it SIGCHLD twice a second, as tmux 3.6 does itself, and ends with it.

### Scopes

systemd stops a unit by killing its whole cgroup, and systemd-oomd kills whole cgroups under memory pressure.
A process stays in the cgroup of the process that forked it, however it detaches.
So where the systemd user manager answers, the tmux server starts in a scope of its own (`systemd-run --user --scope`), and the process of each Terminal in another, `<socket>-terminal-<id>.scope`, named by the socket of the Keeper: `hephaistos-terminal-<id>.scope` for the default home.
From systemd 258, `systemd-run` expands `$VARIABLE` in the command of a scope, as in a unit's `ExecStart=`; from systemd 254, which `systemd-run --version` tells, it gets `--expand-environment=no`, so the command keeps each `$` for its shell.
A tmux built with systemd support, e.g. that of Ubuntu, asks the manager over the D-Bus session bus for a scope for each new pane, `tmux-spawn-*.scope`, which stays, empty, until logout where the program of the pane ends at once.
So the server we start in a scope starts without that bus (`DBUS_SESSION_BUS_ADDRESS` set to a path that does not exist), and makes none; `systemd-run` and `systemctl` reach the manager through its own socket, without the bus.
systemd 255 also keeps a scope of ours, empty, where its Terminal ends while the scope starts, e.g. closed at once; so where a Terminal is created or closed, the Keeper stops each active scope of a Terminal on its socket that holds no process, which none joins again.
The pattern names the socket and an ID in full, `<socket>-terminal-` and a glob of each hex digit of a UUID, so that the Keeper of one home stops no scope of another, also where the name of one socket begins as the other.
It finds them by one `systemctl show` of that pattern, which matches the units systemd holds, as how systemd lays out its cgroups is no API of it: a scope holds none where its `TasksCurrent`, which the pids controller counts, is 0, or where systemd counts none (`[not set]`), as the `cgroup.events` of its `ControlGroup` says (`populated 0`, [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)).
Stopping the Daemon, or an out-of-memory kill of one Terminal, ends no other.
Elsewhere, e.g. on clusters, both start as plain processes.
A user manager that does not answer within 5 s, e.g. under heavy load, is logged as a warning, and the Terminal starts without a scope of its own; so do those that start while it lasts, with no warning of their own.
Each way of failing is logged once for as long as it lasts, and its end once, though each new Keeper asks again, e.g. each second while a Terminal closes in a Daemon that systemd never answers, as over SSH.
A Keeper asks once, and tells the two apart by what systemctl does, not by what it says: where it fails, as it cannot connect to a user manager, none answers here, which lasts; where it does not answer within 5 s, which is our own timeout, that may pass, and the next Keeper asks again.

### Environment

Where systemd answers, the server starts with the environment of the user manager, as a terminal emulator on a desktop does.
Elsewhere it has the environment of the process that starts it.
A new Terminal also gets the variables of its creator that a terminal emulator passes on (`DISPLAY`, `WAYLAND_DISPLAY`, `SSH_AUTH_SOCK`, …), and runs the login shell of the creator unless given a command.
Its session bus is that of its creator, else that of the manager, else none, never the one hidden from the server.
tmux sets `TMUX` and `TMUX_PANE` for each program it starts; each Terminal starts through `env -u`, which removes them, then becomes the program.
So a `tmux` typed in a Terminal reaches the tmux of the user, as from any terminal emulator, and programs see no sign of tmux.
Until these wrappers (`env`, `systemd-run`) become the program, tmux gives one of them as the program of the pane, as it does for a dead pane.
So `create` sets the name of the program it starts, e.g. `bash`, on the pane (`@hephaistos_started`), and the Keeper gives that then; an ended Terminal keeps the program last seen, else that one, else, for a session started by hand, the name of the program of its command.

### Listing

One `list-panes -a` lists all sessions, each as its first pane, counting the others.
tmux prints paths as they are, tabs and newlines included; some builds, e.g. 3.4 on Ubuntu, write other control characters, bytes that are not UTF-8 and `$` as escapes (`\037`, `\b`, `\$`), but a backslash as itself.
So fields are separated by a tab, a Unit Separator and a tab, escaped or not, and each pane ends with a Record Separator.
The escapes in a path count where the path so read exists and the text as printed does not.
tmux runs with `-u`, else without a UTF-8 locale, e.g. in a Daemon, it prints `_` for each character beyond ASCII; its output is decoded as bytes, as text mode would turn a `\r` into a `\n`.
A pane whose fields do not add up is skipped and logged, never misread; so is a session without a name, which tmux 3.8 makes of `new -s '#'`.
Its Terminal still runs, so where its ID reads, as it comes before any name or path, its row stays as it was, e.g. after a `cd` into a directory whose name holds the separator.
So it is for a path whose escapes cannot be told, as it lies in a directory we cannot search.
Without a server, or with one whose socket refuses connections, e.g. left by a crash, there are no sessions.

The process group in the foreground of the terminal of each pane comes from the OS, not from tmux, which gives no format for it: one `ps -o pid=,tpgid= -p <pids>` for every pane of every session, by the process tmux started in it (`pane_pid`), in each listing for an observation and in the check of a close only at its prompt, and in no other.
procps on Linux and the ps of BSD and macOS both give `tpgid`; macOS is not checked yet.
One `ps` takes about 25 ms on a laptop, which reading `/proc/<pid>/stat` for each pane would save, but only on Linux; one way serves every system, so that a check on macOS checks the same code.
`pane_current_command`, the program tmux gives, names the process whose ID is that of the same group: on Linux, tmux finds the group by `tcgetpgrp` on the pty of the pane (`osdep-linux.c`).
`tpgid` is that group for the first pane, as `program` is its program; the name is that of `ps -o tpgid` and of `tcgetpgrp` in POSIX.
A pane split off with a command of its own (`pane_start_command`), e.g. `split-window vim`, runs it as the process tmux started, which is then in the foreground, as a shell at its prompt is: so it counts as running that command; in the first pane, which hephaistos starts with a command, its shell too, the State tells a shell from a command.
A dead pane has no group, as tmux before 3.8 keeps the ID of its process, which another may have by then, and the State keeps no ID for it; neither has a process gone meanwhile, nor any where ps is missing or fails, which is logged once for each way; procps exits with 1, saying nothing, where it finds none of the processes, which is no failure.

### Closing and killing

Closing a Terminal ends its session (`Keeper.kill`), and its processes get SIGHUP, as when a terminal emulator closes a tab.
The session is found by the ID of the Terminal and ended by its own ID in tmux (`$3`), so that a rename by hand meanwhile changes nothing.
tmux removes the session at once, also while a process ignores SIGHUP; that one runs on, its parent gone.
So the Keeper finds what is left of a Terminal, its leftovers (`Keeper.leftovers`), by its ID.
One that ran in a scope of its own, `<socket>-terminal-<id>.scope` with systemd, as the State records while it is open (`scoped`, by the cgroup of its process), has the processes in that scope, and none once it is gone: systemd collects it once empty (`--collect`), and shows no cgroup for it then.
One started in another scope from inside, e.g. by `systemd-run --user --scope`, is no longer of it, though it keeps the environment of the Terminal.
One that never ran in a scope, e.g. without systemd, or adopted, has the processes of the user whose environment sets `HEPHAISTOS_TERMINAL` to its ID, as Jenkins finds what a build left by `BUILD_ID`.
Where systemd cannot be asked about the scope of one that ran in a scope, e.g. as systemctl fails, what is left of it is unknown, as a process in its scope may have removed that variable: the Keeper raises KeeperError rather than find nothing (`LeftoversUnknownError`), which names the Terminal and states the fact, as what to do depends on where it is asked: "cannot list the processes left in terminal api: systemctl --user cannot connect to the user manager", or "…: systemctl --user timed out after 5 s", or "…: systemctl failed".
It says whether that lasts (`lasting`): where no user manager answers here; not where it did not answer in time, nor where systemctl failed once it answered.
The cgroup of the scope is the `ControlGroup` systemd gives it (`systemctl show`), as how systemd lays out its cgroups is no API of it; its processes, and those of any cgroup below it, are in `cgroup.procs`, which any program may read ([systemd](https://systemd.io/CGROUP_DELEGATION/)), and which lists no zombie ([cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)).
The environment comes from `/proc/<pid>/environ` on Linux, which shows only the processes of the user, and from `ps -E` on macOS, not checked yet; either shows the memory that held it as each process started, and a zombie shows none.
A process executing another program shows none either, until the program has its own, and Linux tells it by nothing else from one whose environment is empty for good, e.g. started by `env -i`: one showing none is read again for a tenth of a second after the first look (`processes.SETTLING`), and has none after; one executing for longer, e.g. loading from a hung network filesystem, is missed so.
A process may overwrite that memory, e.g. to change its title (`setproctitle`), or point it elsewhere (`PR_SET_MM_ENV_START`), and a program that removes the variable hides what it starts then: either hides it from that look.
Neither way counts the process asking, the Daemon, by the process its status file names (`daemon.json`), nor what either started, as long as it descends from them: e.g. the CLI closing the Terminal it runs in, a Daemon started in one, its Watcher, which runs in a process of its own, or their tmux clients.
Programs are named as tmux names that of a pane (`osdep-linux.c`, `parse_window_name`): by the first argument of the process (`/proc/<pid>/cmdline`), its last part if a path, so that a script started by its `#!` line is named by its interpreter, e.g. `python3`; by the name the kernel keeps (`/proc/<pid>/comm`, at most 15 characters) where it has none; each once.

Killing it (`force`) sends SIGKILL first, to the scope the process of the Terminal runs in, never that of the server, and to every process in the session of its pane; what is left then is killed as `Keeper.kill_leftovers` kills it: each process found in its scope, else by its variable, held first, on Linux by a pidfd, and looked at again once held, by its ID, counting only if still running after, so that a process whose ID another took meanwhile is never hit (`processes.Held`).
Then it lists the sessions, and kills nothing where one of the Terminal is listed, e.g. one restored meanwhile, which has the same ID, and the same scope; so what it holds is of no session, as a session holds its ID once listed: tmux runs the list of commands that made it, `new-session` then `set-option`, before a command of another client (`cmdq_next` in `cmd-queue.c`).
Not by its scope at once (`systemctl kill`), as a scope of the same name may start between the listing and the kill.
What is left after half a second of that, e.g. a process of root, which SIGKILL of the user does not reach, makes the kill fail, naming it (`NotKilledError`); the Terminal stays closing.
Closing an ended Terminal closes its pane; killing it also ends what its command left running, where tmux still names its process, which it forgets since 3.8.

### Streaming

A stream shows a session in a terminal emulator, e.g. a Terminal View, until it closes, which detaches and leaves the session running.
It gives events, as the reader takes them: first a Screen, all the session shows, then the output of its program, its new size, output discarded (`Discarded`), its end; it takes keys, sizes and colours.
A **Screen** (`keeper.Screen`) is the bytes that bring a fresh terminal emulator of its size to show all the session shows, with that size and the history limit of the pane.
It holds more than the screen of tmux and xterm.js, which is the visible rows alone: the title, the history above them, the normal screen under the alternate one, the cursor, the scroll region, the modes and an incomplete escape sequence, as below.
It knows nothing of tmux, so that another Keeper gives the same.
With tmux, each stream is a client in control mode (`tmux -C attach`), a child of the process that opens it (`core/terminals/tmux_stream.py`).
Control mode passes the bytes a program writes as they are, before tmux parses them, so the terminal emulator keeps its own scrollback.
Terminal emulators that keep their sessions are built of the same parts: a process holding the pty and a screen to repaint from (Orca: a daemon with a headless xterm.js; VS Code: its pty host), a transport, flow control, and xterm.js; here, tmux holds the pty.

In the prototype (2026-11-20, each tmux from 3.2a to 3.8), a key took 1.5 to 1.6 ms to its echo (median; 2.0 ms at p99) through a client in control mode, a relay on Starlette and uvicorn and a WebSocket, against 0.5 ms with `tmux attach` in a pty: far below a frame of the screen (16 ms).
Heavy output is bound by tmux, which takes a whole core to parse it for its own screen: `cat` of 32 MiB passed the whole stream at 14 MiB/s with tmux 3.2a, 11 with 3.5a and 23 with 3.8, but at 4 to 6 with 3.4, which is as slow for `tmux attach`.
The relay took 1 to 3.5 s of CPU for those 32 MiB, unescaping by the C decoder of Python, three times faster than a regular expression.

The Screen comes from one command list, so that no output falls between them: the state of the pane (size, cursor and from tmux 3.8 its shape, scroll region, modes such as application keys and the mouse), the rows of the history up to the history limit of the pane (`#{history_limit}`), which the Screen says, so that a terminal emulator keeps as many, and of the screen, each to its last cell (`-N`), the same joined where they wrapped (`-J`), the normal screen under the alternate one, also joined, with the cursor saved there, and the incomplete escape sequence tmux holds (`-P`).
It starts with the title a program set last (OSC 0 or 2), which tmux keeps (`#{pane_title}`): a shell sets it as it draws its prompt, so a stream that starts after that would show none until the next prompt; without control characters, which would end its sequence or start another.
tmux gives a pane the name of the host as its title as it makes it, so that title counts as none, also where a program set it.
tmux gives no format for which rows wrapped before 3.7, so the stream finds them by laying the joined lines over the rows; a row that wrapped is written to its end, so that the terminal emulator wraps it itself, and again at another width, as tmux does.
One that wrapped with fewer cells, e.g. cleared while the cursor waited to wrap at its end, is broken instead: it shows the same, but tmux would join it to the next at another width.
Each row ends after its text, as the joined lines have it: the cells tmux cleared after it, e.g. by erasing in a background, would count as text when the terminal emulator wraps its lines anew, so they are cleared again, each run in its background (`ECH`), the cursor moved past them.
A capture writes overline as `5:3`, which terminals read as blinking, so the Screen writes it as 53.
tmux 3.2a pads joined lines with spaces, so there a row ends where only spaces that look as none are left, and one that wrapped with spaces only, e.g. a line ending in a space just past a row, counts as wrapped only after a row full of text.
A capture carries colours and line drawing from one row to the next, so the stream starts each row with those it carries, and ends it with none, as a line feed that scrolls fills the new row with the background set.
tmux marks line drawing in a capture by shifting to G1, so the Screen makes G1 draw lines.
A cursor past the last cell, waiting to wrap, is so again by its row written once more; with origin mode, its row counts from the scroll region.
tmux answers each command of a line in a block of its own; the output before the last of those blocks is in the capture, that after it is not, so the stream cuts there, by the position in what it reads.
The colours the program set last, at the cursor, are not in it, as tmux gives no format for them: the text the program writes next in them shows without them, mostly a line, until it sets colours again.
Losing them is accepted, as iTerm2 loses them too: keeping them would take a terminal emulator of our own in the Daemon for each Terminal shown, as Orca has.
Nor are, for the same reason, line drawing left on, the cursor a program saved (`ESC 7`, but for the one the alternate screen saves), tab stops it set, modes such as focus events, and before tmux 3.8 bracketed paste and the shape of the cursor: programs mostly set them again before they use them, e.g. a shell at each prompt.
A link that goes on into the next row keeps its link only in its first, as tmux writes it once.
With origin mode, tmux can have the cursor outside the scroll region: restored there (`ESC 8`), or at the top of the screen, where it puts the cursor as a region is set; the Screen places it at the nearest row of the region, where origin mode keeps it, as in xterm.js, and what the program writes next at the cursor shows there.
The stream ends an output block only with the `%end` or `%error` of the time and number of its `%begin`, as a program can print a line like those, which a capture then holds.

Keys go by `send-keys -H`, at most 256 bytes a command: it passes every byte as it is, with each version and keyboard mode.
One command takes at most about 8000, past which tmux sends nothing and still says it did, and its time grows faster than its length.
`send-keys -l` is not exact: it loses NUL, and from tmux 3.5, for a program that asked for modifyOtherKeys, control keys and the newlines of a paste.
Ctrl+D typed alone goes as our binding has it ([ends](#ends)), on the same condition: `if-shell` on `#{pane_dead}`, which kills a dead pane, and else passes the key on by `send-keys -H`, so that tmux tells whether the pane is dead as it runs it.
tmux answers the command it chose in a block of its own, after that of `if-shell`, so the stream expects two.

The pane takes the size of the client used last (`window-size latest`, the default of tmux): of the stream once it attaches, or after its keys, else e.g. of the CLI attached beside, once that is used.
The stream says when the size of the pane changes (`%layout-change`), as its output is written for that size.

The stream reads tmux at once, whatever its reader does, so the program never waits for it, and tmux never holds output for it.
While the reader takes no events, e.g. a phone on a slow network, the stream queues up to 1 MiB of output; past that, it discards what it holds, and any that comes, and says so; once asked, it gives a new Screen, which shows all again, with the history.
It queues at least twice the size of the last Screen, which with a long history is more than 1 MiB: discarding must save more than the new Screen costs, or a reader that always lags would get one Screen after the other.
A new Screen replaces all the stream holds but an end, as it shows all.
tmux has flow control of its own for clients in control mode, but neither way fits.
A client that stops reading makes tmux hold its output without bound, while another client, e.g. the CLI, takes the output of the same pane; with `pause-after`, tmux pauses the pane for a client whose output it held for longer, discarding it, also for a client alone, depending on timing, and tmux 3.8 at times without telling it (`%pause`).

tmux answers the queries of programs itself, e.g. which terminal it is or where the cursor is, also while no client is attached; they reach the stream too, so the terminal emulator must not answer them again.
For the colours a program may ask for, the stream gives tmux those of the terminal emulator, from tmux 3.5 as those of its client (`refresh-client -r`).
Before, as the style of the pane (`window-style`), which a CLI attached beside shows too, until the last client in control mode detaches; without it, tmux 3.4 answers black, and 3.2a and 3.3a do not answer.
Each stream, once detached, unsets the style, by a command of its own, unless another client in control mode still shows the pane; so of two closing at once, the last to detach does.
Such a command that has not ended within 5 s (`CLOSE_TIMEOUT`), or whose wait is cancelled, e.g. as the event loop ends, is killed if it still runs, and waited for, its output read to the end, so that nothing of it stays.
A style left by a Daemon that ended without closing its streams, e.g. killed, stays, until a stream of the pane closes again.
A program gets one answer, so a stream and a CLI attached at once, or two streams, cannot both have their own colours; the stream that gave them last sets them.

A program that ends, its pane kept, is told by a subscription to the window of the pane (`refresh-client -B`), within a second: since tmux 3.3, a subscription to the pane itself skips a dead one.
It reads the pane by its ID among those of the window (`#{P:…}`), as a subscription to a window reads its active pane, e.g. one split off by hand.
The events end once the session is gone, e.g. its shell exited or it was killed, or its server: tmux then detaches the client (`%exit`), never switching it to another session.
They end too once the pane is, e.g. killed by hand beside another split off, so that a new stream shows the session again, and once the stream fails to read what tmux sent, which detaches it.
A stream gives up on a first Screen that has not come within 10 s (`FIRST_TIMEOUT`), and 100 µs for each line of the history limit of the pane (`FIRST_PER_LINE`), e.g. as its server is stopped; it detaches first, as it does when cancelled while it waits.
The Screen captures the history twice, as it is and joined, which took tmux 3.4 about 18 µs a line, 1000000 lines of colours in 18 s (10.7 s by `-N`, 7.3 s by `-J`); the time for each line is five times that, as a margin.
The limit is that of the first pane of the session as listed (`#{history_limit}`), known before the stream asks for its Screen.
Closing ends the client by `detach-client` on its input, then by SIGTERM, then by SIGKILL, each after 5 s (`CLOSE_TIMEOUT`), so that a client that hangs never holds the Daemon; the client is ours, so killing it detaches it, as any client of tmux that ends, and its session runs on.
A stream that fails to read what tmux sent detaches its client by `detach-client` as well.
The input of the client closes only once its output was read to the end: up to tmux 3.8, the end of the input of a client in control mode, or an empty line, while output of the pane is queued for it, can make the server exit with "fatal: not enough data" ([tmux issue 5905](https://github.com/tmux/tmux/issues/5905), fixed by commit 608f3078).

### Versions

Terminals need tmux 3.2a or later; an older one or none fails with a message naming `terminals.tmux.path`.
A version we cannot read, e.g. `master`, counts as new enough, and is logged.
`hephaistos status` and the Status View check tmux too, before any Terminal is made ([status](../daemon/status.md#checks)).
The tests run with every minor version since 3.2a ([development](../../development.md#tests)).

## Observing

Each Machine stores its Terminals in `state_terminals` ([data](data.md)), as the Keeper last showed them; the Watcher observes them in each pass.
The Keeper runs outside any transaction, then one write session compares its sessions with the rows.
A row observed after the Keeper was asked, e.g. of a Terminal another process created meanwhile, is a newer reading: it stays as it is, as those of Clones do ([observation](observation.md)).

A Terminal is **open** while its program runs, **ended** once its pane stays ended, **closing** while processes of it are left after hephaistos closed it, and **lost** once it cannot run any more:
- its session gone, the server running in the same boot: it closed, e.g. its shell exited or someone killed it, and its row goes, unless processes of it are left, as below;
- the server gone in the same boot: it crashed or was killed, so its Terminals are lost;
- another boot (by the Linux boot ID): they are lost too.

These statuses are ours, of a Terminal, in its row, the API and the GUI; tmux has its own words, for a pane and a session.
A pane is dead (`pane_dead`) once its program exited and its pty closed; a Terminal is ended only once our hook kept that pane ([ends](#ends)), so a dead pane may not be ended yet; an ended Terminal keeps its status once its session is gone too, as below.
A session closes, destroyed as tmux also says (`session-closed`), once its last pane closes or it is killed; its Terminal is then closed, its row gone, or closing, where processes of it are left after hephaistos closed it, or ended, where they are left after it closed by itself (below).
Lost is no state of tmux: its server, and so the session, is gone, and the Terminal can only be restored or removed.

An open one is **at its prompt** while its shell waits for a command: it is no command Terminal, and the process group in the foreground of its terminal is that of the process it started (`tpgid` is `pid`), as a shell with job control puts each command it runs in a group of its own, and itself back in the foreground after.
A Terminal split by hand into several panes is at its prompt only while each pane alive is, as closing it ends them all: vim in a pane split off makes it running; `program` and `tpgid` stay those of the first pane, and `in_foreground` is stored for all of them.
No list of shells is needed: a shell started in it, e.g. `bash` typed in `bash`, `ssh` or `sudo -s`, counts as a program running, as closing it ends that shell; `exec bash` keeps the process, so it is at its prompt.
A session started by hand with another program, e.g. `tmux new vim` on our socket, counts as a shell at its prompt, as the Keeper does not say what it started.
Where the OS does not say, it is not at its prompt.
Two cases count as at its prompt, though closing ends something, and are left so: a shell without job control (`set +m`) keeps what it runs in its own process group, so it counts as at its prompt while a command runs; and a job in the background, e.g. `sleep 30 &`, is never in the foreground, though closing ends it where the shell passes SIGHUP on to its jobs, as bash does (dash leaves it running).
Looking at the children of the shell instead would count a long-lived helper of its prompt, e.g. gitstatusd of powerlevel10k, as a program running.
Both IDs are stored while it is open, and none once it ended or is lost; an Agent observer may match the process of an Agent to its Terminal by `tpgid`, the group the Agent runs in.
An ended one keeps its exit status, or the signal that ended it, if tmux says which, and when it ended, or was first seen ended where tmux does not say.
Lost ones keep their row and name, to be restored with both, or removed by closing them.
So do ended ones whose session went with the server: they stay ended, with how, their last screen gone.
Both keep when their session was found gone, and why: `reboot` or `server`; one that closed by itself with processes left, `closed`, as below.
In the same boot, processes of them may be left, e.g. a program that ignored the SIGHUP of the server as it ended: an observation records them at once (`still_running`), as nothing ends them, and looks again while any is left; after a reboot, none is, and nothing is looked for.
Both are forgotten, their rows removed, `terminals.forget_after_days` (30, 0 for never) after their session was found gone, checked as the Daemon starts and every 24 h after, as a Daemon may run for longer than `terminals.forget_after_days` ([daemon](../daemon/daemon.md#running)).

An observation looks for what is left of each Terminal whose session it finds closed, and of each closing already (`Keeper.leftovers`, [closing](#closing-and-killing)), before its write session, as it asks the Keeper.
What it does with programs left depends on whether hephaistos closed it, from the GUI, the CLI or the Server ([actions](#actions)).
A close records that it was asked for (`closed_at`) before it ends the session, so that any observation that finds the session gone knows, also one of the Watcher meanwhile; one that finds the session still there keeps the record, and a close that ends no session, e.g. refused, failing or interrupted, removes it.
A close that dies first, e.g. killed, cannot: an observation that finds the session still there a minute after the record (`CLOSE_TAKES`), longer than the few commands of tmux and systemctl that end it take, each within its deadline, removes it, so that the end of its server later makes the Terminal lost, not closed.
One closed so is closing, since the close was asked for, also where its server ended meanwhile.
For its first `terminals.kill_after_seconds` (5) it names nothing, which the GUI shows as "closing…"; after that, the programs still running, each once, e.g. `python3`, and a kill is offered; nothing is killed without one.
It keeps its name and row, its program and directory as last seen, and nothing of how it ended; its processes, as stored, go.
Once nothing is left, its row goes, as that of one closed; after a reboot nothing is, so it goes.

One that closed otherwise in the same boot, e.g. a shell that exited while a job it started with `nohup` runs on, its session killed by hand, or Ctrl+D in an ended one attached from the CLI, is ended, its session gone, because `closed`, and its programs show at once (`still_running`), with no grace, as nothing ends them, and a kill is offered.
An ended one keeps how it ended; an open one, e.g. a shell that exited or a session killed by hand, which tmux cannot tell apart once gone, has nothing that says how, and is said to have ended; the API says so by `ending_known`, false then.
One ended by a signal that tmux before 3.3 does not name says no more then either.
Once nothing of it is left, its row goes, as that of one closed.
While any closes, or one whose session is gone has programs left, the Daemon looks at what is left of each every second, without a listing of the Keeper, as none has a session ([daemon](../daemon/daemon.md#running)); it writes only what changed, so that a GUI hears only of that.
A session found again with its ID, e.g. made by hand, makes it open, as it was never closed.
A session found again, e.g. one ended and respawned by hand, is open, without what it was.
Terminals record no Events ([ADR 001](../../decisions/001-data-ownership.md)).

A session without an ID, e.g. one started by hand on our socket, is adopted: it gets one and a row.
So does one whose ID is not valid, or is that of another session.
An ID is valid only as hephaistos writes it, in lower case with hyphens (`str` of `uuid.UUID`), as tmux compares it as text: another spelling, e.g. in upper case or in braces, is not.
One named like a Terminal whose session is gone, lost or ended, takes the ID of that one, so that `tmux -L hephaistos new -s api` after a reboot brings `api` back.
tmux compares and sets the ID in one command, so two processes adopting at once agree on it.

Names are unique per Machine, ended and lost Terminals included.
A Terminal renamed by hand to the name of another takes it; the other moves to a free name, e.g. `api-1`.
Names hephaistos gives have ASCII letters, digits, `-` and `_`, at most 64, not starting with `-`; adopted ones keep their name in tmux, whatever it is.
The default name of a new Terminal is that of its directory, numbered from 1: `hephaistos-1`, `hephaistos-2`.

Without a working Keeper, e.g. without tmux, a Machine without Terminals is no news; with some, it is logged and a problem of the pass ([Watcher](../daemon/watcher.md#failures)), and their rows stay as they were, their age showing it.
One Terminal that cannot be observed keeps its row as it was, and the others are observed: one whose remains the Keeper cannot tell, e.g. as systemd does not answer about its scope, so that a closing one stays closing until it can, and never closes for want of an answer; one whose session the Keeper cannot read, e.g. renamed by hand to no name, or in a directory it cannot look at ("terminal api not observed: cannot parse its directory from the tmux output: Permission denied"); one whose session the Keeper fails to adopt, left for the next observation.
Each is logged and a problem of the pass, as its message says it (`Result.problems`), and `terminal list` and `show` warn of it.
The look of the Daemon each second at those that close writes what it found of the others, then fails as before for those it could not tell ([daemon](../daemon/daemon.md#running)).

## Actions

Creating, attaching, renaming and closing a Terminal (`core/terminals/actions.py`) serve the CLI and the Server.
Each observes first, so that it acts on what the Keeper holds now, then acts on the Keeper, then observes again: State comes from the one comparison.
A Terminal whose session is gone, lost or ended, has none, so renaming or closing one changes its row alone; closing removes it, also one whose session went while being closed, as its server ended meanwhile.
Nothing of one of an earlier boot is left, so closing it looks for nothing, also where systemd cannot be asked about its scope, and neither do observations, also of one closing since.
Where the systemd user manager does not answer, e.g. in some `sudo` or container shells, a Terminal of this boot that ran in a scope cannot be closed, killed or restored, as what is left of it could not be told after its session ended: each is refused before anything is done (`ScopeUnreachableError`, `Keeper.check_leftovers`), stating the fact: "terminal api runs in a systemd scope, and systemctl --user cannot connect to the user manager".
Where it did not answer in time, which may pass, it says so, and to try again: "… and systemctl --user timed out after 5 s; try again".
Where to do it instead depends on who asks, so only the CLI says it ([commands](../cli/commands.md#terminal)); the Server answers 503 ([errors](../daemon/server.md#errors)).
Where processes of it are left, closing leaves it closing instead, as from when its session was found gone, so that its programs show as soon as `terminals.kill_after_seconds` passed since, mostly at once; killing it (`force`) kills them first, then removes it.
Killing a lost one kills only what is left of it, and it stays lost, to be restored, which is refused while that runs (below); the observation after stores that nothing is left, and what cannot be killed fails, naming it, as it does of one closing (`NotKilledError`): "terminal api is lost, and 'python3' is still running in it, which could not be killed".
Once what was left ended, another process may restore it before the kill looks again; the kill then ends, sparing its new session, which `Keeper.kill_leftovers` never kills.
Closing a lost one removes or changes its row only while its session is still gone; one that another process restored meanwhile has a session again as observed after, and is closed as one open.
Renaming a closing one changes its row alone too; attaching to it or restoring it is refused, as nothing of it is left to show.
Closing an ended one with its session closes that, its last screen with it.
Before it ends a session, a close records that it was asked for, so that what is left of the Terminal is closing, not left by a Terminal that closed by itself ([observing](#observing)).
A close then waits for what is left to end, up to half a second, as most programs end at once on SIGHUP, so that most return with it gone rather than closing; `terminal close` waits up to `terminals.kill_after_seconds`.
What is left after that keeps it closing ([observing](#observing)); closing a closing one waits again, and killing one (`force`) kills what is left, again each time it looks while it waits, as what it kills may have started more.
Closing only at its prompt (`only_at_prompt`), as the GUI and `terminal close` in a terminal do, refuses an open one that is not at its prompt, naming what runs and carrying its ID, so that the caller can ask, then close that Terminal plainly: "'vim' is running in api (lucas@laptop:~/api)", or "cannot determine which program runs in api" where the OS does not say.
It names the Terminal with the title its program set last, in parentheses, as the same listing gives it, `#{pane_title}` without the host name, which tmux gives a new pane; by its name alone where there is none, and for a command Terminal, refused from its State, without a listing.
A command Terminal is refused at once; for a shell, the Keeper checks what runs on the same listing that finds its session to end (`Keeper.kill`), right before ending it, so only a program started between that listing and the end ends with it.
Where the OS says nothing of a pane listed alive, which happens as its shell ends between the listing of tmux and ps, e.g. closed by another client at once, the Keeper lists it once more: gone then, it closed as asked; else it decides by that listing.
Closing only while detached (`only_detached`), as a Terminal View does once its own client detached, or while it is not connected ([server](../daemon/server.md#terminals)), refuses one that a client shows, e.g. `terminal attach` or another GUI, before what runs counts, on the same listing (`AttachedElsewhereError`): "terminal api is attached elsewhere"; the Terminal stays for that client, and closes as the last client goes; a command Terminal, refused at its prompt at once, is looked up in a listing of its own for it.
tmux counts clients in control mode among those attached (`#{session_attached}`), and a client no longer once its process ended, with each version from 3.2a, so a stream closed counts as detached.

A new Terminal starts in an existing directory we can enter, stored with symlinks resolved, whose path is UTF-8, as text in the database is, and holds no separator of our listing (`\x1e`, `\x1f`), as its session would not read back.
Its command is refused if an argument is not UTF-8.
A session whose name, directory or current directory is not UTF-8, e.g. after a `cd`, is not read, as one in a directory the Keeper cannot look at: its row stays as it was, so that restoring it never starts in a directory whose name had its bytes replaced, and one made by hand there is not adopted.
The program and the title, only shown, have U+FFFD (�) for bytes that are not UTF-8.
A name given that is taken, by an open, ended or lost Terminal or by a session not observed yet, is refused.
A default name that another process takes meanwhile moves on to the next free number.
It returns the Terminal as the observation right after finds it, with no wait: open, or ended, if its command ended already, e.g. a typo, whose message then shows.
Whether a short command has ended by then depends on timing, e.g. systemd starting its scope, so nothing else depends on it: either way it stays, ended, once its command ends.
One whose shell exited already, e.g. by its profile, is refused, as nothing is left of it, and so is one lost at once as its server ended meanwhile.

Attaching gives the command that attaches a terminal emulator: for tmux, `tmux attach-session` with our socket and config, targeting the session by its ID.
Attaching to an ended Terminal is plain tmux too: its last screen shows, with the line on how it ended; Ctrl+D closes it ([ends](#ends)), other keys do nothing, and the prefix with `d` leaves.
One whose screen went too is refused, saying how it ended and why its screen went; nothing starts in it again, as its command may have been anything.
Attaching to a lost Terminal first starts it again, with its ID and name, as the login shell, in its last current directory, else where it started.
A short `sh` prints a dim line first: that it is a new shell, why it was lost, when that was noticed and when it was last active, and what a command Terminal ran, which does not start again, as it may have been anything, e.g. a deployment: "hephaistos restored this terminal as a new shell, because the machine restarted (noticed 2026-11-16 09:12; last active 2026-11-15 18:03); earlier output was lost; it ran make deploy, which is not restarted".
Where the last is gone, it starts where it started; where both are, in the nearest parent of the last that exists, but the root, else in the home directory; the line says so: "~/repos/api no longer exists, so it starts in ~/repos".
Its row then holds no command, as it runs a shell.
While processes of it are left in the same boot (`Keeper.leftovers`), e.g. a program that ignored SIGHUP as its server ended, restoring is refused, naming them (`StillRunningError`): "'make' is still running in terminal api; kill it first, or open a new terminal".
With systemd, its new shell would end at once, as systemd refuses a second scope of the same name; without, what is left would count as of the new shell.
Two attaching to the same lost Terminal at once both attach to it: the second finds it restored by the first.
One that another process closes while it is restored, before or after its new session starts, stays closed: the restore ends that session and says so: "terminal api closed meanwhile".

Attaching is refused at a tty that the Terminal shows, where its output would loop back into it (`Keeper.shows`): one of its panes, or that of another Terminal attached in it, and so on, by the clients of tmux and their ttys.
Dead panes count for none: tmux keeps the name of the pty it closed, which another pane, of any program, may have now.
tmux refuses the same only with `TMUX` set, which no Terminal has.
A Terminal shown through a tmux of the user, e.g. one started inside it, is not found that way, as tmux itself does not find it across servers.
`terminal create` attaches to the new Terminal by its ID, without observing again, so it attaches also if renamed meanwhile, and to the last screen of a command already ended; a shell that exited already says so.
A Terminal that `terminal create` or `terminal attach` starts, to attach to at once, starts at the size of the terminal attaching (`new-session -x -y`, which tmux 3.2a ignores for a session made detached), not tmux's `default-size` of 80×24: resized as the client attaches, a shell whose prompt took two rows at 80 columns redraws it a row too high, over the last row shown before it, e.g. the end of the line of a restored one.
Once attached, a Terminal takes the size of the client used last (`window-size latest`, tmux's default).

