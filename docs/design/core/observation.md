# Observation

How the Core observes Checkouts and turns what changed into State and Events ([ADR 003](../../decisions/003-core.md)).
The Watcher runs it ([Watcher](../daemon/watcher.md)).

## Observers

An observer observes one kind of thing.
It takes a snapshot, and the State compares it with what is stored, writing the changes and recording their Events.
Observers know nothing about timing.
Each observation updates `observed_at`; rows and Events change only when something changed.

## Clones

The first observer is `clones` (git), which also finds the Clones' Worktrees.
Names from git are acted on and stored as they are, so they must be UTF-8 ([development](../../development.md#principles)).
A Clone whose branches, upstream or remotes are not fails, saying which; so does a Worktree whose upstream is not.
A Worktree whose path or name in git (of its directory in `.git/worktrees`) is not UTF-8 is left out, its row as it was, and the pass says so as one of its problems ([Watcher](../daemon/watcher.md#failures)); so are the pushes to a remote-tracking branch whose name is not.
The Worktrees come from `git worktree list --porcelain`, read by one reader (`worktree_list` in `core/utils/git.py`) whose fields end at a LF alone, as git writes them, so a path may hold a CR or U+2028; one holding a LF is not supported until the oldest git we run has `--porcelain -z` (2.36).
Text from git only to show, as the messages of its reflogs and commits and its lock reasons, has `�` for bytes that are not UTF-8; an error of git names them escaped, as `\xff`.
The second, `terminals`, asks the Keeper ([terminals](terminals.md#observing)); the Watcher runs both in each pass.
git runs outside any transaction, for several Clones in parallel, each command with a timeout (`git.timeout`).
Each git runs in a session of its own, so in a process group of its own, which what it starts joins, e.g. an alias, a hook or a credential helper, and without a terminal, on which a prompt would stop it until its timeout.
A command past its timeout is stopped with its whole group: asked to stop (SIGTERM), on which git removes its lock files, and killed (SIGKILL) if anything of the group still runs five seconds later.
One stuck even then, e.g. in a call to a hung filesystem, ends once that call returns; the caller waits for it one second more, then goes on with a warning, and does not wait for it again.
A git is stopped so too where its caller gives up, e.g. on Ctrl+C, which no longer reaches it, or on enough of its output, also once git itself ended; once git ended by itself and its output was read to the end, what it left in its group runs on.
Other commands that hephaistos runs and waits for, e.g. `ps` and `systemctl`, run so too.
Then one write session stores the results, keeping any State another process observed meanwhile.
Commands run with `GIT_OPTIONAL_LOCKS=0`, so they never block the user's own.
git prints commit messages in UTF-8, as we decode its output, whatever the repository or the user set (`-c i18n.logOutputEncoding=UTF-8`).

## Conditions

Conditions come from comparing State:
- `missing` and `found`;
- `failed` and `recovered`; while missing or failed, the rest stays as last known;
- branches created or deleted;
- remotes changed.

Status counts, head and upstream only update State.
File names are not stored: Views of files ask the Machine's Server live.

## Git activity

Git activity comes from git's reflogs (`git log --walk-reflogs`).
Each Checkout has a cursor per reflog: the last entry read, by its time and a digest, so that expiry does not move it.
If its entry is gone, reading continues after its time.
The first read starts at the end, as `clone register` observes right away.
On an unborn branch, where git cannot list the HEAD reflog, it starts after the time of the first read, by git's clock.
With `clone register --import-history`, it starts at the beginning.
A Worktree found later starts at the beginning, as all of its reflog is new.

HEAD's reflog gives:
- `committed`, also for amends (with the commit they replace), cherry-picks, reverts and `am`;
- `merged`, `pulled`, `rebased`, `reset` and `branch_switched`;
- `head_moved`, with git's message, for what we cannot name.

A `committed` Event carries the message's body from the commit, which the reflog lacks, so the Event outlasts the commit.
A rebase folds into one Event; while one is in progress, it waits.
Resets that do not move, e.g. by `git stash`, are skipped.

Remote-tracking reflogs give `clone.pushed`; fetches are skipped.
A new branch's reflog gives its creation time and start, or shows that it was renamed (`clone.branch_renamed`, instead of deleted and created).

Reflog messages are git's text, stable in practice but unspecified; tests pin them with real git.
Bare repositories keep no reflogs by default.
A Checkout without a HEAD reflog, as a bare Clone, gives no HEAD activity, although git would read the reflog of its branch instead.

## Activity

A Checkout's activity (`active_at`, "active" in lists) is when HEAD last moved.
It is the time of the newest HEAD reflog entry read, from `head_log`, by git's clock; unknown without a reflog.
A Repository's activity is the latest of its Checkouts'.

## Viewing

Views show stored State with its age.
`--refresh` observes first, in a separate write session.
Views also observe first, saying so, when git knows a Checkout that the record misses, e.g. a Worktree not observed yet.
