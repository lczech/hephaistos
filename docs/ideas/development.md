# Ideas: how we build it

## Transition functions

Agreed 2026-11-08 as a suggestion to explore, not a decision.
Where a status changes from a stream of signals, write it as a pure transition function, `(previous, signal) → next`, over a discriminated union in TypeScript or a `match` in Python.
Side effects (timers, sockets, writes) stay outside and only feed signals in.
No XState, no Redux, and no store for the whole app: the snapshots and Events of [ADR 001](../decisions/001-data-ownership.md) stay as they are, TanStack Query holds the answers of the Server, and dockview holds the Layout.
Adopted per feature, with nothing to migrate.
The rules sit in one place that tests can reach, and recorded signals can be replayed, while State stays observed rather than folded from Events.
Candidates, in order: Agent attention ([Agents](agents.md#attention)), the attach stream of the Terminal View, the Links of Sync ([machines](machines.md#sync)).
Say "transition function", and call what it moves between a status or an attention state, never "state machine" ([glossary](../glossary.md#avoid)).

## The installation of the user

A separate live Worktree on master as the source of the installed tool, so that the Daemon of the user does not run work in progress.

## Native ways

Found 2026-11-24 by an audit on the terminal-view branch: mechanisms of our own where a library has its own way.
Each is checked against the source again before its change, as the files may have moved.

- TanStack Query: most query functions ignore the `signal` they get, the page loop of `useDiffs` in `gui/web/src/api/queries.ts` too; passing it to `api.GET` cancels what is no longer wanted.
- systemd: the unit (`daemon/unit.py`), `cli/browse.py` and the Desktop (`gui/desktop/src/connecting.ts`) poll until the Daemon or the Server answers; `Type=notify` with `READY=1` once the Server listens would tell them, on the systemd path only.
- `systemctl --user show-environment --output=json`, from systemd 250, would replace the parser of `$'…'` in `core/utils/scopes.py`; older systemd (239 on RHEL 8) still needs the parser.
- Starlette `StaticFiles` instead of the own `/assets` route in `daemon/server/web.py`: it checks for traversal and gives ETag, 304 and HEAD; a small subclass adds Cache-Control.
- `PRAGMA busy_timeout` in `core/db/sessions.py` repeats the `timeout` of `sqlite3.connect`.
- `desktop/launch.py` spawns `setsid` and polls `waitpid`; `subprocess.Popen(start_new_session=True)` and `wait(timeout=…)` do the same, unless posix_spawn had a reason.
- Tests wrap coroutines in `asyncio.run(asyncio.wait_for(…))` (32 places, e.g. `tests/daemon/test_worker.py`, `test_main.py`); the anyio pytest plugin, already installed, runs them as tests of their own.
- Click and pydantic: a re-prompt loop in `cli/tty.py` is `typer.prompt(type=click.IntRange(1, n))`; the merge of `$defs` in `daemon/server/app.py` is `TypeAdapter.json_schemas`; options parsed in the body of `cli/files.py` and `cli/log.py` take `typer.Option(parser=…)`; the pager in `cli/tty.py` is partly `click.echo_via_pager`.
- dockview `adjacentGroupInDirection` against our geometry in `layout/beside.ts`; the centre point may differ in uneven layouts, so check its tests first.
- Small ones: the own store of `layout/tooltips.ts` against `createAtom` of `@tanstack/react-store`, as `notice.ts` uses; `listText` in `text.ts` against `Intl.ListFormat`, unless it must match the CLI.

Found 2026-12-02 by an audit of parsing on the ci-fixes-2 branch; not urgent, as none shows a fault in what we write and read:

- The status file of the Daemon (`daemon/status.py`) checks its JSON field by field, as a `TypeAdapter(Status).validate_json(strict=True)` would; but it takes an integer duration and a missing key with a default, writes `Z` for UTC, reads fewer forms of ISO dates, and refuses a lone surrogate escaped in a message, so the keys required and the dates taken are settled first.
- The constraints of settings (`AtLeast`, `Matches` and their checks in `core/config.py`) are `Field(strict=True, ge=…, allow_inf_nan=False, pattern=…)` of Pydantic, leaf by leaf; layers, sources, suggestions and messages stay ours, a `pattern` searches where we match whole, and lax coercion would take `yes` for a boolean.
- `components/diff/lines.ts` and `height.ts` read the hunks of a patch that `getSingularPatch` of `@pierre/diffs` already parses; but its counts include gaps, it refuses a patch without file headers, which tests give, and its root export would load the renderer before a diff shows, so the cost of loading it is measured first.
- `RegExp.escape` (Chrome 136, Firefox 134, Safari 18.2) escapes more than `escapeRegExp`, e.g. `abc` as `\x61bc`; it needs the types of TypeScript and a baseline of browsers decided, and no polyfill of our own.

## Coverage

Agreed 2026-11-25 as an idea for later: coverage.py with branches, reported in CI without a minimum to pass, to show the code no test runs.

## Tests in parallel

Agreed 2026-11-28, on the git-timeouts branch, as a step of its own: the Python tests across all cores, by pytest-xdist (`-n auto`), as a full run takes about 11 minutes, and `scripts/test_git_versions.sh` that for each version.
First check that the tests can run side by side: the guards, which find what a run leaves by its name in the environment (`guards.RUN_VARIABLE`) and must see each worker as part of the run; ports taken by `free_port`, which another worker may take in between; the commit-graph files written in the background, which `commit_graph.settle` waits for in each process; and the tests marked `stress`, which load the Machine on purpose.
`scripts/test_under_load.sh` already runs suites beside each other, so most tests cope with that; those that do not are found by runs with `-n` and fixed at their cause, not by marking them serial.
