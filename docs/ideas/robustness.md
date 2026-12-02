# Ideas: one failure stays with its item

Agreed 2026-11-24, after an audit on the terminal-view branch; the principle is in [development.md](../development.md#principles).
A failure about one item (a Clone, a Worktree, a Terminal, a file, a log file, a check) is recorded or shown for that item, and the others go on.
The Terminal cases found are fixed on terminal-view; those below are for a step of their own.
They come from reading the source: each needs a test that shows it before its fix.

## The patterns to reuse

- `clone_observation` and `worktree_observation` (core/observers/clones.py) turn any error into the `error` column of that Clone or Worktree, and a failed Event.
- `Result.problems` reaches `PassStatus.problems`: what a pass could not observe, shown in the status of the Daemon.
- `Listing.unreadable` (core/state/terminals.py) keeps a row as it was when its item could not be read.
- `check_utf8` and `is_utf8` (core/utils/text.py) refuse or leave out a name that is not UTF-8, and `utf8` makes text only shown safe to store and to send ([development](../development.md#principles)).
- The scan of the registry gives each directory its own row, skipped or unreadable, with a note.
- `terminal list` shows the last observed state, with a warning, when observing fails.

## Found

1. Surrogates stored escaped inside JSON (payloads of Events, the branches of a Clone, the command of a Terminal) come back as lone surrogates from `json.loads`.
   One such item makes the whole answer fail with 500: `/api/events`, `/api/clones`, `/api/repositories`, `/api/terminals` and the details of a Clone.
   Text from outside is checked for UTF-8 where it enters since 2026-12-02, so only rows stored before can hold them; a database that does is fixed by hand, or by observing again what replaces them.
2. The write of the Clones observation is one transaction for all Clones: an error for one of them rolls back all.
   A savepoint per Clone, its failure recorded as for its git phase, would keep the others.
3. One administrative entry of a Worktree with an unreadable or garbled `gitdir` fails its whole Clone, and all its Worktrees stay as they were (`_worktree_names` in core/utils/git.py).
   It could be skipped, as an entry without a name already is.
4. A recorded Worktree whose directory became a symlink that loops makes `Path.resolve()` raise `RuntimeError`: in `recorded_checkout`, used for each Terminal and for paths given to the CLI, behind `/api/graph`, and in the scan of the registry.
5. Listing files: `_holds` (core/utils/files.py) calls `is_dir()` outside any `try`, so a symlink into a directory that cannot be searched fails the whole listing.
6. `clone list --refresh` and `worktree list --refresh` show nothing when observing fails, where `terminal list` shows the last state with a warning.
7. Reading the log: one day file deleted meanwhile, or unreadable, fails `/api/log`, `hephaistos log` and the counts in `/api/status`; bad lines are already skipped one by one.
8. One check of the Daemon raising an unexpected error (e.g. `PermissionError` reading the installed unit) drops all checks.

## Contracts of the platform

What the platform does not promise, where we rely on it: the filesystem, the clock and the inputs given.

- Settings as input: a setting is checked by its type and limits, and a number must be finite; a review of each setting as input, its type, range and, for a path, what it must name, would find what else a value can break, as `inf` broke the timeouts of git.
- The token is created by a hard link (`os.link` in `write_atomically`, `core/utils/paths.py`), so that it never replaces one created meanwhile; FAT, exFAT and some FUSE and SMB mounts have no hard links, and there the Daemon fails to create its token, with an error.
  A fallback is possible if a data directory on such a filesystem is ever needed.
- The cursor of the HEAD reflog on an unborn branch (a new repository, or an orphan branch) is a time, that of its first read ([observation](../design/core/observation.md)): a clock set back can skip the activity there that follows.
  Known and accepted: git lists no HEAD reflog while HEAD is unborn, and reading its file would be a workaround.
- The Desktop follows the token by watching its directory, which holds the inode it watched: a data directory replaced while the Desktop runs, renamed away and made again, is followed no more.
  Watching a directory above it, and watching anew when the data directory changes, would follow it, if replacing it while the Desktop runs is to be supported.
- After a write cut short, a record that another process appends next lands on the same line as the half line, as the CLI and the Daemon share the files of a day, so readers skip both and count them in `skipped`; only our own next record starts with a LF.
  Rare, as a disk fills up within a record; a fix needs a file per process, or a lock across processes. Not urgent.

## Malformed input

Asked for 2026-12-02, after the Host header was found to take `localhost:bogus`: a review of every place that parses or compares values from outside, headers, queries, bodies, paths and the output of programs, for what a malformed value does there, preferring the parser of a library to one of our own.
Asked for 2026-12-03: property-based tests by Hypothesis, already a dependency for development, for every boundary that reads input from outside or handles secrets: the checks of Host and Origin, request bodies and queries, the checks of UTF-8, comparing and renewing the token, and redacting known secrets and URLs.
With profiles of settings (`settings.register_profile`, `settings.load_profile`), chosen by a variable of the environment: a small one in CI, a large one for runs overnight.

## Machines shared with other users

Found 2026-12-02 by an audit of authentication; the user knows of it and wants it kept as it is for now.
The GUI trusts its origin, `http://127.0.0.1:<port>`, after `daemon token --url` checked who listens there: once that port is released, e.g. as the Daemon stops or an SSH forward ends, another user of the Machine may listen on it and receive the token from a GUI still open, in its requests and as its live connection and streams connect again, and from `localStorage`, for a page loaded again from there.
`browse` passes the link with the token to the browser on its command line, which other users may read (`/proc/<pid>/cmdline`).
A fix needs a design of trust, not a check more: e.g. TLS whose trust comes through SSH, a private socket, or a handoff used once.

## Data, not messages

The principle is in [development.md](../development.md#principles): decide from what a program gives as data (exit codes, formats we choose, state we check), never from its messages; the user asked for a sweep of it (2026-11-27).
A sweep of every place that reads the output of a tool, git, tmux, systemctl, ps, loginctl, hostnamectl and the others: each must read a format documented for machines (`git --porcelain=v2 -z`, the `-F` formats of tmux, `systemctl show -p`, `ps -o`), or a library or file instead (`/proc`, the D-Bus API of systemd), never text meant for people, such as stderr or the line of `--version`.
What reads text meant for people gets a note of why no format exists, or moves to one; a test for each pins the format it relies on.
Our own messages may take the wording of a tool, as "timed out after N s", without any code reading it.

## Paths no test runs

Found 2026-11-28 (the user asked for it as part of this step): when WebKit ran its browser tests without Web Workers, those were the only tests of the highlighting of the Diff on the page, the path for browsers without workers; dropping that workaround dropped the coverage, which a review caught.
Paths that run only in some environments get no test unless one is written for them: no Web Workers, no systemd, an old tmux or git, no `ps`, a directory that cannot be read, a Daemon that is away.
- Measure first, by the tools made for it: coverage.py through `pytest-cov`, and the coverage of Vitest (`@vitest/coverage-v8`), one full run each, on gaia rather than the laptop; both are new dependencies for development.
- Then a review by Codex and one by Claude, each mapping features, fallbacks and error paths to their tests with that report at hand, ranking the gaps by what goes wrong unseen; agents then write the tests, one area at a time.
- Rules for later, in `docs/development.md`: each fallback, error path and branch for an environment has a test of its own; removing a workaround or a skip compares the coverage before and after it; CI reports the coverage, without a threshold.
- The types of the matchers of tests: `@testing-library/jest-dom` and the matchers of `@vitest/browser` both extend the `Assertion` of Vitest, with other signatures (`toHaveTextContent` with a `RegExp`, `toHaveStyle` with CSS variables); TypeScript takes the declaration it reads first, so the typecheck passes only by the order of the files, and a browser test importing `vitest/browser` that sorts earlier gives about 60 errors in other files. Likely answer: each set only where it belongs, the matchers of Vitest in browser tests and jest-dom in those of jsdom, as their documentation says.

## Causes, not effects

The rule is in [AGENTS.md](../../AGENTS.md): a bug is fixed at its cause; a fix of an effect says why the cause cannot be fixed.
The user asked (2026-11-28, on the git-timeouts branch) for a sweep of the code base for fixes that handle an effect where the cause could be fixed: retries, waits, sleeps and polling, special cases, errors swallowed, tests loosened or skipped, and notes in the docs that stand in for a fix.
Each one found gets its cause named, and is then fixed there, or kept with a comment that says why the cause cannot be fixed.
Kept so far, with their comments: the second `list-panes` in `TmuxKeeper._listing` (`core/terminals/tmux.py`), as tmux tells no server from another failure only by its message; the polling in `processes._waited` (`core/utils/processes.py`), as no call waits for a group whose processes are not all children of the caller.

## Accessibility

The Status View lays its lists out as one grid by `display: contents` (`views/status/StatusView.module.css`); browsers have dropped the role of an element shown so from the accessibility tree before: to check with each browser that its lists still read as lists.

## Related

A filesystem that hangs is the same problem in time rather than in errors: one stuck mount must not hold the listings and texts of the others.
The file-view branch plans a pool per mount for all access to the files of the user ("A pool per mount" in its `docs/ideas/daemon.md`, and its roadmap): an anyio `CapacityLimiter` per Filesystem inside a global one, a cap on stuck threads per mount, and an answer at once past it.
The items here about files (5) fit into that pool once it exists.
`tmux_path` (`core/terminals/tmux.py`) stats (`stat_or_none`) the paths tmux prints with escapes, which a stuck network mount can hold, beyond the deadline of tmux commands, in each listing of the Terminals; it fits that pool too.

The threads of a pool still stay stuck while the mount hangs, and a non-daemon thread holds up the exit of the Daemon: nothing in Python makes a thread give up a call to the filesystem.
Filesystem work in a child process that its caller can give up on would free the caller, as for git: the caller stops waiting after its timeout, and the child ends once the call returns ([observation](../design/core/observation.md#clones)); it goes with, or instead of, the pool per mount, at the cost of a process per call or a pool of them (raised 2026-11-27, on the git-timeouts branch).
`processes.started` (`core/utils/processes.py`) starts a command in a process group of its own and stops it as a whole; `processes.run` and git use it, the client calls of tmux (`core/terminals/tmux.py`, `tmux_stream.py`) do not yet, and could, for one way of stopping every command; they start no children of their own, so nothing leaks without it.
The start of the Desktop by `start_new_session` is in [development](development.md) (`desktop/launch.py`) and in the plan of the macOS step; it must stay out of `processes.GROUPS`, as the Desktop outlives the CLI that starts it.
