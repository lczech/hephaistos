hephaistos is a personal application for managing repositories, checkouts, machines, terminals and agents, which we build together, step by step.

Use the terms defined in [docs/glossary.md](docs/glossary.md) consistently in code, GUI and docs; in docs and code comments, defined terms are capitalised; in what users read (GUI, CLI output, messages), they are lowercase, except the name of a View where it names that View.
Write all text as [docs/style.md](docs/style.md) says, and fix text that breaks it where you work.

**Context and problem**

I use Ubuntu and VS Code on my laptop, an always-on remote machine over SSH, where agents and other tasks run unattended, overnight too, and several computer clusters, over VPN and SSH, running work via SLURM. A repository may have clones on several of these, plus git worktrees for parallel tasks. Starting work means opening an editor, terminals and a file manager by hand, and finding agents, terminals and later scheduler jobs again.

I want one extensible GUI that helps me launch, resume, and oversee this work.

**Desired experience**

Eventually, the application should provide:

- Views by repository and by machine.
- A launcher for editor, terminals, and file manager at the correct checkout.
- An overview of running and detached terminals and agents, with reconnect actions.
- Agent attention indicators: working, waiting for input, ended, failed, or unknown.
- A persistent “since you last checked” inbox and morning summary.
- Branch and working-tree status for each checkout.
- Embedded terminal tabs, followed by file browsing, previews, and possibly editing.
- An Android-accessible interface for checking progress and interacting with remote terminals and agents.

Each step should be useful on its own, without the whole becoming a complete IDE.

**Architecture**

Decided in [docs/decisions/](docs/decisions/):

- [001 Data ownership and sync](docs/decisions/001-data-ownership.md): every Machine keeps a full copy of all data and syncs with its Peers; each Machine alone writes its own State and Events. An always-on Machine is special only in being reachable (overnight collection, phone access).
- [002 Technology stack and components](docs/decisions/002-technology-stack.md): Python Core library with CLI and a per-Machine Daemon (Watcher, Sync, Server); TypeScript/React GUI with dockview panels, xterm.js and Monaco; Electron desktop shell; SQLite; tmux keeping Terminals alive; plugins for Agents, Terminals and Launchers.
- [003 Core foundations](docs/decisions/003-core.md): package layout, setup, conventions (UUIDv7, hybrid logical clock), first tables, observers and the first CLI.
- [004 Server](docs/decisions/004-server.md): listening on localhost only, reached through SSH; a token per Machine; the API returns the CLI's JSON, with a major and minor version.
- [005 GUI](docs/decisions/005-gui.md): Views by kind and parameters, placed in dockview Panels and Groups only by `layout/`; addresses; the Layout saved per browser; live invalidations; Workspaces later.

How things work on these is described in [docs/design/](docs/design/), in a directory per part, as in the source: [core/](docs/design/core/), [daemon/](docs/design/daemon/), [cli/](docs/design/cli/), [desktop/](docs/design/desktop/) and [gui/](docs/design/gui/); tools, layout and tests in [docs/development.md](docs/development.md). A decision that changes goes in its ADR; how something works or looks, in the matching design doc, one sentence per line, in the same commit as the code. A plan for later goes in an ADR only where it shapes a decision.

Plans and ideas are tracked too. [docs/plans/roadmap.md](docs/plans/roadmap.md) lists the steps; it is edited on master only, also when a branch merges. The plan of a step being worked on is `docs/plans/<step>.md`, on its branch; once the step merges, its decisions are in the ADRs and design docs, and the plan is deleted. [docs/ideas/](docs/ideas/) holds what is wanted but not planned, one file per area; raise an idea when its step is planned, and move it into the plan then. Ideas may be added on any branch; a session on a branch reads those of master in `/home/lucas/Repos/hephaistos/docs/ideas/`. `.agents/scratch/` (not tracked) is only for prototypes, scripts and output that can be made again. Claude memory holds only pointers to these.

Keep interfaces and process ownership separate: closing or crashing the GUI must not terminate managed work. Each Machine should remain usable when other Machines are unreachable. Disconnected Machines should show timestamped last-known information.

Desktop actions must execute on the intended Machine and, where necessary, in its graphical user session. A web interface can request these through the authenticated Server on that Machine; it cannot directly launch arbitrary desktop applications by itself.

**Domain model**

Defined in [docs/glossary.md](docs/glossary.md). In short: a **Repository** (registered, git required) has **Checkouts**: registered **Clones** and their observed **Worktrees**, on **Filesystems** seen by **Machines**; Machines run our **Daemon**, **Terminals** and **Agents**; **Events** record what happened.

