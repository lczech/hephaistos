# Roadmap

The steps: what is done, what is in progress, and what comes next.
Each step is grilled with the user, planned, built with tests, and stops for review.
A step that splits gets numbers such as 12.1 and 12.2.
This file is edited on master only, also when a branch merges; a branch keeps the progress of its step in its own plan, `docs/plans/<step>.md`.
Ideas that no step has planned yet are in [ideas](../ideas/).

## Done

Steps 1 to 17, from the foundations to Find in the Diff; the GUI cleanup; lists and the GUI words; commit links; GUI instances for worktrees; the Status View (2026-11-07); the title bar of the Desktop, with the View menu and buttons for columns of Groups (2026-11-08); the style guide (2026-11-08); the Explorer View (2026-11-11); lists virtual, reached by the keys, with ARIA (2026-11-13); the git graph, in History and in the Graph View of a whole Clone, with branch tips only (2026-11-13); a review of all commits, adding the tests they lacked and fixing what those found, with lines and rows in whole device pixels at any zoom (2026-11-17); Terminals in the Core and the CLI, kept alive by tmux, each in a scope of its own: created, attached as plain tmux, renamed, closed and killed, with how they ended and why they were lost, and the Status View in place of the Daemon View; the GUI tests fuzzed, answers in any order (2026-11-18); the stream of Terminals and the Terminal View, with the Terminals View, closing a Terminal with its Panel after asking, and buttons for a new Terminal in Repositories and the Explorer (2026-11-26); git timeouts: each git and what it starts in a process group of its own, stopped as one on a timeout and as the worker and the Daemon stop (2026-11-29); the names of the API, its streams and the database as git, tmux and systemd have them, with the Server naming signals (API 0.42, schema 6, 2026-11-29); fixes of what failed in CI, with Python 3.15, across midnight and in the soak test, and failures in CI that tell more: messages of what the tests saw, the whole report of the fuzzed GUI tests, screenshots of failed browser tests (2026-11-29); then what still failed in CI: tmux before 3.3 naming no signal, a stream test racing asyncio as it reaps, and a match stepped to in an untracked file lost while the renderer starts, the place of each diff now held until it draws lines; then a close of the input of a tmux client by asyncio, once no reader is left, and the environment of a process read while it executes a program, which Linux shows empty: a process showing none is now read again for a moment, so that the last leftover of a Terminal without a scope is not missed (2026-11-30); then a worker hung on the lock of its own SIGTERM handler, now marked without one, and failed tests that report what they leave running, with the stacks of each Python process (2026-12-01); then the round of audits after it, on the ci-fixes-2 branch (2026-12-03): the worker woken at a signal another thread caught, its replies read off the event loop, the second signal ending the Daemon without logging, the live updates closed without joining their thread, a cancelled tmux command ended and reaped, the pidfd of a failed check closed; the token of the Server published whole and read again, the Desktop counting by the monotonic clock and reading a renewed token at once; settings finite, files gone meanwhile taken for missing, short log writes dropped and logging resumed, unnamed signals, a link the Desktop cannot open told in a message box; failed tests uploading their temporary directories, traces and our debug records; text read as UTF-8 whatever the locale, checked by EncodingWarning and Ruff; text from outside that is not UTF-8 refused or left out per item and counted (API 0.43); Terminal streams closed by a renewed token also while they find their Terminal, the Host header read by `urlsplit`, request bodies by Pydantic, the known tokens kept out of logs and messages; git output split at its own line ends; FIFO gates in place of sleeps in tests.
Git history, the ADRs and the design docs hold the details.

## Now

