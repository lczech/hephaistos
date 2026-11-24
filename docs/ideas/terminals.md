# Ideas: Terminals

For the Terminals work and after it ([roadmap](../plans/roadmap.md)).
Terminals in the Core and the CLI are done ([terminals](../design/core/terminals.md)); the stream and the Terminal View are planned on the branch `terminal-view` (`docs/plans/terminal-view.md`); what follows is for the steps after them.

## Next: the stream and the View

Planned and built on the branch `terminal-view`, in [its plan](../plans/terminal-view.md).

## The Terminal View

- Find in Terminals: see [Views](views.md#find).
- Restarting an ended command Terminal: its command again, in its directory, with its name (user, 2026-11-13: later, as an action of the View, maybe also `terminal restart`).
- Hints for attention on the tab of a Terminal View, decided once for all of them, with [Agents](agents.md) (2026-11-20): the bell; progress bars of programs (OSC 9;4, `@xterm/addon-progress`); the status a program reports (OSC 7501, `@xterm/addon-program-status`).
  Also a marker on the tab of a Terminal whose program finished while its tab was not shown, gone once it is shown again (user, 2026-11-24), as VS Code, Konsole and tmux (`monitor-activity`, `monitor-bell`) have, to confirm; control mode can report a changed value, e.g. the running command, by itself (`refresh-client -B`, to confirm), so it needs no polling. To design with the decorations of tabs of the file-view branch.
- Programs reading the clipboard (OSC 52): refused for now, as anything printed in a Terminal could read it; maybe later by asking each time, as kitty does (2026-11-20).
- A file dropped onto a Terminal View on another Machine: a local path means nothing there, so a drop would upload the file instead (2026-11-23; the paths of local drops in the Desktop are in the plan of the Terminal View).
- The command history of each Terminal, so that Up in a restored Terminal shows its own commands (user, 2026-11-20): e.g. `HISTFILE` per Terminal, appended at each command; it depends on the shell, and is best decided with the history kept across reboots, below.

## From xterm.js

The user wants these (2026-11-26):

- Marks in the overview ruler beside the scrollbar: the hits of a find, and with shell integration (OSC 133) the start of each command, with keys to jump between commands, as the terminal of VS Code does.
- Paths in output as links, e.g. `src/x.py:42` in an error, opening in the File View or the Explorer: a link provider of xterm.js, beside the web links.
- Progress that programs report (OSC 9;4, e.g. systemd and some build tools) in the tab and the Terminals View, by `@xterm/addon-progress`.
- A screen saved as text or HTML (`@xterm/addon-serialize`), e.g. the last screen of an ended Terminal (see History kept across reboots below).

## From tmux

The user wants these (2026-11-05):

- Memory and CPU per Terminal from its own systemd scope, shown in the GUI; limits (`MemoryMax`) for Agents. The user is keen: offer it at the end of the Terminals work.
- Images in Terminals: `allow-passthrough`, and `@xterm/addon-image` for Sixel and the iTerm2 protocol. tmux keeps no images in its history, so they are gone after attaching again; control mode passes them to xterm.js live, but tmux does not know the space they take.
- History kept across reboots, by `pipe-pane` or by `capture-pane` snapshots now and then, with limits on size and rotation.
  At least the last screen of an ended Terminal, which no longer changes, saved once as it ends: now a reboot loses it, and its row only says how it ended (2026-11-13).
- `alert-bell` and `monitor-silence` as hints for attention, with [Agents](agents.md).
- Shell integration (OSC 133) for the commands run inside shells.
- Live status of Terminals from tmux itself (prototyped 2026-11-25, `.agents/scratch/terminal-view/live-status/REPORT.md` of the terminals worktree), for when many Terminals or a delay of seconds matter; until then a Terminals-only observation every few seconds while a GUI is connected.
  A control client the Daemon runs, subscribed (`refresh-client -B`, tmux 3.2+) to one format looping over all sessions and panes, hears a program start or end within 1 s, at 0.2 % of a core for 30 sessions.
  tmux lets a client exist only attached to a session, and one attached to a Terminal would count as a viewer of it (its size, last active), so it needs a session of its own, which the Keeper skips.
  The same client would give more, as one step ("tmux events"), the extra session costing the same for all (2026-11-25):
  - Terminals created or killed elsewhere, e.g. by the CLI, at once (`%sessions-changed`, about 10 ms).
  - The title a program sets, live, also in the Terminals View.
  - Bell, activity and silence per window (`window_bell_flag`, `window_activity_flag`, `window_silence_flag`), as hints for attention, also for Agents run in Terminals that tell nothing themselves.
  - A program ending, with its exit status, within 1 s.
  - Not the commands of the Keeper over the same pipe: they would queue behind a slow one, and wait while the client restarts; a `tmux` process for each keeps its own timeout.

## Elsewhere

- Events for Terminals: none for now (created, closed, ended, lost); add them with the [inbox](inbox.md) if needed.

## herdr-core as a second keeper

Not for now; raise it at the end of the Terminals work, or if tmux falls short (2026-11-08).
It would revisit the decision that the keeper has one implementation, is not a plugin, and has no setting to choose it.
herdr-core (`hc`, Rust, Apache 2.0, github.com/herdrdev/herdr-core) is a terminal runtime for agents, comparable to tmux as our keeper.
It offers: terminals that outlive their viewers and `hc update`; `run --bg --name --cwd --keep`, `ls`, `attach`, `read --lines`, `send`, `wait`, `get`, `events`; labels on terminals; parent and child links between an agent and the helpers it starts; a status from OSC 7501 ([Agents](agents.md#from-herdr-looked-at-2026-11-08)); an OpenRPC API (`hc schema`) with event streams, also over stdin and stdout through SSH (`hc connect`); other Machines (`hc machine add`, which copies `hc` there).
As with tmux, a reboot ends its programs (`--keep` gives a fresh shell in the same folder).
Costs: one more binary on every Machine, clusters included; a young API; the tmux control-mode work would become one of two backends.