A Terminal and an Agent are different things. Do not assume Agents from editor extensions and from the CLI are interchangeable or automatically discoverable. If possible, an overview should list _all_ Agents of all Providers (e.g. Claude Code, Codex), on any Machine, from the CLI or an editor.

**Reference project**

A colleague’s [relay-terminal](https://github.com/genomewalker/relay-terminal) (macOS-only, with a custom remote daemon) is design inspiration: durable remote session identities, structured agent events, machine/workspace/session navigation, and its “since you last checked” inbox. It has no license yet: copy none of its implementation without permission. Its sister plugin repositories describe experimental or unreleased features.

**How we work**

The steps are in [docs/plans/roadmap.md](docs/plans/roadmap.md). Each has its own branch and worktree ([how](docs/development.md#branches-and-worktrees)), a commit per part, with tests; stop where agreed with the user, with a short summary and how to try it. The user reviews the commits, which may still be reworked, before they are merged onto master.

Ask only about missing information that materially blocks progress, and make reasonable reversible choices otherwise. Verify meaningful behaviour rather than producing a large scaffold or speculative abstractions.

Work from evidence: a claim about how something behaves rests on its source, its documentation or a run that shows it; say where it is unconfirmed. Use each framework and library as its documentation intends ([principles](docs/development.md#principles)); before working around one or replacing a part of it, find its native way. Code already in the repository is no evidence of the native way: it may be a workaround itself, which spreads when copied; look up what the library offers for the job, in its docs and its installed types or source, before writing code. A workaround, and a review finding that points to a native way, go to me before anything is done about them.

Fix causes, not their effects: for a bug or a review finding, name its cause before proposing a fix. A fix that handles an effect instead, such as a retry, a wait, a special case, a looser test or a note in the docs, says why the cause cannot be fixed, and goes to me first. A review names the cause of each finding.

Never start, stop or restart the user's Daemon; give them the commands.
Run `hephaistos setup` only with `--no-daemon --no-desktop`, and never `daemon install|uninstall` or `desktop install|uninstall`: whatever `HEPHAISTOS_HOME` says, they replace the user's systemd unit and desktop entry, and restart the Daemon. To show work in a worktree, use `scripts/worktree_gui.sh` ([how](docs/development.md#a-worktrees-gui)).

**Working with me**

- I am not a frontend expert: leave build tooling to yourself, but show the plan first, and ask about decisions that are costly to change (e.g. a component library).
- Tell me when I use a term of the glossary, or another word (Java for JavaScript), wrongly: say what it means and which fits, then go on with what I meant.
- "heph" means hephaistos in chat only; code, messages and docs say `hephaistos`.
- On master, commit only when I ask; never amend unasked. Add files by name: never my untracked files (`TODO.md`, `extern/`, `tmp/`) or the placeholder dotfiles in the root (`.bashrc`, `.claude/`, `.mcp.json`, `.vscode` and the like). Commit messages follow [docs/development.md](docs/development.md#commits).
- I run hephaistos as `uv tool install --editable .` from the main checkout, so my Daemon runs its working tree: when a commit adds a dependency, tell me to run `uv tool install --reinstall --editable .` before `hephaistos daemon restart`.
- The main checkout's `gui/node_modules` and `gui/web/dist/` stay as they were installed and built: when a merge changes `gui/package-lock.json`, it needs `uv run npm --prefix gui ci && uv run npm --prefix gui run fetch-electron` before a build; `ci` alone leaves no Electron ([why](docs/development.md#gui)).
- Leave the tools installed on my laptop alone: the system Node stays; the GUI takes Node from the project (`uv run npm --prefix gui …`).
- Keep the shell at the root of the checkout, never in `gui/`: a session there gets empty sandbox placeholders (`.mcp.json`, `.claude/…`) that break Biome and the commit hook; if the lint fails on them, remove them.
- For a scratch Daemon: `SCRATCH_HOME=~/.cache/agents/hephaistos/scratch-home scripts/scratch_daemon.sh start|stop` (port 8299; it finds its own processes by their `HEPHAISTOS_HOME`). Never `pkill -f`, nor kill by a bare `pgrep -f` pattern: it matches my processes, and the command line of your own shell too.
- Spare the laptop: tests of the files changed while working, the full GUI check once before a commit, never several full runs in a row, and no more GUI builds than needed.
