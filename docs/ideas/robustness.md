# Ideas: one failure stays with its item

Agreed 2026-11-24, after an audit on the terminal-view branch; the principle is in [development.md](../development.md#principles).
A failure about one item (a Clone, a Worktree, a Terminal, a file, a log file, a check) is recorded or shown for that item, and the others go on.
The Terminal cases found are fixed on terminal-view; those below are for a step of their own.
They come from reading the source: each needs a test that shows it before its fix.

## The patterns to reuse

- `clone_observation` and `worktree_observation` (core/observers/clones.py) turn any error into the `error` column of that Clone or Worktree, and a failed Event.
- `Result.problems` reaches `PassStatus.problems`: what a pass could not observe, shown in the status of the Daemon.
- `Listing.unreadable` (core/state/terminals.py) keeps a row as it was when its item could not be read.
- `utf8()` (core/utils/text.py) and `changes.utf8_text` make text from git safe to store and to send.
- The scan of the registry gives each directory its own row, skipped or unreadable, with a note.
- `terminal list` shows the last observed state, with a warning, when observing fails.

## Found

1. Text from git that is not UTF-8 (a branch name, an upstream, a lock reason, an error from git) reaches the database as it is, decoded with `surrogateescape`.
   SQLite refuses lone surrogates, so the one write of the Clones observation fails, on every pass, and no Clone or Worktree is recorded.
   The same holds for registering and scanning Clones.
2. Surrogates stored escaped inside JSON (payloads of Events, the branches of a Clone) come back as lone surrogates from `json.loads`.
   One such item makes the whole answer fail with 500: `/api/events`, `/api/clones`, `/api/repositories` and the details of a Clone.
   The CLI survives them; the history and the graph already pass git text through `utf8_text`, except the branch of HEAD in the history.
3. The write of the Clones observation is one transaction for all Clones: an error for one of them rolls back all.
   A savepoint per Clone, its failure recorded as for its git phase, would keep the others.
4. One administrative entry of a Worktree with an unreadable or garbled `gitdir` fails its whole Clone, and all its Worktrees stay as they were (`_worktree_names` in core/utils/git.py).
   It could be skipped, as an entry without a name already is.
5. A recorded Worktree whose directory became a symlink that loops makes `Path.resolve()` raise `RuntimeError`: in `recorded_checkout`, used for each Terminal and for paths given to the CLI, behind `/api/graph`, and in the scan of the registry.
6. Listing files: `_holds` (core/utils/files.py) calls `is_dir()` outside any `try`, so a symlink into a directory that cannot be searched fails the whole listing; entry names and paths found by the search that are not UTF-8 fail it with 500.
7. `clone list --refresh` and `worktree list --refresh` show nothing when observing fails, where `terminal list` shows the last state with a warning.
8. Reading the log: one day file deleted meanwhile, or unreadable, fails `/api/log`, `hephaistos log` and the counts in `/api/status`; bad lines are already skipped one by one.
9. One check of the Daemon raising an unexpected error (e.g. `PermissionError` reading the installed unit) drops all checks.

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

## Related

A filesystem that hangs is the same problem in time rather than in errors: one stuck mount must not hold the listings and texts of the others.
The file-view branch plans a pool per mount for all access to the files of the user ("A pool per mount" in its `docs/ideas/daemon.md`, and its roadmap): an anyio `CapacityLimiter` per Filesystem inside a global one, a cap on stuck threads per mount, and an answer at once past it.
The items here about files (6) fit into that pool once it exists.
`tmux_path` (`core/terminals/tmux.py`) stats (`stat_or_none`) the paths tmux prints with escapes, which a stuck network mount can hold, beyond the deadline of tmux commands, in each listing of the Terminals; it fits that pool too.
