# Plan: the Terminal View

The step that shows Terminals in the GUI: the stream in the Server, the Terminals View, and the Terminal View, a Terminal in a Panel.
Branch `terminal-view`, worktree `~/orca/workspaces/hephaistos/terminals`.
Terminals in the Core and the CLI are done ([terminals](../design/core/terminals.md)); this plan holds what was agreed with the user for this step (2026-11-20).

## Goal

A Terminal View: a Terminal in a Panel that feels like a plain terminal emulator, e.g. GNOME Terminal, with its own scrolling, selection, mouse, keys and colours, and no sign of tmux.
Closing the GUI or the Daemon leaves the Terminal running; closing the Panel closes it, as [Lifecycle](#lifecycle) says.
The CLI attaches with plain tmux, which shows that it is tmux.

Terminals on other Machines move to the step "Other Machines and Sync" (to note in the roadmap, on master).
This step only keeps them possible: a Terminal View is addressed by the ID of its Terminal alone, as other entities are, its Machine coming from the State that Sync will copy; the stream client of the GUI is handed the Server to connect to, and a Server never relays the stream of another Machine.

## Decisions

### The stream

- Each open Terminal View has one tmux client in control mode (`tmux -C attach`), a child of the Daemon.
  Control mode passes the bytes a program writes as they are, before tmux parses them (`window.c`, `control.c` of tmux), so xterm.js shows what the program wrote, with its own scrollback.
  Others build the same parts: a process holding the pty and a screen to repaint from (Orca: a daemon with a headless xterm.js; VS Code: the pty host), a transport, flow control, xterm.js; here, tmux is the process holding the pty.
- The Core gets a stream that knows nothing of tmux, behind the Keeper: a first screen, then output bytes, ended or lost; and from the View, keys and sizes.
  Only the tmux modules (`core/terminals/tmux.py`, `tmux_stream.py`) speak tmux, so that another Keeper (herdr-core, shpool, one of our own) gives the same stream.
- The first screen comes within a deadline of 10 s, and 100 µs for each line of the history limit, five times the 18 µs a line measured here (1M lines in about 18 s with tmux 3.4).
- The first screen is the history and the screen of the pane from `capture-pane`, up to the history limit of the pane (`#{history_limit}`: `terminals.history` when it was made, and from tmux 3.7 once it changes); the Screen says that limit, and xterm.js keeps as many lines, and a tenth more, as tmux drops a tenth of a full history at once.
  It is how tmux renders them, as iTerm2 repaints too; what comes after is the raw output.
  One line of commands gives it all, so that no output falls between its parts: the state of the pane (cursor, scroll region, modes such as application keys and the mouse), the history, the screen, the main screen saved below the alternate one, and the input tmux holds of a sequence not yet complete (`capture-pane -P`).
  The output after it is what follows the reply to the last of those commands in the stream, cut there by the parser.
  So the View needs no settings before it connects.
- The parser of control mode passes what it does not know, and logs it once.
  It ends a block of reply only with the `%end` or `%error` of the same time and number as its `%begin`, as a program can print such a line, which a capture then holds; a line of several commands gets a block for each.
- Keys: `send-keys -H`, at most 256 bytes a command, sent without waiting for the replies.
  It passes every byte as it is, with each version and keyboard mode; one command takes at most about 8000, past which tmux sends nothing and still says it did, and the time of a command grows faster than its length.
  `send-keys -l` is faster but not exact: it loses NUL (Ctrl+Space), and from tmux 3.5, for a program that asked for modifyOtherKeys, Ctrl+C, Ctrl+W, and the newlines of a paste.
- Flow control: acknowledgements over the WebSocket, as the [flow control guide of xterm.js](https://xtermjs.org/docs/guides/flowcontrol/) says; while too much is not acknowledged, the Server takes no events from the stream.
  The stream reads tmux at once whatever, holds up to 1 MiB of output, or twice the last Screen if more, and past that drops it and says so; once the View caught up, it repaints from a new Screen (decided with the user, after step 2 found the flow control of tmux unfit, see below).
  So the program never waits for a View, and tmux never holds output for one.
- The Server: one WebSocket per Terminal View, `/api/terminals/{id}/stream`.
  The token is its first message, as for `/api/live`, and a connection with an `Origin` must come from the page of the Server.
  At most 16 WebSockets, live connections and streams together, wait for their token at once; the Guard refuses any more at once, as it refuses others; those with the token are not limited.
  `limit_concurrency` of uvicorn counts no WebSockets (its source), so the limit is ours.
  Output and keys are binary messages; sizes, acknowledgements, ended, lost and gone are JSON text messages; WebSocket tells the two apart itself (RFC 6455, opcodes 0x1 and 0x2).
- The Server answers 503 for a busy database, as for a Keeper that fails: a fault of this Machine, and temporary (RFC 9110, 15.6.4).
- Sizes: `refresh-client -C`; the pane takes the size of the client used last (`window-size latest`, the default of tmux): of the View once it attaches or sends a key, else e.g. of the CLI, whose keys make it the one used last.
  The stream tells the View the size of the pane (`%layout-change`), and xterm.js keeps that size, which the output was written for, the Panel showing it as well as it can; a View sized otherwise shows a screen half written, as the spike of 2026-10-28 did once.

### Queries of programs

- tmux answers the queries of programs, e.g. which terminal it is, where the cursor is, which colours it has, as their terminal; it does so also while no View is attached, and the same from the CLI.
- xterm.js answers none of them: the View drops its replies through the parser hooks of xterm.js (`registerCsiHandler`, `registerOscHandler`), as a second reply reaches the program as typed input, e.g. junk at a prompt or keys in vim.
- Colours: from tmux 3.5, the View gives tmux the colours of our theme (`refresh-client -r`), again when the theme switches; tmux 3.6 also answers then whether the theme is light or dark.
  Before, with only control clients, tmux 3.4 answers black for both, and 3.2a and 3.3a give no answer: there, the Daemon sets the `window-style` of the pane to the colours of the View while one is attached, again when the theme switches, and unsets it once the last detaches; a CLI attached meanwhile shows those colours too.
  A program gets one answer, so a View and a CLI attached at once, or two Views, cannot both have their own colours, with any version; the View last attached or switched sets them.

### Lifecycle

- Closing the Panel of a Terminal View closes its Terminal, as the tab of a terminal emulator does (SIGHUP, `terminal close`), as VS Code and Orca do (decided with the user, 2026-11-24, step 21).
  When a program runs, it asks first: keep it running, which only detaches, close it, or cancel; Orca asks "Stop the running command?" too, without keeping it.
  When another client shows the Terminal, e.g. another GUI or `terminal attach`, it only detaches: the Terminal closes as its last client goes; tmux counts control clients among those attached (`#{session_attached}`, tmux 3.4).
  The close goes over the stream of the View, so that the Server ends its own client first, and the Core decides, right before ending the session, from the same listing: at its prompt, and no other client.
  Closing the window or the GUI closes nothing.
  The question before closing is general, made here first, on the design of the one of the file-view branch for unsaved work (`layout/tabs.ts`, `CloseDialog.tsx`), which then uses it (decided with the user, 2026-11-25):
  each View tells what closing it would lose and which answers it offers; a program running offers Close terminal, Keep running and Cancel, Enter taking Cancel; an idle shell closes without asking; closing several asks one question for each kind, in turn, each with its own text and buttons, listing all of that kind, Cancel asking no further (decided with the user, 2026-11-25); every way of closing a tab goes through it (its button, a middle click, Ctrl+Shift+W, another View shown in its place); quitting the GUI or leaving the page asks nothing for Terminals.
- The rows of the Terminals View close a Terminal without a Panel, by their action; the Terminal View has no Close while its Terminal is open, and no bar: Kill processes and Restore are in its note, on one line, as high with a button as without.
- A Terminal closed elsewhere, e.g. by the CLI, the Terminals View or another GUI, closes its Panel too, once nothing of it is left; one closing, or ended, with programs left keeps it, with what is left and Kill, until none is.
  The stream says which, as the Core knows it (`closed`, `closing`, `ended`, `lost`, `screen`), and the View only shows it; while it shows nothing, a change of its Terminal in the Terminals has it ask its stream again.
- Closing asks first when a program runs: the Core checks right before closing whether the process of the Terminal is in the foreground of its terminal, and refuses with the name of the program otherwise; the GUI then asks, and `terminal close` asks when run in a terminal.
  tmux ends the session at once, while processes that ignore SIGHUP run on: the Terminal stays, `closing`, while any process of it is left, found by its systemd scope, else by `HEPHAISTOS_TERMINAL` in their environment; the Daemon checks each second while one closes.
  For 5 s it says "closing…"; after that, the programs still running ("'python3' is still running") and "Kill processes" (SIGKILL, `terminal kill`); nothing is killed without it.
- Ctrl+D in an ended Terminal closes it, as attached from the CLI: control mode runs no key bindings, so the stream of the Core does what our binding does; its Panel closes too, as its stream says it closed, as `terminal attach` exits.
- A Terminal has one pane, as far as keys go: our tmux server binds the keys that split or make windows (`"`, `%`, `c`) to a message instead; the prompt of tmux and its CLI can still split, and the code that copes with several panes stays (decided with the user after step 13 was reverted).
- A lost Terminal is restored as a new login shell, its earlier output gone, in its last current directory; where that is gone, in the nearest of its parents that exists, else in the home directory.
  Opening the GUI restores the lost Terminals of the Terminal Views in its Layout, and only those; the Terminals View restores one by its action.
  While processes of a lost Terminal are left, e.g. a program that ignored SIGHUP as its tmux server crashed, restoring is refused: "'make' is still running; kill it first, or open a new terminal", as systemd refuses a second scope of the same name, and the new shell would end at once.
  Kill on a lost Terminal kills what is left, and it stays lost, to be restored (decided with the user, step 20).
- Lost Terminals, and ended ones whose last screen went, are forgotten `terminals.forget_after_days` (30) after they were found gone, when the Daemon starts and every 24 h after, as a Machine may run for longer than that.
  A Terminal View of a forgotten one says it is gone, with Close.
- A Terminal opened again in the same GUI focuses its Panel; another GUI, e.g. the phone, attaches a client of its own.
- When the connection drops, e.g. the Daemon restarts or the laptop sleeps, the View says "reconnecting…", connects again by itself, and repaints; at once when the page is shown or gains focus, or the network comes back.
  A connection that stalls without closing, e.g. half open after a sleep, is found as the live connection finds it: a heartbeat from the Server every 10 s, and the View drops it after 25 s without any message; connecting has a deadline of 10 s, which focus and the network coming back leave to run.
  Probing only after a silence, as the web client of Orca does, is an idea ([gui](../ideas/gui.md#live-updates)).
  The Server finds dead clients by the pings of WebSocket, which uvicorn sends (`ws_ping_interval`) and browsers answer by themselves.
- The Daemon finds a close by the CLI at its next pass, which a GUI gaining focus asks for, or when the live connection, which looks at the database each second while a GUI is connected, finds the Terminals changed.
- One Terminal that cannot be observed, e.g. its scope unknown as systemd does not answer, its session not adopted, its directory unreadable, keeps its row as it was, and the others go on; a failure of the Clones leaves the Terminals observed ([robustness](../ideas/robustness.md)).
- A CLI that cannot reach the systemd user manager, e.g. in some `sudo` or container shells, cannot close a Terminal that ran in a scope, and says so.
  A manager that did not answer in time, e.g. under load, may answer later: told apart by our own timeout, not cached as lasting, and the refusal says to try again, 503 from the Server; the Core states the fact, and only the CLI says where to close it instead.

### The Terminals View

- A list as the others: name, status, current directory, program, last active; the most recently active first; a filter by status; ended and lost rows dimmed.
- A row opens its Terminal View, so it shows no chevron, which in lists means a row that expands.
- Actions on rows: rename, close (then kill), restore a lost one.
- Its bar: "New terminal", in the home directory.
- "Terminal here" opens a new Terminal at a Checkout, and at a folder in the Explorer.
- Statuses: open, at its prompt; open, a program runs (the process of the Terminal is not in the foreground of its terminal, `at_prompt` from the Core; no list of shells); closing; ended, with status 0; ended, with another status; ended by a signal; lost.

### Keys

As in GNOME Terminal and Zed, and the terminal panels of VS Code and JetBrains:
- Ctrl+Shift+W closes the active Panel, in every View; Ctrl+W keeps doing so outside Terminal Views.
- In a Terminal View, every key goes to the program, Ctrl+W, Ctrl+F and Alt+← and Alt+→ included, but Ctrl+Shift+W, Ctrl+Shift+C (copy) and Ctrl+Shift+V (paste); later Ctrl+Shift+F (find).
- In a browser, a page receives neither Ctrl+W nor Ctrl+Shift+W (reserved by Chrome and Firefox); only the Desktop does.
- The Desktop keeps one key for each of its commands, in every View: reload Ctrl+Shift+R, quit Ctrl+Shift+Q, developer tools Ctrl+Shift+I, full screen F11, zoom Ctrl+= or Ctrl++, Ctrl+- and Ctrl+0; Ctrl+R, F5 and Ctrl+Q go to the page, e.g. to the reverse search of bash.
- At the merge with the keymap of the file-view branch, these keys become its commands, and the keys of all branches are checked together.

### Mouse, clipboard and links

- Selecting, with a double click a word and a triple click a line; Shift selects also where a program takes the mouse, e.g. htop.
- In the Desktop, a selection is copied to the selection clipboard of Linux, and a middle click pastes it, as GNOME Terminal does; browsers cannot.
- A right-click menu: copy, paste, select all, open link.
- Ctrl+click opens links, plain URLs and those programs mark (OSC 8), in the browser of the user from the Desktop, in a new tab from a browser.
- Programs may write to the clipboard (OSC 52), e.g. vim over SSH, but never read it: anything printed in a Terminal could read it otherwise; only from the focused Terminal View.
- Paste in the menu reads the clipboard; the Desktop allows `clipboard-read` for the page of its own Server.
- A file dropped onto a Terminal pastes its path, quoted, from `text/uri-list`; where Chromium gives only the files, as from Nautilus in the Desktop, the Desktop gives their paths by Electron's `webUtils.getPathForFile`.
  It does so by a preload script, one object on the page (`window.hephaistosDesktop`, by `contextBridge`) holding named functions only, each added with the feature that needs it, never Node or raw IPC, the window still sandboxed; a browser has none, and the page asks whether it is there.
  Uploads to other Machines are an idea for later.
- The title a program sets (OSC 0 and 2) shows in the tooltip of the tab, below the name of the Terminal, which the tab keeps.

### Looks

- Settings in `[gui.terminal]`: `size`, `font`, `font_weight`, `font_weight_bold`, `line_height`, `letter_spacing`, `cursor`, `cursor_blink`, `palette_light`, `palette_dark`, `foreground`, `background`, `cursor_colour`, `selection`, `bold_is_bright`, `minimum_contrast`; those of GNOME Terminal, as xterm.js takes them.
  The size and font of code by default, the line as high as the text (1.0), as GNOME Terminal and xterm.js; the cursor does not blink unless set, as in xterm.js and VS Code, as xterm.js would blink it forever, redrawing; the palette of GNOME Terminal for both themes; text, background, cursor and selection from the theme of the GUI unless set; `minimum_contrast` 1, colours as they are.
  The colours follow when the theme switches.
- The App applies the look, its CSS variables and colour scheme, in layout effects (`useLook`, `useTheme`), which React runs before any passive effect: so the Terminal View reads the colours and font in a plain effect, as the page shows them, with no frame to wait for.
- xterm.js 6 with `@xterm/addon-fit`, `@xterm/addon-webgl` (its own DOM renderer as fallback), `@xterm/addon-unicode11`, `@xterm/addon-web-links` and `@xterm/addon-clipboard`.
- A new family of Views, Terminals, in green.
- Icons, from Lucide, updated to 1.77 for `square-chevrons-right`:

  | What | Icon |
  |---|---|
  | Terminal View | `square-terminal` |
  | Terminals View | two of `square-terminal`, drawn |
  | New terminal, Terminal here | `square-terminal` open at a corner, with a +, drawn |
  | Close terminal | `square-power` |
  | Kill | `skull` |
  | Restore | `rotate-ccw-square` |
  | Rename | `square-pen` |
  | Open, at its prompt | `square-chevron-right` |
  | Open, a program runs | `square-chevrons-right` |
  | Closing | `square-dot`, what is left in it |
  | Ended, status 0 | `square-check` |
  | Ended, another status | `square-x` |
  | Ended by a signal | `square-exclamation-point` |
  | Lost | `square-dashed` |
  | Connecting | `loader-circle` |
  | The right-click menu | `copy`, `clipboard-paste`, `text-select`, `external-link` |

## What the prototype found

Scripts and raw output: `.agents/scratch/terminal-view/proto/` (`NOTES.md`), with each tmux from 3.2a to 3.8.

- From a key to its echo, median (p99): 1.5 to 1.6 ms (2.0) through a control client, the relay of the Server (Starlette, uvicorn) and a WebSocket; 0.5 ms (0.8) with `tmux attach` in a pty; 0.2 to 0.3 ms with the program in a pty alone.
  Far below a frame of the screen (16 ms).
- Heavy output (`cat` of 32 MiB) is bound by tmux, which takes a whole core parsing it for its own screen: through the whole stream 14 MiB/s with tmux 3.2a, 11 with 3.5a, 23 with 3.8, but 4 to 6 with 3.4 (Ubuntu and conda-forge alike), which is as slow for `tmux attach` (7 to 9).
  The Daemon takes 1 to 3.5 s of CPU for those 32 MiB (unescaping by the C decoder of Python, 3 times faster than a regular expression); the WebSocket client, 1 to 2 s.
- Queries: tmux answers DA1, DA2, DSR, CPR, XTVERSION and the size in characters with each version; from 3.4 also the sizes in pixels, guessed for control clients; from 3.6 DECRQM, DECRQSS and the theme (`?996n`); OSC 10 and 11 as above; never OSC 4, 12 or 52, XTGETTCAP or the kitty keyboard.
  Each query reaches the View too, in the output, so xterm.js must drop its replies.
- First screen: the same as the pane, cell by cell and with the cursor, in 30 trials of each case with tmux 3.4 and 10 with each version (a prompt with history, a TUI on the alternate screen with a scroll region, a program writing coloured lines), but for one thing: the colours set just before the capture are lost (tmux gives no format for them), so the text the program writes after it in them shows without them, until it sets colours again.
- Sizes, flow control and keys: as in the Decisions above.
- Found in step 2, by its review: tmux holds the output of a client that stops reading without bound, while another client takes the output of the pane (36 to 52 MiB in 5 s of heavy output); with `pause-after`, it pauses the pane for a client whose output it held for longer, also for a client alone, depending on timing (3 of 4 runs with tmux 3.4, 2 of 4 with 3.8), and tmux 3.8 then sent no `%pause` within 4 s, so the View would not know to repaint.
- Found in step 2, by random output compared cell by cell and by its second review, and fixed: a capture carries colours from row to row; it marks line drawing by SO and SI, for G1; a cursor waiting to wrap, the cursor under origin mode, and the cursor saved under the alternate screen were misplaced; `mouse_any_flag` is set by any mouse mode, `?1003h` is `mouse_all_flag`; a subscription to a window reads its active pane; rows that wrapped were written broken, so the View would wrap them otherwise when resized.
  Lost as the colours are, tmux giving no format: line drawing left on, a cursor saved by `ESC 7`, tab stops, and before tmux 3.8 bracketed paste and the shape of the cursor.
  Step 6 checks that xterm.js draws lines by G1 (`ESC ) 0`, SO, SI) as tmux does, and that its scrollback holds the history of tmux (`terminals.history`) and a tenth more, as tmux drops a tenth of a full history at once.

Decided with the user then:
- Colours before tmux 3.5: by `window-style` while a View is attached, as in the Decisions above.
- The colours lost at the first screen are accepted, as iTerm2 has them too: they last until the program next sets colours, mostly the next line; avoiding them would take a terminal emulator of our own in the Daemon for each Terminal shown, as Orca has.

## Steps

- [x] 0 A prototype in `.agents/scratch/terminal-view/`, not tracked, measuring before the design goes into the Core:
  - the time from a key to its echo, through a control client, an asyncio relay and a WebSocket, against `tmux attach` in a pty;
  - the throughput of heavy output (e.g. `cat` of a large file) through the parser of control mode in Python, and its CPU;
  - which queries tmux answers, and how, with tmux 3.4 and a later one; whether colours can reach tmux 3.4;
  - how `send-keys -H` passes keys, e.g. Home, End, Shift+Enter;
  - `pause-after` under heavy output.
  The results go into this plan; bad ones go to the user before any further step.
- [x] 1 Lucide updated to 1.77.
- [x] 2 The stream in the Core: the stream of the Keeper, control mode for tmux, with tests against every tmux version, as the Keeper has.
- [x] 3 The actions of the Core: restoring in the last current directory or its nearest parent; forgetting lost Terminals when the Daemon starts (`terminals.forget_after_days`).
- [x] 4 The Server: endpoints for creating, renaming, closing, killing and restoring Terminals, and the stream (API minor bump).
- [x] 5 The Terminals View, its family and its icons; its rows open the Terminal View with step 6.
- [x] 6 The Terminal View: xterm.js, the stream client, ended, lost and gone, reconnecting, closing then killing, restoring with the Layout, queries dropped.
  Checked in headless Chromium against a scratch Daemon (`.agents/scratch/terminal-view/e2e/smoke.mjs`): keys, colours, line drawing, the size of the Panel, and after a reload the first screen from tmux, G1 line drawing and a wrapped line included.
  The palette: step 15.
- [x] 7 Keys, the clipboard, the right-click menu, links and titles; Ctrl+Shift+W in every View.
- [x] 8 In the Desktop: the selection clipboard and middle click, dropped files, links in the browser of the user.
  Links go by the guard of the Desktop as others do; the selection clipboard and middle click are xterm.js's own on Linux; files dropped paste their paths from `text/uri-list`. To try by hand in the Desktop: middle click, and dropping from Nautilus.
- [x] 9 "Terminal here" at Checkouts and in the Explorer: in the menus of their rows.

Decided with the user after step 9, each step by an agent, reviewed by another:
- [x] 10 Small ones: the Restore icon of Lucide (`rotate-ccw-square`); 503 where tmux is missing or does not answer; forgetting every 24 h; Ctrl+D closing the Panel; reconnecting at once; OSC 52 only from the focused View; `clipboard-read` in the Desktop; the colours following the theme; the scrollback from `terminals.history`, and no other constant in code that repeats a setting or should be one; dropped files in the ideas.
- [ ] 10a More, decided with the user after step 12:
  - [x] the look in layout effects, and the Terminal View restyling in a plain effect, without waiting a frame, as the App gives its Views the look it applied (`LookContext`);
  - [x] at most 16 WebSockets waiting for their token at once;
  - [x] 503 for a busy database;
  - [x] the scrollback from the history limit of the pane, in the Screen, without waiting for the settings;
  - [x] a Terminal View shown again once the Terminals say its Terminal is open again, e.g. restored from the CLI;
  - [x] the lost Terminals of the saved Layout restored by the Workbench, also those of tabs not shown yet;
  - [x] what is left of a Terminal lost with its tmux server shown, with Kill, in the Terminals View and its Terminal View;
  - [x] empty scopes found by one `systemctl show` of their pattern, by `TasksCurrent`, else `cgroup.events`, not by the layout of the cgroups of systemd;
  - [x] only a close asked of hephaistos makes a Terminal closing, with its grace, then the warning tone and Kill, as recorded before its session ends; one that closed otherwise with processes left, e.g. a shell that exited leaving a `nohup` job, or a session killed by hand, is ended, what is left shown at once, in the normal tone, with Kill.
- [x] 11 The foreground process: `program_pid` in the State of Terminals, `program_pid` and `at_prompt` in the API; closing only at its prompt unless asked, in the Server, the GUI and the CLI; no list of shells.
  Found: at its prompt, the foreground group of the pane (`tpgid`, by one `ps` for all panes) is the process tmux started, with tmux 3.2a, 3.4 and 3.8; State keeps that `pid` too, and whether each pane is so (`in_foreground`, schema 5), as closing ends every pane.
- [x] 12 Closing: the status `closing`, processes left found by scope or by `HEPHAISTOS_TERMINAL`, checked each second while one closes; 5 s then Kill, decided in the Core; `terminal close` names `terminal kill`.
  Found: the cgroup of a scope is its `ControlGroup` (`systemctl show`), as systemd calls its layout of cgroups no API; our server started in a Terminal carried its variable, so it starts without it; any session that ends with processes left was closing, also one ended by hand or a shell that exited leaving a `nohup` job (step 10a tells them apart); a CLI close is seen by the Daemon only at the next pass of the Watcher.
- [ ] 13 One pane: the hooks refusing splits and new windows.
  Reverted: on tmux 3.8 the hook of a split with `-W` ran after its pane had closed, so `kill-pane` ended the Terminal or another; on every version the program was resized to half its width and back, which can erase output; tmux has no hook before a split and no option against it; step 23 binds the keys instead.
- [x] 14 The keys of the Desktop.
  Found: the Desktop has no menu (`Menu.setApplicationMenu(null)`, which also drops the accelerators of the default menu of Electron), so its keys are only those of `keyAction`; the waiting page named Ctrl+R, and names Ctrl+Shift+R now; letters match as before, by `letterOf`, the one typed in either case, else the one at the place of the key.
- [x] 15 `[gui.terminal]`, with the palette of GNOME Terminal.
  Found: xterm.js draws bold text in bright colours by default, GNOME Terminal not, so `bold_is_bright` is false; xterm.js refuses a line height below 1, clamps the contrast to 1 to 21, takes weights from 1 to 1000 and rounds the spacing of letters to pixels, and shows an opaque selection at 0.3 opacity; a palette is one text of 16 colours, so the API and the variables stay as they were; `auto` and 0 take the look of code or of the GUI, as `palette_dark` that of light mode.

Decided with the user on 2026-11-24, after trying the Desktop (paste, Ctrl+R and the look work; dropping from Nautilus gives no paths):
- [x] 16 The Terminal View, as tried: no chevron in the Terminals View; the focus in the terminal once its tab opens or is clicked, by one helper in `layout/` for all Views, which tries their focus each frame for a few frames after dockview says a Panel became active or shown, a workaround kept (decided with the user: dockview has no way to focus the content of a Panel, which is still hidden for a frame then, and a click on its tab focuses the tab after the event); the right-click menu where clicked; the bar only while it has a button.
  Found: dockview offers no focus of the content of a Panel (`focus()` of a Panel only makes it active, `focusContent` is internal and focuses an empty container for `always` Panels, `IContentRenderer.focus` is never called), and its origin of an activation tells the user from the API, not keys from a pointer, so a tab that keys made active is told by `:focus-visible` of the browser; a View made anew while its Panel is active, e.g. xterm.js after a Restore, is focused too, as it says how.
- [x] 17 The Core: restoring refused while processes are left; the deadline of the first screen by the history; one Terminal that cannot be observed keeps its row, the others go on (its scope, its adoption, its directory, the Clones failing); the message of a CLI without the systemd user manager; `cursor_blink` false; `config show` in the order key, source, value; `HEPHAISTOS_*` variables of ours not shown as unknown; possessives in `config.py`.
  Also whether an ending is known, in the API from the Core (`ending_known`), not worked out again by the GUI (decided with the user: the GUI shows, the Core decides).
- [x] 18 The live connection wakes the check of closing Terminals when it finds the Terminals changed.
- [x] 19 The stream: the heartbeat and silence of the live connection, shared, and a deadline to connect.
- [x] 20 A Terminal closed elsewhere closes its Panel: the stream says it closed, rather than the View guessing it from the Terminals; Ctrl+D in an ended Terminal closed by the stream of the Core, as tmux binds it for `terminal attach`, not by the View.
  Also Kill on a lost Terminal keeping it lost, and the failures of the Terminals View naming a Terminal once.
  Found: tmux answers the command `if-shell` chose in a block of its own, after its own, with each version, so the stream expects two; one that closed by itself with programs left said `closed`, now `ended`, keeping its Panel; one closing, as hephaistos closed it, with programs left, is `closing`, keeping its Panel with what is left and Kill, until nothing is, when it is `closed`; the View asks its stream again once its Terminal changes in the Terminals, rather than working out from `started_at` that it is open again; the lookup before a stream, which observes, has a deadline for each step but none overall.
- [x] 21 Closing the Panel closes the Terminal, asking when a program runs, detaching while another client shows it; the bar without Close; the question before closing made general here, on the design of the file-view branch.
  Found: tmux counts a client in control mode as attached, and no longer once its process ended, with each version from 3.2a, so the Server closes its own client, then the Core lists once; a refused close shows the Terminal again on the same stream, in the size and colours the View gave last; a Terminal View that is not connected, e.g. reconnecting, closes its Terminal by the ordinary close of the Server, with `only_detached` as over the stream, which answers what became of it, its stream connecting no more meanwhile, so that it is not the other client, and one that cannot reach the Daemon closes only its tab, saying so (decided with the user, 2026-11-25); a View that tells a loss keeps its preview, as unsaved work does on file-view; a Terminal View is never a preview, by a property of its kind, as the next preview would close its Terminal (decided with the user, 2026-11-25); the Panel asked about is shown only when closed, not when it is to show another View, which would be a step of its Group; a Terminal left closing by the close, as a program ignored SIGHUP, keeps its Panel, with what is left and Kill, until nothing is, as one closed elsewhere does, so that nothing of it runs on unseen (decided with the user, 2026-11-25); a Terminal tab never shown, e.g. restored behind another, whose View is not built, closes its Terminal by the same rules, by the ordinary close of the Server, through what stands for its View until it is built (`unshownComponent`), and is shown where it is left closing (decided with the user, 2026-11-25).
- [x] 22 The preload script of the Desktop, with `pathForFile` for dropped files.
  Found: with Electron 44.7.2, a sandboxed preload has `webUtils` and requires nothing but `electron` (`require("fs")` fails), and a drop carrying only files, as from Nautilus, gives their paths through it, checked by a run under Xvfb (`.agents/scratch/terminal-view/step22/`); it runs as a plain script, so it is CommonJS (`preload.cts`), its one declaration shared by the GUI; the URIs of a drag still come first.
- [x] 23 One pane by keys: the split and window keys of our tmux bound to a message.
  Found: tmux binds `"`, `%`, `c` and `!` in the prefix table of each version from 3.2a, `*` (`new-pane`) from 3.7, and `Tab`, `BTab` and `@` (floating panes) in 3.8, all now bound to the message, which a plain client attached in a pty shows with each version (`.agents/scratch/terminal-view/step23/attached.py`); `display-message -d` sets how long it shows, as `display-time`, 750 ms, is too short; the menus of `<` and `>` keep their splits and new windows, and tmux 3.8 turns the mouse on by default, with Ctrl and a drag making a floating pane, a click on control range 7 joining or breaking one out, and right-click menus with splits and new windows: left as they are, for the user to decide.

Each with tests; to test across them:
- keys (e.g. Home, End) and colours reach programs as xterm.js sends them;
- a pane whose size another client sets, e.g. the CLI attached too, still shows well in its Panel;
- closing the GUI or the Daemon leaves the Terminal running, and the View reconnects after the Daemon restarts;
- a program sees one reply to each of its queries.

Checked in headless Chromium against a scratch Daemon (`.agents/scratch/terminal-view/e2e/across.mjs`, 2026-11-21): Home, End and Up reach bash as `\E[H`, `\E[F`, `\E[A`; DA1 gets one reply, from tmux; the Daemon stopped and started again, the Terminal ran on and its View connected again by itself, keys reaching it. A pane sized by the CLI is covered by the tests of the stream (`Resized`) and the View (`resized`), not yet by hand.

## At the merge

- `gui/package-lock.json` changes: the main checkout needs `uv run npm --prefix gui ci && uv run npm --prefix gui run fetch-electron` before a build.
- The API: 0.39 if the file-view branch merges first, as it takes 0.38 too.
- The keys: those of the Terminal View as commands of the keymap of the file-view branch; the keys of all branches checked together, and the keymap checked against the keys the Desktop keeps (step 14), which never reach the page.
- macOS in CI, a branch of its own: it checks finding processes by `HEPHAISTOS_TERMINAL` there.
- The State schema goes from 4 to 5 (`pid`, `program_pid`, `in_foreground`, `scoped`, `closed_at` and `still_running` in `state_terminals`, the status `closing`, and `closed` for `lost_because`): the database of the user needs `.agents/scratch/gui-verification/carry-over.py` from the main checkout before `hephaistos daemon restart`; if the file-view branch changes the schema too, the second to merge takes 6.
- The roadmap (on master): this step done; Terminals on other Machines moved into "Other Machines and Sync".
- The settings of the user: `[gui.terminal]` (`size = 14`, `line_height = 1.0`) goes into the `config.toml` of the user only after the merge, as master refuses unknown settings.
- Ideas, on master: a marker on a tab whose program finished while not shown, with the decorations of tabs of the file-view branch and the attention of Agents.
- This plan is deleted, once its decisions are in the ADRs and design docs.
