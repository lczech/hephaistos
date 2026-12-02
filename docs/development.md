# Development

How the code is laid out, which tools check it, and how it is tested ([ADR 002](decisions/002-technology-stack.md), [ADR 003](decisions/003-core.md)).
The commands to run are in the [README](../README.md#development).

## Principles

- Use what a framework or tool offers (e.g. the options of dockview, the conventions of Vite), as simply as possible.
  A workaround is for where there is no other way; it is named as one, next to the native ways, asking upstream included, and replaced when a native way appears.
- A rule or tool that matters fails loudly when broken or switched off: its strictest mode, a test that it runs at all, the commit hook (`.githooks/pre-commit` lints, and checks the GUI's types when GUI files are staged), and CI (`.github/workflows/ci.yml`), which runs all checks: no hook runs them before a push, as git holds the connection to the remote open meanwhile, which closes in the minutes they take.
- No backwards compatibility while formats are in flux: a changed file format just changes, with a plain error for the old form, and no migration code or hints.
  Data in the database is worth keeping, so a schema change bumps `SCHEMA_VERSION`, and for now its data is carried over by hand ([ADR 003](decisions/003-core.md)); the step that names the API decides on migrations.
- Decide from what a program gives as data, never from its messages: exit codes, formats we choose (`git --porcelain -z`, the `-F` of tmux), and state we check (a socket that answers, a session still listed).
  Messages are for people and change between versions and languages, so they only go into ours.
  Where there is no other way, matching a message is a workaround, as above: named as one, tested with each version, and failing loudly on a message it does not know.
- A failure about one item stays with that item: it is recorded or shown for that item, and the others go on.
  A pass, a listing or a request over many Clones, Worktrees, Terminals or files never fails as a whole for one of them; the patterns for it are in [ideas/robustness.md](ideas/robustness.md).
- Text from outside is UTF-8 only: a name or path we act on or store is checked where it enters (`check_utf8`, `is_utf8` in `core/utils/text.py`), and that one item refused, or left out and counted, its bytes escaped in the message and never replaced, as that may name another; replacement (`utf8`) is for text only shown, and the content of a Terminal stays bytes.
  Tests of such input use `support.RAW` and the fixture `raw`.
- Secrets never reach logs or messages: the secrets we know, as the token, are hidden wherever text is logged or shown (`core/utils/redaction.py`); a URL is redacted only through its parser, where we hold it as one (`git.without_credentials`, `gui/shared/redaction.ts`); free text is never scanned for what looks like a secret, and a password in a git remote is the user's own, which git's own output keeps.
- The package version stays 0.1.0 until things are reasonably stable; only the API version moves ([ADR 004](decisions/004-server.md)).

## Commits

The subject names an area, then an imperative summary, lowercase after the colon, under about 60 characters (72 at most): `gui: add a header menu for hiding and moving columns`.
Areas: `gui`, `core`, `daemon` (the Daemon, the Server and the API), `cli`, `desktop`, `tests`, `docs`, `build`, `ci`, `assets`, `scripts`; the area is where the change mainly lives.
A change of the API version ends the subject with `(API 0.x)`, or goes in the body.
The body gives the details, wrapped at 100 characters at most.
A fix to a commit of a branch not yet merged goes into that commit, as a `git commit --fixup=<commit>`, folded in by `GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash --committer-date-is-author-date <base>`, so that each commit keeps its date.
Commits whose conflicts were resolved by hand get the date of the rebase: a second `git rebase --force-rebase --committer-date-is-author-date <base>` sets them back, and `git log --format='%ad %cd' <base>..` then shows the same date twice on every line.

A rebase keeps the time of each commit: `git rebase --committer-date-is-author-date master`.
A plain rebase gives every rewritten commit the time of the rebase, so GitHub shows them all at that one time.

## Python

One Python package, for Python ≥ 3.12, with `pyproject.toml` at the repository root and a src layout.
uv manages the environment; `uv.lock` is committed.
During development, `uv tool install --editable .` puts `hephaistos` on the path, following the current code.
Tools: Typer for the CLI (with shell completion), ruff, pyright and pytest.
The Core keeps its dependencies minimal.
FastAPI and uvicorn are regular dependencies.
Text is read and written with its encoding named, UTF-8 for our files and for what git, tmux and systemd print, never that of the locale by default: Ruff checks each call it sees (PLW1514), and the tests each one they run (below).
PLW1514 is a preview rule: `preview` with `explicit-preview-rules` runs it alone of those, though the stable rules then check as in preview too.

## Layout

```
src/hephaistos/
  core/
    config.py     settings: shipped defaults.toml, config files, environment
    serialize.py  entities as JSON, for `--json` and the Server's API
    db/           connection, read and write sessions, schema, raw listings
    registry/     machines.py, filesystems.py, mounts.py, repositories.py, clones.py
    state/        checkouts.py (shared by Clones and Worktrees), clones.py, worktrees.py
    events/       events.py (storage and reading), kinds.py, subjects.py
    observers/    clones.py
    utils/
      errors.py   errors with messages for the user
      ids.py      UUIDv7, hybrid logical clock
      paths.py    XDG directories, per-Machine subdirectory, filesystem type detection
      logs.py     log files: JSON Lines, one per UTC day; records as text
      times.py    points in time as given: `2h` ago, or a date
      git.py      reads facts by running git's commands for scripts; knows nothing about our records
  cli/            one module per subcommand, named like it (clone.py for `hephaistos clone`)
  daemon/{watcher,sync,server}/
  desktop/
  plugins/
```

`tests/test_structure.py` checks what each part imports ([ADR 002](decisions/002-technology-stack.md#components)).
`tests/test_style.py` checks the [style](style.md) that a program can check.
`tests/test_links.py` checks that each link in a Markdown file, and each path under `docs/` named in any file, leads to a file and heading that exist.

`scripts/` holds only what is needed beyond the step it was made for, e.g. running the tests with each tmux version; a script joins it reviewed, by Codex and by Claude, and with a test.
What serves one step, e.g. probes, reproducers and stress drivers, stays in `.agents/scratch/` (the user, 2026-11-28 and 2026-11-30).

## Naming

Core modules about a kind of thing are plural (`clones.py`, `ids.py`), which keeps them apart from variables (`clone`, `id`).
Modules about one thing are singular (`git.py`).
Each entity's dataclass lives next to its SQL.
An operation spanning several modules lives with the entity it mainly concerns.
E.g. adding a Clone takes git facts, a Repository, a Clone and Events, and lives with Clones.

Functions that act are verbs (`add`, `record`, `observe`).
Functions that only return something are named for what they return (`git.status`, `clones.details`, `caused_events`).
Lookups and conversions may be verbs (`get`, `find`, `locate`, `parse_since`, `to_json`).
Predicates read as questions (`is_network`, `shares_history`).
Formatting helpers in the CLI end in `_text` or `_json`.

## GUI

Node comes as a development dependency of the Python project (`nodejs-wheel`), so nothing is installed outside it.
npm, TypeScript (strict), Biome for linting and formatting, and Vitest.
TanStack Query fetches and refreshes data, through openapi-fetch.
Its types are generated from the API's schema, `gui/web/openapi.json`, which the API's schema test records.
`npm run types` also writes what GitHub's Linguist knows of file names (`linguist-languages`, pinned), compactly, for the Explorer's icons (`gui/scripts/linguist.mjs`); neither is in git.
Styles are CSS modules plus one theme file of named values, with no component library so far.
Vite builds into `gui/web/dist/` (not in git), which the Server serves.
`gui/package.json` is one npm package for the GUI and the Desktop, and Electron's app.
What both import lives in `gui/shared/`, a project of its own for Vitest and for `tsc`, by project references: `tsc -b` builds it to `gui/shared/dist/` before the Desktop, which imports that output by its path, the same from `desktop/src/` and `desktop/dist/`; the tests of the Desktop take the source instead (`resolve.alias` in `gui/vitest.config.ts`).
Packages may not run code when installed (`ignore-scripts` in `gui/.npmrc`), so Electron's binary, which its install script would download, comes from `npm run fetch-electron`, after `npm ci`, which empties `node_modules` first.
A merge that changes `gui/package-lock.json` installs nothing in a checkout: the main checkout needs both again before it builds, and its Electron also runs the windows of worktrees.

React's compiler memoizes components and hooks, strictly.
A component or hook it cannot compile, e.g. one against the Rules of React, fails the build and the tests; a test checks that the compiler runs.
So there is no memoization by hand, which lint rejects.
What must stay as it was, e.g. a diff given to the renderer, is held in state, not memoized.

### Workarounds kept

The GUI cleanup (2026-10-22) replaced workarounds by mechanisms of the frameworks.
These stayed after a look, each for its reason; they are not to be proposed again without something new:

- List rows stay our own (`ListTable`): a probe of `Tree` in React Aria 1.21.1 kept cell buttons, middle clicks, details and keys, but a row with `onAction` cannot have its text selected, and restoring that would bend React Aria.
- `GitRevisionPicker` reads `aria-activedescendant`: React Aria exposes no signal for the focused row.
- `useFolding` sets `scrollTop` itself: `scrollIntoView` scrolls other containers, and `scrollTo` in Pierre needs its private position.
- The jump of Find (`useFound` in `Diff.tsx`): our own offset by bounding rects (`getOffsetInScrollContainer` in Pierre is off in WebKit once scrolled), `scrollTo` of the element itself (that of Pierre clamps by stale heights), tried again until in view (Pierre sizes the diff after drawing, and draws again).
- The count of Find (`useFound` in `Diff.tsx`): `isLineRenderable` in Pierre is asked only once the diff has drawn `[data-line]` elements, since before its first render, and as a placeholder far out of view, it says that every line shows; Pierre has no public "rendered" status nor a callback on expanding.
  `UNCOLLAPSED` is passed as `collapsedContextThreshold`, so that our counting and heights follow the rule of Pierre.
- Line heights in px, holding the height of a diff until drawn, the narrow check by `ResizeObserver`, `unsafeCSS`, and paging by `IntersectionObserver`: the API of Pierre offers no other way.
  Whether it has drawn is told by its `[data-line]` elements after `onPostRender` (`onDrawn` in `Diff.tsx`), which it calls also while its highlighters start, drawing nothing.
- Distributing the sizes of a split by double-clicking its sash (`layout/sashes.ts`) reads the elements of dockview, its sashes and how its grid nests them: dockview has no event for it, nor a way to name the split of a sash; `gui/lint/dock-elements.grit` keeps the rest of the GUI to the API of dockview.
- The focus put into the content of a Panel as it becomes active or shown (`layout/focusing.ts`), tried once a frame for a few frames: dockview moves no focus there, still hides the content of an `always` Panel for a frame as it says the Panel became active, and a click on a tab focuses the tab after that.
- The `--icon-lift` translation of icons: the native `text-box: trim-both cap alphabetic` lacks Firefox.
- Reconnecting live updates, and the main process of the Desktop: ours by nature.
- Black patches when dragging the scrollbar of the stacked Diff fast (Electron, dark): content that Chromium has not painted; a background on the scroller, also with `background-attachment: local`, did not help (2026-10-23). Accepted.

Real-browser tests (`*.browser.test.tsx`) guard what these rely on.
Reports for upstream are in [ideas](ideas/gui.md#upstream).

### Dependencies to watch

- `@pierre/diffs` is pinned exactly (1.5.2): young, with frequent releases and sizeable changes.
  Only `components/diff/` imports it, as lint makes sure (`gui/biome.json`), so that what an upgrade may change is there.
  Rather than Dependabot: whenever a step touches the Diff View or `components/diff/`, read its changelog since the pin, tell the user what is new and worth having, and upgrade only once they agree.
  On upgrading, check again what `Diff.tsx` relies on: the variables and attributes of `unsafeCSS`, and `metrics.lineHeight` measured in `DiffScroll`, read only when an instance is made, hence the `key`; with wrapping off, Pierre never measures rows, and a wrong height made rows flicker near chunk boundaries with `gui.code.size = 10`.

## Branches and worktrees

Each step of the [roadmap](plans/roadmap.md) has its own branch, in a worktree of its own.
When Orca runs the session (`ORCA_AGENT_SESSION_ID` is set), a worktree is made with `orca worktree create`, throwaway ones too, so that Orca shows and removes it.
Orca then runs the setup of `orca.yaml`: `scripts/worktree_setup.sh`, which links the worktree's `.agents/scratch/` to the main checkout's, so that what is kept there is the same in every checkout and outlives the worktree; elsewhere, run it once in the new worktree.
A branch with code gets one code review (`/code-review`), once its commits are done and before the user's last test, so that the fixes are tested too.
A worktree is removed only once its branch is merged and the user said so, first by `scripts/worktree_gui.sh remove`.
Then, for one Orca made, `orca worktree rm --worktree current --delete-branch`, which also deletes the branch once merged, and stops the sessions in the worktree, the agent's own too, so it is the session's last step; for any other, `git worktree remove <path>` and `git branch -d <branch>`, from the main checkout.

## A worktree's GUI

`scripts/worktree_gui.sh` shows a worktree's GUI before it reaches main, in a Desktop window of its own.
It builds the worktree, starts a scratch Daemon from it (`scripts/scratch_daemon.sh`) and opens the window, named after the worktree.
Each worktree has one instance, in `~/.cache/agents/hephaistos/wt/<worktree>/`: its home, port and the window's saved Layout stay across starts.
Its first start copies the real database, as one consistent snapshot, and the config files; `--fresh` copies them again, `--empty` starts without data.
The copy keeps this Machine's identity, so an instance must never sync.
Quitting the window stops its Daemon; `stop`, `remove`, `list` and `prune` manage instances.
The window runs the main checkout's Electron, the one binary that AppArmor lets use Chromium's sandbox, so the worktree must have the same Electron version.
The script refuses to run in the main checkout, whose GUI the real Daemon serves.

Agents may build the GUI in any checkout, main included, but never start, stop or restart the real Daemon: they give the user the commands.
In a worktree, they show their work with `scripts/worktree_gui.sh start`, run outside Claude Code's sandbox: there, Electron gets no user namespaces, and what the command leaves running ends with it.
## Tests

pytest tests the Core, with fake plugins standing in for real tools.
`scripts/test_git_versions.sh` runs them with several git versions.
In CI they run with `PYTHONWARNDEFAULTENCODING=1`: Python then warns where text is read or written in the encoding of the locale, for want of another (`EncodingWarning`), which `filterwarnings` makes an error; a run without it, e.g. a local one, does not check that, but each Python process a run starts warns so and fails on it (`tests/conftest.py`).
The tests run in a random order, by pytest-randomly, which names its seed in the header of pytest (hidden by `-q`): `--randomly-seed=<seed>` runs them again in that order.
Tests never reach the files, services, desktop or Daemon of the user, nor other Machines, and end what they start in the teardown of their fixtures: `spawned` for processes, `reaped` for those they leave behind, `keeper` and `systemd_keeper` for Terminals and what is left of them.
They signal a process only through a pidfd held once it is found to be of the test, a child or one whose environment names the run (`signal_own`, `reaped`), never by its ID, which another may have taken.
A process that execs reads with an empty environment until the kernel set up the new program, as one that tmux just started does, so its environment is judged once it reads otherwise.
A fixture that reaches more on purpose, as `systemd_keeper` reaches the real systemd, does so through `monkeypatch`, which pytest undoes before the guards.
The guards (`tests/conftest.py`, `tests/guards.py`) catch accidents, failing the test or the run; they are no sandbox, as an audit hook of Python can be bypassed, and are never loosened to let a test pass.
They miss what a subprocess does but by its environment, writes through a file descriptor or `os.open` with `dir_fd`, a database attached in SQLite, tmux servers of the user under other names, and the Server of the real Daemon where its config sets `server.port = 0`, as its port is not known when the tests start.
A process started with an environment of its own escapes them: build that environment on `os.environ`.
Our loggers log at DEBUG in the tests (`tests/conftest.py`), so that the report of a failed test shows their records at every level, as pytest captures them, locally as in CI; those of other libraries stay at WARNING.
A test that checks the records of `caplog` takes those of the logger it checks, by `record.name`, as others log too.
The report of a failed test also lists each process of the run still running, with the state of each of its threads and the kernel function it waits in, and the stacks of each Python one; and the stacks of the threads of pytest where it runs more than one (`tests/failures.py`).
Each Python process of the run dumps its stacks at SIGURG, as `tests/startup/sitecustomize.py` has it, which `site` imports from `PYTHONPATH`; one started with an environment of its own does not, and one that executes another program no longer does, and ignores SIGURG, as by default.
So a failure seen once, in CI, says where things stood.
pytest keeps the temporary directories of failed tests only (`tmp_path_retention_policy`), e.g. their database and logs, beside the homes that `guarded` makes for each test.
CI puts them outside the checkout (`--basetemp`), where git would take the checkout for the repository of a test that has none, and uploads them when a test fails, one artifact per Python version.
Tests marked `tmux` run real tmux, each on a socket of its own, its server ended afterwards; `scripts/test_tmux_versions.sh` runs them with every tmux minor version since 3.2a, installed from conda-forge by micromamba.
tmux needs its socket, which the Claude Code sandbox blocks: run them outside it.
A script that must act only after a step of the test, e.g. once its Terminal was observed, waits at a `Gate` (`tests/support.py`), a FIFO that the test opens then, never for a time, which a loaded machine can exceed.
Hypothesis generates names, paths, arguments and values, and checks that they reach tmux and the program intact and come back so, with each tmux version.
Tests marked `stress` race processes against each other, e.g. a soak test creating, renaming and killing Terminals at random while another process observes; races show under load, so `scripts/test_under_load.sh` runs them in a loop while the whole suite runs beside them, and CI does so on every push.
Where the systemd user manager answers, a few of them also check the scopes of the Terminals; elsewhere those skip.
Vitest and Testing Library test the GUI, in jsdom.
What only a browser lays out, e.g. what the diff renderer draws, is tested in real browsers: Playwright's Chromium, Firefox and WebKit.
The tests of the List run in each at a device scale of 1.25 too, the scale of the user, where a fraction of a pixel may show as a line: Vitest runs each browser instance as a project, e.g. `browser (firefox, 1.25)`, here with its own `include` and the `deviceScaleFactor` of Playwright.
Vitest passes a run in which one project finds no tests, so `gui/vitest.config.ts` fails when no file matches the pattern of the browser tests.
Those tests guard what we rely on that the renderer does not promise, and looks once wrong and seen only there, e.g. the Explorer's tree.
In CI, a browser test that fails leaves a screenshot of its page and a Playwright trace of its actions, with snapshots of the page, for https://trace.playwright.dev/ (`gui/vitest.config.ts`); CI uploads both.
GUI tests reach no Server: each test answers the requests it expects (`serve`); any other fails, and so does the test, or the next one once it ended.
A View in a test's Panel (`test/view.tsx`) counts how often it draws, so that a test checks it stops once what it shows came (`expectSettled`): a value new on each draw and fed back into what it draws would draw on and on, which nothing else would notice.
They run in a fixed order of answers by default; fuzzed, the same tests run with the stand-in for the Server answering after random delays, so in any order, and every query refetched at random moments, as live invalidations do (`gui/web/src/test/fuzz.ts`).
`scripts/test_gui_fuzzed.sh [rounds [vitest arguments]]` runs them so, each round with a seed of its own, 5 rounds of the jsdom tests by default; a failure names its seed, and `TEST_FUZZ_SEED=<seed>` runs it again, with the same delays as far as the order of the requests does not depend on time.
More rounds give more coverage; CI runs 3 of the jsdom tests and 1 of those in real browsers on every push.
A test that counts what it asks calls `exactRequests()`, which turns refetches at random off for it; one that reads a request finds it by what it asks, not as the last one; one that reads what another answer brings, e.g. a path written with `~`, waits for it.
The Vite dev server proxies `/api` to the Server, but not for Vitest: to the one on `HEPHAISTOS_SERVER_PORT` if set, e.g. 8299 for a scratch Daemon, so that a change shows there without a build.

While working, run the tests of the files changed and the linters; run the whole `npm run check` once, right before a commit, since it starts many workers and real browsers.
Vitest runs one at a time in a checkout (`gui/vitest.config.ts`): two would clash on the cache of the browser tests, so a second waits, saying so, until the first ends.
A Vitest that keeps running, in watch mode or from an editor, holds the checkout until it ends: the others wait for it all along.
A change to the GUI is checked where it shows: browser tests for what only a browser lays out, headless Chrome against a scratch Daemon for how a View looks and behaves, the Desktop for its window and keys, and a tour before and after for changes to styles.
