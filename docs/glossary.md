# Glossary

The domain terms used in code, GUI and docs. Use the preferred term and avoid the listed alternatives.
The only tool named here is git, because its model is part of our domain. Everything else is described by its role.

In docs and code comments, defined terms (Core terms, Components, Later) are capitalised, including plurals, to set them apart from everyday words. Supporting terms stay lowercase. What users read (the GUI, the CLI's output and help, error messages) uses all terms lowercase, as ordinary English does; only a View's name keeps its capital where it names that View: "the Status view", a tab's title, the "+" menu.

## Core terms

| Term | Definition |
|---|---|
| **Repository** (repo) | A logical git repository: the unit you register. It spans all its Checkouts on all Machines. |
| **Checkout** | A git working tree of one Repository, at a path on a Filesystem: a Clone or a Worktree. Umbrella term; there is no Checkout record of its own. |
| **Clone** | A Checkout that owns its `.git`. Registered by the user, so part of the Registry. |
| **Worktree** | A Checkout linked to a Clone via `git worktree`. Found by observing its Clone, so part of State; identified by its Clone and git's name for it, which survives moves. |
| **Branch** | A named line of commits, in the usual git sense. Each Clone has its own copies, which can diverge. Worktrees share their Clone's Branches. For now, a Branch is part of a Checkout's State: current Branch (or detached HEAD), ahead/behind its upstream, and whether the working tree is dirty. |
| **Revision** | What a comparison is from or to: a commit as git names it (a hash, Branch, tag, `HEAD`, `main~2`), or the index (`index`, what is staged) or the working tree (`working-tree`). The names `index` and `working-tree` win over a Branch or tag of that name, which its full name (`refs/heads/index`) reaches. |
| **Machine** | A computer where processes run, with its own copy of our data. Each login node or free node of a Cluster is its own Machine. Its chassis is what kind of computer it is, as systemd names it: `laptop`, `server`, `vm`, … |
| **Filesystem** | A set of paths that resolve to the same files on every Machine that sees it. By default, each Machine has its own. A shared cluster filesystem is one Filesystem, seen by many Machines. |
| **Cluster** | A named set of Machines, used only for grouping and filtering. A Machine may belong to several Clusters. |
| **Link** | A declared sync connection: Machine A syncs with Machine B, reaching it via SSH target T. Directed: A opens the connection. Part of the Registry; its State (written by A) records the last attempt, last success and last error. All Machines and Links form the network. |
| **Terminal** | A persistent shell on a Machine, with a stable ID. It survives closing the Terminal emulator that shows it. Kept alive by the Keeper (currently tmux). |
| **Terminal emulator** | A program that displays a Terminal: an external app (e.g. GNOME Terminal, opened via a Launcher) or our embedded one, in a Panel. Always written in full. |
| **Provider** | Agent software, e.g. Claude Code or Codex. |
| **Agent** | One instance of a Provider with its own conversation, ID and transcript. Attributes: Provider, Machine, working directory, front end (Terminal or editor extension), the Terminal it runs in (if any). It outlives its process (the transcript stays on disk and can be resumed). Attention state: working / waiting for input / ended / failed / unknown, marked as reported or inferred. |
| **Launcher** | A way to open something (directory, files, Terminal, URL) in a tool on a Machine, in its graphical session. Categories: editor, file manager, Terminal emulator. |
| **Event** | A timestamped fact about any entity. It records its origin Machine, how it was captured (Watcher, our own action, Provider hook), and whether it is reported or inferred. The inbox and summaries are built from Events; they are not entities. |
| **State** | What is currently true on a Machine: Checkouts' git status, Worktrees, Terminals, Agents. Observed by that Machine's Watcher (or a CLI run); a newer reading replaces the older one. Qualify other uses ("attention state"). |
| **Registry** | The user's declarations that no Machine can derive: Repositories, their Clones, Clusters, Links, inbox read position, settings. Any Machine may change it; synced between Peers. See [data ownership](decisions/001-data-ownership.md). |

## Components

Our own software parts; see [technology stack](decisions/002-technology-stack.md).

- **Core**: the library holding all logic. Not a process.
- **CLI**: the command-line client, `hephaistos`.
- **Daemon**: the background process on a Machine, `hephaistos daemon run`. It runs the parts enabled there, or a single pass of them (one-shot mode):
  - **Watcher**: observes this Machine and records State and Events, on a timer and on request.
  - **Sync**: exchanges data with Peers.
  - **Server**: HTTP/WebSocket access for GUIs; also serves the GUI files.
- **GUI**: the React app; **Desktop**: the Electron shell around it, `hephaistos desktop open`.
- **Peer**: the Machine at the other end of a Link.

## Supporting terms

Vocabulary used consistently, but not stored as entities.

- **Directory**: any directory on a Filesystem. A Checkout is a directory. The GUI calls it a folder, as file managers do.
- **Working directory**: the directory a process (Terminal, Agent) runs in. It may lie inside a Checkout.
- **Subject**: what an Event is about: a Machine, Filesystem, Mount, Repository, Clone or Worktree, named by its name or its path.
- **View**: what a Panel shows: its kind (e.g. Daemon, Events, a Repository table, a Terminal) and parameters (e.g. which Terminal).
- **Panel**: a tab in the GUI showing one View. It can be dragged into another Group, or beside one to split it.
- **Preview**: a Panel that the next preview opened into its Group replaces, until it is kept, e.g. by a double-click on its tab; its title is in italics.
- **Group**: an area of the GUI's window showing one of its Panels at a time, chosen by their tabs. Groups lie side by side or stacked.
- **Layout**: the arrangement of the GUI's Groups: where they are and their sizes. Each Workspace uses one; at first, all use the same one. Kept between sessions.
- **Token**: the secret a client sends to a Machine's Server; `hephaistos daemon token` shows it.
- **Keeper**: what keeps Terminals alive, holding their processes and output while nothing shows them; currently tmux. A backend of the Core, not a plugin.

GUI design words for elements and states (link, button, toggle, picker, row; hover, focus, on, marked; fold, collapse) are lowercase and defined in [interaction](design/gui/interaction.md#words).

## Later

- **Project**: a possible grouping of several Repositories (e.g. code, paper, analysis).
- **Workspace**: the Panels shown in its Layout, as a set the GUI switches between in one window, e.g. one per Repository. Kept between sessions, per device.
- **Scheduler**: a job system such as SLURM. Machines can submit to it.
- **Job**: work submitted to a Scheduler. It runs on Machines the Scheduler chooses.
- **Automation**: a saved prompt with a Provider, a target (Machine, plus a Checkout, a new Worktree or no directory) and a trigger (time-based, later also Events). Each run is an Agent, interactive in a Terminal or headless. Part of the Registry; run by the target Machine's Daemon.

## Relationships

```
Repository 1──* Clone 1──* Worktree          (both are Checkouts)
Checkout *──1 Filesystem *──* Machine *──* Cluster
Machine 1──* Terminal ──(working directory)──> Directory
Machine 1──* Agent ──(working directory)──> Directory
Provider 1──* Agent *──0..1 Terminal (runs in)
Machine 1──* Link *──1 Machine (syncs with)
Event ──> any entity
```

## Identity

Every entity and Event has a stable, globally unique ID assigned by us. IDs never rely on git hashes, paths, hostnames, window titles or PIDs alone.

A Machine gets its ID when our software first runs there; its hostname only helps to recognise it.

Adding a Clone to a Repository:
- The Core reads the Clone's root commits and remote URLs. A match with an existing Repository is a *suggestion* that the user confirms. With no match (or no commits yet), the user picks a Repository or creates one.
- Worktrees belong to their Clone's Repository (`git rev-parse --git-common-dir`) and appear by observing the Clone.
- Clones created by the app are assigned directly.
- Forks share root commits and therefore match as the same Repository unless the user splits them.

## Avoid

| Avoid | Use |
|---|---|
| computer, host, system | Machine (hostname is only an attribute) |
| server (for machines) | Machine. "Server" means only our Server component |
| service (for our processes) | Daemon, or the specific part (Watcher, Sync, Server) |
| aggregator, collector, hub | Sync; "always-on Machine" for its role |
| remote / local as types | Machine. Use remote/local only as relative adjectives |
| project (for now) | Repository |
| bare "state" for attributes | qualified, e.g. attention state (bare State is the data category) |
| state machine | transition function; what it moves between is a status or attention state |
| bare "session" | Terminal or Agent ("session" stays free for later, e.g. GUI sessions) |
| terminal session | Terminal |
| terminal (for the app showing it), emulator | Terminal emulator |
| agent session, conversation, chat, thread | Agent (a Provider's "session ID" is the Agent's provider ID) |
| agent (for the software) | Provider |
| node | Machine (except "login node"/"compute node" in cluster context) |
| storage, volume, disk | Filesystem |
| connection (for the declared record) | Link. "Connection" means the live network connection |
| routine, scheduled task, cron job | Automation ("schedule" only for its time-based trigger) |
| tool names (VS Code, tmux, SLURM, …) | Provider, Terminal, Launcher category, Scheduler, … (git excepted) |