- tmux events, on the tmux-events branch (2026-11-29): the live status and what the same client gives, in [terminals](../ideas/terminals.md#from-tmux), with memory and CPU per Terminal from its scope (the user asked, 2026-11-29); the stress drivers of the night of the terminal-view branch stay in the scratch of the main checkout, for the runs of this step only; the health of the Watcher judged by the monotonic clock is on that branch too (`fba6b85b`).
- Then the other steps owed after the terminal-view branch, below: native ways, the sweep of the docs.

## Owed

- Flaky browser tests, seen only with all three browsers running (2026-11-09): `DiffView.browser.test.tsx` "brings a match it steps to into view, in a file not drawn yet" fails in Firefox in about half of the full runs of `npm run check`, and never recovers within 30 s; it passes alone, under CPU load, and with Firefox alone.
  `ExplorerView.browser.test.tsx` "starts a row's icon where its parent's name does" failed once in WebKit inside `userEvent.click` (`e.includes` of undefined); it passed alone three times, and timed out once in Firefox in a full run (2026-11-12).
  `DiffView.browser.test.tsx` "marks the matches drawn, the current one apart" timed out in two full runs, in Chromium and Firefox (2026-11-12); it passes alone, and passed in the next two full runs.
  In Firefox, in one full run (2026-11-13): `List.browser.test.tsx` "moves its rows stuck as the page scrolls, without drawing its rows anew" and `ExplorerView.browser.test.tsx` "shows the guides of rows within folders only while the pointer is over the list"; both files passed alone.
  The Firefox failure above may share the cause fixed by `7d0058ef`, the place of a diff given up while the renderer started; to check in the next full runs (2026-11-30).
- A match the Explorer's find found in a directory holding more entries than `files.max_entries` vanishes once that directory's listing comes, which stops at the limit, and stepping through the matches skips it (found by a review, 2026-11-11).
- For the steps of xterm.js and Monaco: check their own controls against the rule that every button, field and text area takes the page's font (`theme.css`), which reaches theirs too.
- A sweep of ordinary possessives, which [style](../style.md) discourages (the user asked, 2026-11-08): about 1800 in 307 files, most in `src/hephaistos` and `gui/web/src`.
  First the text that users read and the docs (about 400), then comments and docstrings per area; each part rewritten by hand and reviewed.
  Its scanners stay in the scratch of the main checkout until the sweep; once the docs pass, the check becomes part of `tests/test_style.py`, so that the rule holds from then on.
- The List, on a branch of its own from master (the user agreed, 2026-11-13): split `List.tsx` and `VirtualRows.tsx` into the keys and focus, the rows stuck and the rows kept in place; and the square columns named by their Views (`description`), not by `HEADERLESS` in `ColumnHeader.tsx`.
- A line at the top edge of a list, above its header, at a device scale of 1.25 in Chromium and WebKit, outside the list's box; the header sticking a pixel further did not help (2026-11-12).
  Maybe fixed by `c74de7bb`, which stopped rounding the rows stuck (2026-11-28); to check.
- The Database View has no browser test; it has no styles of its own on its rows.
- A sweep of the docs for what fills the context of agents (the user asked, 2026-11-24): keep what the code does not show to one who reads it (reasons, decisions, constraints, what spans files), and drop what repeats it; `AGENTS.md`, `docs/development.md` and the design docs first.
  The largest that agents read on the terminal-view branch (2026-11-25): `design/core/terminals.md` 8300 words, `design/gui/views.md` 7500, its plan 6000, `design/daemon/server.md` 3700, `development.md` 3100.
- The macOS port, on the macos branch: process groups and `killpg` work alike on macOS, but the pidfds that hold processes (`processes.Held`, `tests/support.py`) are Linux only, where macOS needs `EVFILT_PROC` of kqueue; Electron's `setTitleBarOverlay` is Windows and Linux only, and a test of `test_stream.py` fills a pipe with Linux's `F_SETPIPE_SZ`: both noted in the plan of that branch (2026-12-03).
- A lighter chain of work for agents (the user asked, 2026-11-25): one review at the end of a group of steps, not after each step and each fix-up; the full test runs before a commit of such a group only; briefs that point to the parts of the docs a step needs, not to whole files.
- Robustness, on a branch of its own from master (the user asked, 2026-11-24 and 2026-11-28): one failure stays with its item, data rather than messages, the paths no test runs, measured by coverage first, and causes rather than effects, in [robustness](../ideas/robustness.md).
- Machines shared with other users (the user agreed, 2026-12-03): a released port taken by another user receives the token from an open GUI, and `browse` passes the token on the browser's command line; a fix needs a design of trust, in [robustness](../ideas/robustness.md#machines-shared-with-other-users).
- Native ways, on a branch of its own from master, soon after the terminal-view branch merged (the user asked, 2026-11-24): the mechanisms of our own where a library has its own, in [development](../ideas/development.md#native-ways).
- A test of the preload of the Desktop in Electron itself, dropping a file (the user agreed, 2026-11-26): it needs a launch by Playwright after the desktop build, Electron and a display in CI, and a way past the sandbox of Ubuntu for an Electron without its AppArmor profile.
- A List within another's details: the outer one's keys skip its rows, but its leaving Tab to the row focused alone (`untab`) would reach the inner one's buttons too; no View nests Lists yet.

## Next

In the order of AGENTS.md, each numbered when planned:

1. The Watcher on change ([daemon](../ideas/daemon.md)).
2. Other Machines and Sync, with the Machines View, and Terminals on other Machines ([machines](../ideas/machines.md)).
3. Agents and attention ([agents](../ideas/agents.md)).
4. The inbox ([inbox](../ideas/inbox.md)).
5. The phone ([gui](../ideas/gui.md#phone)).

Launchers come later, unnumbered: the more the GUI does, the less it matters to open things in other applications, so they are not proposed as next ([desktop](../ideas/desktop.md#launchers)).
