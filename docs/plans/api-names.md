# API names

The step of the names that the API, its WebSocket messages and the database carry, where tools have established ones.

## Problem

Sweeps on 2026-11-27 found names we invented where a tool has its own; the user decided to use the established ones.
The names inside the code were renamed on master then; those left are sent between the Daemon and its clients, or stored as columns, so renaming them changes the API and the database schema.

## Decisions

- The renames, in the API, the WebSocket messages, the database, the code, the CLI output and the docs alike:

  | Ours | Established | Where | Source |
  |---|---|---|---|
  | `history` (of a Screen) | `history_limit` | stream message `screen` | tmux `history-limit` |
  | `everywhere` | `all` | query parameter of `/api/history` | `git log --all` |
  | `until` | `until_commit`, repeated, one commit each | query parameter of `/api/graph/lines` | git `--until` takes a date, as `/api/events` does |
  | `active` | `active_state` | `/api/daemon`, `daemon status` | systemd `ActiveState` |
  | `dropped` | `discarded` | stream message | tmux `control_discard_pane` |
  | `hints` | `invalidate` | live message; "invalidation" in docs and code | Redis client-side caching; TanStack Query `invalidateQueries` |
  | `changed` | `unstaged` | column of `state_clones` and `state_worktrees`, API key | `git status`: "Changes not staged for commit" |
  | `conflicted` | `unmerged` | likewise | `git status`: "Unmerged paths"; porcelain v2 `u` |
  | `original` | `orig_path` | API key of a changed file | porcelain v2 `<origPath>` |
  | `removed` (lines) | `deleted` | API key of a changed file | `git diff --numstat`: added and deleted lines |
  | `worktree` (status letter) | `working_tree` | `Entry.worktree`, `FileEntryJson.worktree` | `git status`: "the status of the work tree"; our Worktree is another thing |
  | `program_pid` | `tpgid` | column of `state_terminals`, API key | POSIX `tcgetpgrp`, `ps -o tpgid` |
  | `lost_because` | `gone_because` | column of `state_terminals`, API key, stream message `gone` | none; it is also set for an ended Terminal, which was never lost |

- The stream message `ended` takes the keys of `TerminalJson`: `exit_status`, `exit_signal`, `ended_at`.
- `exit_signal_name` beside `exit_signal`, in `TerminalJson` and `ended`: the name of the signal, e.g. `SIGTERM`, by `signal.Signals` of the Daemon, so of the Machine the Terminal ran on, as numbers differ between Linux and macOS; `null` for a number Python does not name, e.g. SIGRTMIN+1.
  The GUI drops its own table of names in `gui/web/src/views/terminals/status.ts`.
- `gone` carries only the status, `closed`, `closing`, `ended` or `lost`, with `gone_because` for an ended or lost one: `{"gone": "ended", "gone_because": "server"}`; the value `screen` goes, and the GUI takes its text from `gone_because`.
- `noticed_at` keeps its name: when the session was found gone, not when it went.
- Screen keeps its name, defined in [terminals](../design/core/terminals.md) as what a fresh terminal emulator shows of a Terminal, with the history above it; `ended`, `lost`, `closing` and the Terminal statuses keep theirs.
- The API goes up by one from 0.38 with each commit that changes it, as ADR 004 numbers any change before 1.0 and earlier branches did; no old names are served beside the new ones.
- The schema goes from 5 to 6; no migrations in the code, as ADR 003 decided.
  The only database to keep is that of the laptop of the user; scratch and worktree homes are set up again by `setup --reset --no-daemon --no-desktop`.
- A one-off script in `.agents/scratch/api-names/`, not committed, brings that database to schema 6: a backup by `VACUUM INTO`; in one transaction, `ALTER TABLE … RENAME COLUMN` for the 6 columns, and the schema version and hash; then the integrity check, the foreign keys, the row counts before and after, and the tables, columns and indexes against those of a fresh database of schema 6.
  It refuses while a Daemon or another process has the database open, and runs first on a copy, with a dry run that changes nothing.

## Parts

Each part renames one subject through all layers at once (database, API, CLI, GUI, design docs), so that each commit is whole and its tests pass.

1. Done: the git status names, `unstaged`, `unmerged`, `orig_path`, `deleted`, `working_tree`; schema 6, API 0.39.
2. Done: the Terminal names, `tpgid`, `gone_because`, `exit_signal_name`, `ended` with the keys of `TerminalJson`, `gone` without `screen`; API 0.40.
3. Done: the query parameters and keys, `all`, `until_commit`, `active_state`; API 0.41.
4. Done: the stream and live messages, `history_limit` (the setting `terminals.history_limit` too), `discarded`, `invalidate`, with ADR 005 on invalidations; API 0.42.
5. Done: the glossary names none of them; Screen was defined in `docs/design/core/terminals.md` already.

Then the one-off script, tried on a copy of the database of the user; a review by Codex of the branch, and its findings fixed.

## At the merge

The Daemon of the user runs the working tree of master, so the database changes only as the branch merges: the user stops the Daemon and the GUI, merges, runs the script, builds the GUI of the main checkout, and starts both again; the commands come then.
