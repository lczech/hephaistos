# Views

What each kind of View shows, and what they share.
Each kind has a directory in `views/` ([layout](layout.md#views-and-dockview)).

## Shared

### View bars

A View starts with its bar (`ViewBar`): what it shows or compares first, its toggles and links at its end, as icons alone.
The buttons at its end come in groups, a line between two (`BarGroup`), always in this order, also in Views to come:
1. Toggles: buttons that switch a state of the View and show it, find first (hidden files, side by side, all files or directories unfolded, layout).
2. Actions: buttons that do something once ("Close all folders", Refresh).
3. Other Views: the links to them.
A group without buttons leaves no line.
Below it, the View fills the rest of its Panel (`ViewPage`).

### Commits

A commit is named as its icon and short hash, as text, then a pair of links: its Changes, then its Diff (`CommitHash`).
They line up in lists.
Pickers' lists, which offer choices, show no links; nor does a commit's line in a bar, which already links to the other View.
Lists of commits are one component (`views/commits/CommitList`), with the commit box and the line of a commit in a bar (`CommitBox`, `CommitHeader`).

### Changes and Diff as a pair

Changes come as a pair wherever a commit's or a Checkout's uncommitted ones are linked: Changes, then Diff, all files one under the other (`views/comparison/ChangesLinks.tsx`).
The links are greyed out where there are no changes.

### Comparisons

The Changes and Diff Views show first in their bar what they compare.
That is two Revisions picked (`from` ⇄ `to`), swapped by a button between them.
For a commit (`commit=`), it is the commit's line in their place, opening all about it below the bar, with a button to pick other Revisions instead, from its first parent.
Without `from` and `to`, Changes shows HEAD → working tree, in `git status`'s groups or together.
That toggle is at the bar's end, offered only for that pair, and kept per browser (`hephaistos.changes`), as the Diffs' look is.
Directories show each by its path or nested in their parents, a toggle in both Views' bars; in the Diff's only for all files, whose order it sets.
A directory holding a single directory and nothing else is joined with it: `src/hephaistos/`.
The choice is kept per browser with the other.
Below, what the comparison holds, its files and lines, is the first row of the list or the stack.
Its lines line up with the rows' and headers', scrolling with them.
A Diff's file header names the file and its lines, not the comparison again.

## Repositories

The Repositories View lists the Repositories, their Clones and Worktrees as a tree, each with its state and activity.
The row of a Checkout links to its Events, its files in the Explorer and, where it is present, a new Terminal there, then to what git has of it: its History, Graph, Changes and Diff; that of a Worktree to the Graph of its Clone, at its HEAD (`at`).
Each button has its place in every row, empty where the row has none, so that they line up.
Its menu holds the same, "Terminal" for the new Terminal: what it is, then what git has of it.

## Terminals

The Terminals View lists the Terminals of this Machine, the most recently active first: name, status, where they are (the last current directory, else where they started) and when they were last active; ended, closing and lost ones dimmed, but for those with programs of them left.
A family of its own, in green, beside the Views of this Machine.
Its status filter is its `status` parameter: idle, a program is running, closing, ended, exited with another status, killed by a signal, lost.
An open Terminal is at its prompt, shown as idle, as the Core last observed it (`at_prompt`): its shell in the foreground of its terminal; otherwise its program runs, e.g. vim, a shell started in it, or the command of a command Terminal.
An ended one is ended, exited with another status, or killed by a signal (`killed by signal 15 (SIGTERM)`, named by the Server, `exit_signal_name`), as the Core says how (`exit_status`, `exit_signal`); one whose ending the Core does not know (`ending_known`), e.g. a shell that exited leaving a job, is ended, as the GUI shows what the Core decides.
Its bar makes a new Terminal, in the home directory; the Terminals listed are as last observed, so Refresh asks for a pass, which observes them too, and for them again.
The menu of a row renames it, in a dialog that stays with why a name is refused; restores a lost one; and closes it only at its prompt, as the Core finds it right then: where a program runs, the Server refuses with 409, naming it, and a dialog asks with its message, then what its button does ("'vim' is running in api (lucas@laptop:~/api)." and `"Close terminal" ends what is running in it.`), "Close terminal" closing it then.
What ignores SIGHUP keeps it closing, as the Core says ([terminals](../core/terminals.md#observing)), with no timer of the GUI: "closing…" for `terminals.kill_after_seconds`, without actions, then the programs the Core names ("'python3' is still running"), the row marked as a warning, and its menu offers only Kill processes; it goes once nothing of it is left, as live invalidations tell.
Of one whose session went otherwise, with its tmux server, lost or ended, or by itself, ended, e.g. a shell that exited leaving a job started with `nohup`, the programs left of it show at once, as the Core names them so: "lost; 'python3' is still running", "ended; 'make' is still running", "exited with status 2; 'sleep' is still running".
Such a row is in the tone of open ones, not dimmed, nor a warning, which only a close asked of hephaistos earns, past its grace; its menu offers Kill processes instead of Close terminal, which kills them, then removes it, but a lost one stays lost, offering Restore.
An action that fails says so in the bar until the next one is done, naming the action, and the Terminal once, in the words of the Core, which names it where the failure is about it, as the notice of one not restored as the GUI opens does: "Could not restore a terminal: 'make' is still running in terminal api; kill it first, or open a new terminal", "Could not close a terminal: tmux timed out after 10 s".
A row opens its Terminal View, so it has no chevron, which in lists opens what is below a row.

## Terminal

The Terminal View shows a Terminal by its ID (`terminal?id=…`) in xterm.js, from its stream ([Server](../daemon/server.md#terminals)), with WebGL where it can, else the DOM renderer of xterm.js, the widths of Unicode 11, and as many rows above the screen as tmux keeps of the pane, as each Screen says, and a tenth more, as tmux drops a tenth of a full history at once (`scrollbackFor`), set before the Screen is written: xterm.js would else cut it to its own 1000.
So it connects at once, without waiting for the settings.
Its address is the ID of its Terminal alone, as for other entities, so that its Machine can come from the State of Terminals once Sync copies it; for now its stream goes to the Server of the page.
Opened again in the same GUI, it focuses its Panel ([layout](layout.md#opening)); another GUI, e.g. the phone, shows the Terminal by a stream of its own, and so a client of tmux of its own.
It sends the size of its Panel, and keeps the size of the pane, which the output was written for.
A Screen resets it, then shows all again.
tmux answers the queries of programs, so xterm.js answers none (`views/terminal/queries.ts`): device attributes, reports of the cursor, the size, modes and settings, colours asked for, and the clipboard, which is never read.
Its look is that of `[gui.terminal]`, the settings GNOME Terminal offers, as xterm.js takes them: the size, font, weights, line height and spacing of letters, the shape of the cursor and whether it blinks, a palette of 16 colours, the colours of text, background, cursor and selection, whether bold text takes the bright colours, and the least contrast of text.
Each colour is set for light and for dark mode (`_light`, `_dark`); the palette in dark mode is that of light mode unless set (`auto`), by default that of GNOME Terminal.
Unless set, its font and size are those of code (`gui.code.font`, `gui.code.size`), and its text and background those of the theme, its cursor that of its text, and its selection the grey of the theme ([looks](looks.md#fills-and-colours-by-state)); by default its cursor does not blink.
It is made with that look, and follows it as the settings or the theme change, reading what follows the GUI from the page as the App applied it ([looks](looks.md#text)), in the same commit, the size of the Panel in cells sent again.
Bold text keeps its colour unless `gui.terminal.bold_is_bright` says so, as in GNOME Terminal; xterm.js would show it bright.
It gives tmux the colours of its text and background, for programs that ask, and again when they change.
It connects again as the live connection does, after 1, 2, 4 … 30 s, and at once when the page is shown or gains focus, e.g. after a suspend, or the network comes back (`focusManager` and `onlineManager` of TanStack Query); output comes whether it has focus or not.
It connects at once too as the user types or clicks in it while it waits; the keys typed meanwhile are lost.
It says why a Restore, close or Kill failed, in the words of the Core: "Could not restore it: 'make' is still running in terminal api; kill it first, or open a new terminal".
While it connects, it says so; an ended one says how, and that Ctrl+D closes it, which the stream of the Core does, as tmux does for `terminal attach` ([streaming](../core/terminals.md#streaming)).
Its stream says why it shows nothing, as the Core knows it ([Server](../daemon/server.md#terminals)), and the View shows that, deciding nothing itself: one closed, by the CLI, the Terminals View or another GUI, or by itself, e.g. its shell exited or Ctrl+D closed it, closes its Panel (`close` of its `ViewProps`, the `close` of dockview for its Panel), as a terminal emulator closes a tab, once nothing of it is left; one closing, as hephaistos closed it while programs of it are left, keeps its Panel until none is, and so does one that closed by itself with programs of it left, ended, saying what is left, with Kill; a lost one offers Restore, then shows it; one ended with its last screen gone says so.
While it shows nothing, a change of its Terminal in the Terminals the GUI knows (`useTerminals`), as live invalidations tell, has it ask its stream again, as after its own Restore, by one new stream however it learns of it: whether its Terminal is listed, its status, and when its session started, as a restore starts another.
A change counts from the Terminals as its stream was asked, or as they first came before it said why, not as it said why: so a change that came meanwhile, e.g. a restore elsewhere after the Server found it lost, has it ask once more, and so do Terminals that came only after.
So it shows its Terminal again once restored, e.g. as the GUI opened, or from the Terminals View, the CLI or another GUI, and closes its Panel once its Terminal closed, e.g. closing or ended with programs left, once nothing of it is left, or killed; the Terminals may still say what they said before its stream went, not having followed yet, which costs one stream more.
Closing its Panel closes its Terminal, as closing the tab of a terminal emulator does, by every way of closing a Panel or showing another View in its place ([layout](layout.md#closing)).
It tells that closing would lose something (`setLoss`), so that closing asks it first; it is never a preview ([layout](layout.md#previews)).
Asked, it closes its Terminal over its stream, only at its prompt (`{"close": {"only_at_prompt": true}}`), the Server detaching its client first ([Server](../daemon/server.md#terminals)); the Core decides, from one listing right before ending its session, and the View only shows what it says.
While it is not connected, e.g. as it connects again, or shows nothing, as its Terminal is lost, it closes its Terminal by the ordinary close of the Server instead, the one the Terminals View uses, only at its prompt and only while no client shows it (`only_detached`), by the same rules, the Server answering as the stream does.
Meanwhile its stream connects no more, the connection it was opening dropped before it gave its token, so that the Server attaches no client of it, which would count as another that shows the Terminal; it connects again once answered.
A Terminal View never shown, e.g. behind another tab of a restored Layout, has no stream: closing its Panel closes its Terminal by the ordinary close of the Server, by the same rules (`UnshownTerminalView`); one left `closing` has its Panel shown, its View then showing what is left.
Where the Daemon cannot be reached at all, its Panel closes, and a notice says that its Terminal was left running: "Could not reach the daemon; terminal api was left running".
At its prompt, its Terminal closes without a question; where another client shows it, e.g. `terminal attach` or another GUI, the View only detaches, without a question, the Terminal staying for that client; where a program runs, the Core refuses, naming it, and the question asks, listing the program in the words of the Core, the Terminal with its title where it has one ("'vim' is running in api (lucas@laptop:~/api)"), and saying what each button does (`"Close terminal" ends what is running in it; "Keep running" closes only the tab.`): Close terminal closes it without `only_at_prompt`, Keep running closes only the tab, which detaches, and Cancel, which Enter takes, closes nothing, the Server showing the Terminal again on the same stream.
Where programs of it ignore SIGHUP, its Terminal is left `closing`, and its Panel stays, as for one closed elsewhere: it shows what is left, with Kill, until nothing is, then closes, so that nothing of it runs on unseen.
A close refused otherwise, e.g. as tmux fails, says why, and its Panel stays.
Leaving the page or quitting the GUI asks nothing for Terminals and closes none.
It has no bar: what it offers is in its note above the terminal, on one line, as high with a button as without, its text cut short where too long and whole in its tooltip: Kill processes, its icon and words, while programs of its Terminal are left (`still_running`), and Restore for one lost.
One closing has no screen, which went with its session: the View says what the Core says, "closing…", then "'python3' is still running", offering Kill processes then, and once nothing of it is left, its Panel closes.
One lost, or ended with its last screen gone, with programs of it left, says what is left too ("This terminal is lost: …; 'python3' is still running."), and one that closed by itself that it ended ("This terminal ended, its session closed; 'make' is still running."), offering Kill processes.
The focus goes into it as its Panel opens, or becomes active or shown, e.g. as its tab is clicked ([layout](layout.md#building-and-keeping-views)), so that keys typed then go to the program.
Every key goes to the program, Ctrl+W, Ctrl+F and Alt+← and Alt+→ included, but Ctrl+Shift+W, which closes the Panel, Ctrl+Shift+C, which copies the selection, and Ctrl+Shift+V, which pastes, as the browser itself pastes.
In the Desktop, the keys its window keeps do not reach it either, while Ctrl+R, F5 and Ctrl+Q do ([keys](interaction.md#keys)).
A double click selects a word, a triple click a line, and Shift selects also where a program takes the mouse, e.g. htop, as xterm.js does.
The right-click menu opens where clicked, as all do ([`ContextMenu`](interaction.md#controls)), and copies, pastes, selects all, and opens the link clicked on.
Ctrl+click opens links in a new tab: plain URLs, and those programs mark (OSC 8), http and https only.
Programs may write to the clipboard (OSC 52), e.g. vim over SSH, but only while the View has focus, its xterm.js in the page that has it, and never read it: anything printed in a Terminal could read it otherwise; writes at other times are dropped.
While its right-click menu or a dialog has the focus, the View has not, so writes are dropped then too.
The title a program sets (OSC 0 and 2) shows in the tooltip of its tab, below the name of the Terminal, which the tab keeps; each Screen gives the title set last ([streaming](../core/terminals.md#streaming)).
Files dropped onto it, e.g. from the file manager, paste their paths, quoted where a shell needs it, from the `file://` URIs a drag carries, else, in the Desktop, from the files themselves, e.g. from Nautilus, which gives Chromium no URIs ([Desktop](../desktop/desktop.md#the-window)); a browser has no paths of files otherwise.
Never a path with control characters, which pasted could end the paste and run what follows; where no path is left, a notice says so.
Programs write only to the clipboard (OSC 52 `c`), not to the selection clipboard; the target of a link they mark shows while pointed at.
An action that fails says so a while, as the notices of the page do.
In the Desktop, links open in the browser of the user, as other links of the page do; on Linux, a selection goes to the selection clipboard and a middle click pastes it, as xterm.js does there with Chromium.
Paste in the menu reads the clipboard, which browsers ask the user for once, and the Desktop allows for the page of its Server; where it is refused, the menu says to use Ctrl+Shift+V.
Opening the GUI restores the lost Terminals of its saved Layout, and only those, once the Terminals are known, once a page, whether their Views were shown yet or not (`views/terminal/restoring.ts`, which `useLayoutRestored` in `views/index.ts` tells of the Views the Workbench restored); its View then shows it, as it asks its stream again once the Terminals say it changed.
The Core decides which are lost, as its restore observes first: the Terminals listed are as last observed, maybe a while ago, so the GUI asks to restore each of these listed open or lost, and the Core restores only those it finds lost, leaving those open as they are.
One ended or closing stays so, so it is not asked for.
The Terminals are asked for then only if the Layout holds a Terminal View.
One lost otherwise, or again, offers Restore, and a Restore that failed as the GUI opened says so in a notice, which names the Terminal once, in the words of the Core: "Could not restore a terminal: 'make' is still running in terminal api; kill it first, or open a new terminal".

## Events

The Events View lists Events, newest first, filtered by priority, time, kind, Repository, Machine and subject: the parameters of `/api/events`, by the same names.
A row opens the Event's details.

## Log

The Log View lists this Machine's log records, filtered by level, time and process.
A row opens the record's details.
Later, another Machine's log comes from its Server: `log?machine=…` ([ADR 005](../../decisions/005-gui.md)).

## Config

The Config View lists the settings, with their values and where each comes from.

## Status

The Status View shows the setup of this Machine, its Daemon and what runs, as `hephaistos status` does ([Status](../daemon/status.md)).
- Setup lists the checks, which the Daemon runs when the View is shown, and again as the page gains focus or the connection comes back, while it is shown; and one of this GUI itself: whether it fits the API the Daemon runs.
  What a check found is followed by what to do, on the line below.
- About lists the versions and the system; "Copy Setup and About" copies both as Markdown, every check included without what to do, the home directory as `~` where it starts a path.
- Paths lists where the Daemon keeps its files ([status](../daemon/status.md#paths)), the home directory as `~`, each followed by a button that copies it in full; below it, what it holds, and its size.
  Copy Setup and About leaves them out, as they name the user.
- Running shows the Daemon, its process, Watcher and Server, all from one answer: that of `/api/daemon`, which live invalidations keep current, else the one in the setup.
  What to check when the Server cannot be reached is shown above all sections.
- Against a Daemon older than the GUI, the View still shows, so that it can say to restart the Daemon; that is all it promises of older APIs.
  Where `/api/status` fails, e.g. before API 0.32, or a check raised, Setup says why, and About, Paths and Log say "Not loaded; see Setup"; so does Paths before API 0.35.
- Log links to the Log View, filtered to the warnings and errors of the last day, and says how many; without any, to the whole log.
Their labels and values line up across the sections, in one grid.
Its bar says at its end when the checks ran; Refresh runs them again and asks for a pass.
Its icon is a plain circle; in its tabs, it takes the shape of the health, as the icon in the status bar does ([layout](layout.md#views-and-dockview)).

## Database

The Database View lists the database's tables, as `hephaistos db tables` does, each row led by a sheet.
A row shows its table's rows in place, as the table picker in their bar does; its first entry, All tables, goes back to the list ([interaction](interaction.md#in-place-or-another-view)).
A table's rows come newest first, with their columns as the Server describes them, and open their details.

## Changes

The Changes View lists the files a comparison changes, grouped and nested as chosen ([comparisons](#comparisons)).
A file's row opens its Diff; directories and groups fold.
A toggle in the bar, before that of the tree, folds all directories at once, in every group, in a tree or flat, or unfolds them all; neither is on while mixed.
Folding closes untracked directories too; unfolding leaves them closed, as opening one asks for its files.
Untracked files and directories, which may be anything left lying about, come last where they have a group of their own.
In one list, they sort among the others, untracked directories first, as directories come before files.

## Diff

The Diff View shows git's patch of one file (`diff?clone=…&from=…&to=…&path=…`).
Without `path`, it shows a stack: all files of the comparison or commit one under the other, in the order Changes lists them.
Changes links to it at its bar's end.

### Words

- *The lines of a diff*: those of the patch, with `gui.diff.context` lines around each change.
- *Collapsed* lines: the unchanged ones left out between changes or up to the file's end, once *expanded* by their *separator*, a bar standing in for them ([interaction](interaction.md#fold-collapse-expand)).
- A single collapsed line shows instead, once the file's versions are known (`UNCOLLAPSED`).
- With *Whole file* on, all lines show, expanded.
- *Drawn*: lines the renderer has made elements for, those near the view (its `Virtualizer`); only what is shown on them, e.g. find's marks, depends on it.
- *Fold*: a file or directory in a stack reduced to its header; its lines still belong to its diff. Folding lets go of its diff: unfolded, its expanded lines are collapsed again.
- *Large diff*: one with more lines changed than `gui.diff.large_lines`, which waits to be shown by its button, so that drawing it cannot slow down the page unasked; Whole file does not show it.

### Rendering

A diff is filled in with the file's two versions, asked for after its patch.
So it says how many lines it leaves out up to the file's end, and its collapsed lines expand.
It is rendered by `@pierre/diffs`, pinned, imported only by `components/diff/` and loaded once a diff shows.
Shiki highlights it with the themes `gui.code.theme_light` and `gui.code.theme_dark` name, on the background of the page, in Web Workers.
A diff shows as plain text until its colours come.
Its header is ours, as the file's row in Changes shows it, and stays in view below the View's bar while its diff does.
Separators show as quiet gaps between two lines, not the renderer's bars, so that where a file starts stands out.
An empty diff offers where the file's changes are now, in the same Panel.
A diff that cannot come offers "Since HEAD" beside the error, as a stack offers it above, when it compares otherwise.

### Stacks

Each file is as high as its lines are likely to be until it comes near the scrolled area, exactly so for a file added, untracked or deleted, all patch; then it is asked for and shown with its versions.
While finding, which asks for all files' patches at once, each file is as high as its patch makes it instead, so that a file above a match stepped to keeps its height once drawn, and the match stays in view.
That holds without line wrap, as long lines wrapped make a file higher, and not for a file with more lines changed than `gui.diff.large_lines`, which keeps the guess.
Asked for again, e.g. on focus or a live invalidation, a new patch shows once its versions came too; unchanged ones leave it as it is.
It is held as high as its patch's rows and separators make it until the renderer has drawn its lines and the browser has laid them out, so that it changes height once, if at all (`components/diff/height.ts`); the renderer draws none until its highlighters have started, a moment after the View opens.
Once asked for, it is kept however far it is scrolled.
Files show under their directories' headers, nested in their parents' as Changes nests them; the headers stay in view above the file's header and line up with it.
A click on a file's or directory's header folds it, and another unfolds it, a directory's files as they were.
What is folded stays so in all the Checkout's Diffs, in every comparison, until unfolded, kept per browser (`hephaistos.folds.diff`).
The Changes View keeps its own folds so (`hephaistos.folds.changes`).
Each part of a View folds apart from others showing the same directories: the stack and its untracked files, each group of Changes.
A directory's fold holds for all below it, however its header reads; one by its path below a folded one says so, and shows with it.
A toggle in the bar folds all files at once, leaving their headers as an index, or unfolds all; neither is on while mixed.
Untracked files and directories come last, listed as Changes lists them, each file's diff shown below its row once opened, or all at once, its place held as the others' are.

### Look

Diffs show side by side or inline, wrapped or scrolled, Whole file or not: chosen for all Diffs, kept per browser (`hephaistos.diff`).
Narrow Panels show diffs inline.
A new or deleted file's lines go on their own side, as other files' are.
Turned off, Whole file starts the diff anew, as the renderer cannot collapse lines again.

### Finding

A Diff finds in the lines of its diffs ([interaction](interaction.md#find)): those of one file or of a stack, wherever the diff is scrolled and whether its file is folded.
A drawn diff's renderer says which lines it has.
A stack's files are asked for all at once as the find row opens, with their new versions, page by page (`/api/diffs`).
The find row says it is searching until they come, and why it cannot search if they fail.
They are searched in the stack's order, untracked files only while their rows are open, after the others.
Stepping to a match in a folded file unfolds it, and in a large diff shows it, for good, as a click would; typing leaves them.
Matches are marked in the renderer's shadow DOM, again as it draws.

## History

The History View lists a Checkout's commits as `git log` walks back (`history?clone=…`).
It starts from HEAD or a branch, tag or commit picked (`ref`, HEAD as none, following what is checked out).
It lists by date, newest first, or topologically, each line of commits together, a toggle in its bar (`order=topo`, by date as none); either lists each commit below its children, as the graph needs.
It shows all files or one path (`path`), a file's renames marked where they happened.
A search (`search`) keeps only commits whose message has all words searched for, in any order and case.
For a hash, its commit comes first; else it says where it is: on other branches, offered to show it there, or not changing the path, offered with all files.
The refs of a commit show as small badges framed in orange before its subject, each with its icon: HEAD, branches, remote-tracking branches, tags; with the graph, that of a branch in the colour of its line ([the graph](#the-graph)).
On a row, at most two show, HEAD and then main or master first, so the subject still shows; the rest are counted, named on hovering, and all show in the commit box, wrapping there, while a row keeps them in its one line, cut off where the cell ends.
A row opens all about its commit: the commit box, also under a commit's Changes and in a commit Event's details.
While HEAD's commits show, a row above them says what is not committed, with its Changes and Diff.
A commit's Changes and Diff (`changes?clone=…&commit=…`, `diff?…&commit=…`) are against its first parent.
They say if no branch or tag leads to the commit any more, and what amends of it led to.
History opens from the row of a Checkout in Repositories, and from the bars of its Changes and of the Diff of a file; its bar links to the Graph of its Clone.

### The graph

Beside the commits, their graph (`views/commits/`): a lane per line of commits, drawn down from a commit to the parent it waits for.
It shows by default, hidden or shown again from the header menu, which never moves it: it stays after the square, so that what opens below a row lines up with it.
It is drawn only where every commit listed comes above its parents and none is left out between, so not for a path or a search.
The column fits the lanes of the rows loaded, up to eight, until resized; lanes beyond its width are cut off.
Lanes are laid out row by row (`lanes.ts`): a row depends only on those above it, so a page loaded on scrolling goes on with the layout, and rows drawn never change.
Lanes waiting for the same parent stay apart until it comes, so that a branch joins another where it left it; lanes keep their column, so lines are straight.
Where a lane passes a row is kept once per lane, as the rows it spans, so that a row looks up only its own.
A commit listed below its parent, as the default order of git may list with clocks apart, draws no line to it rather than one that never ends.
Each row draws its part across its whole height (`Graph.tsx`), in two lines too; the node is in the middle of its first line; lanes go on beside the details opened below it.
A straight lane dashed is drawn in one piece down a row, as many whole dashes as fit its height, each with half a gap above and below, so that its dashes are even in rows of any height and meet with a gap as any other; in the band, while a row comes in, they stay put from where they meet it.
Its dashes and gaps are whole device pixels, at the ratio of the moment, followed as it changes, e.g. with the zoom of the window: so each dash is drawn as long as the others, wherever the piece starts, e.g. below a node a fraction of a pixel down; the gaps differ by a pixel at most.
The solid lines of a row start a little above it, under the ends of those of the row above, so that no seam shows where rows meet at a fraction of a pixel.
Nodes are drawn as most graphs draw them: a commit a dot, a merge a ring around a dot, HEAD a larger, thicker ring, what is not committed a dotted ring, joined to HEAD by a dotted line.

Colours:
- the line of the start, in lane 0, takes the accent;
- a lane a branch starts takes a hue from the name of the branch (`hues.ts`), the same in every session, at the lightness and chroma of the theme (`--hue-*` in `theme.css`);
- a lane no branch starts, e.g. the side of a merge, takes a muted hue, from the commit it leads to, so that it stays as pages load;
- in the Graph View, the line of a Checkout keeps its colour as commits are made on it: what is not committed starts it in the colour of the branch of the Checkout, and a Checkout detached, or on a branch hidden, takes a muted hue from its name;
- the badge of the branch leading a line, and of its remote-tracking branch, is framed in the colour of that line.

Words:
- *Lane*: a column of the graph, in which a line is drawn from a commit down to the parent it waits for.
- *Passing*: a lane neither ending nor starting in a row.

## Graph

The Graph View shows the commits of a whole Clone with their graph (`graph?clone=…`), as History shows them ([the graph](#the-graph)), from the same list (`views/commits/`).
It walks all local branches and the HEAD of each Checkout of the Clone, detached ones too, less the branches hidden (`hide`): `/api/history` with `branches=local`.
Or, Worktrees only (`branches=worktrees`), the branches checked out in its Checkouts and the default branch: where the Checkouts stand, in the fewest rows.
The branch filter, a picker at the start of its bar, chooses which: it lists the branches walked, the default one first, each shown while ticked, with "only" to hide the others, and "Show all".
"Go to…", after it, goes to a local branch, tag or commit picked, as a chip goes to its HEAD (below): commits are searched for in the walk, and what git resolves typed (`main~3`); a hidden branch picked is shown again; the address keeps nothing of it.
Where the lines laid out ahead have not reached it, `/api/graph/lines` until it says first whether it is on the walk at all, so that a tag elsewhere is said not to be shown at once, not after loading every page.
Hidden branches are kept by name, so that a branch made later shows; a hidden branch still shows its commits where a shown one leads to them, as the filter says, but no badge, and names no lane.
It lists topologically by default, or by date (`order=date`).
Or, a toggle in its bar, branch tips only (`tips=only`), in both orders: only the commits where something happens, in one answer of `/api/history` with `tips` (`tips.py`), and below each whose line leaves out any, a row of its own, a stretch, counting them, "12 commits, Oct 3 – Nov 10", muted: how many, and the days of the oldest and newest, as its subject, its other columns empty; its tooltip names the branch at the tip of its line and the commits it is between.
Its lane passes its row dashed, without a node; a commit is drawn with the parents its lines end in, from the `lines` of the answer, a merge whose sides are not drawn as a commit.
The HEADs are among those kept, the lines of their chips laid out from the rows themselves; that of a Checkout on a hidden branch only with something not committed, to show above it, where the walk has it (`keep`).
A click on a stretch, or Enter on it, shows all commits again and goes to its commit, at the top, those it left out below it, as "Go to…" goes (the button saying so while it loads); "Go to…" a commit on the walk but not kept shows all commits again too, once branch tips only have come, and one not on the walk keeps them, said not to be shown; the chips go to their HEADs, all kept, those of hidden branches once shown again.
Its default branch keeps lane 0 and the accent, pinned to the left from the top, as `/api/graph` names it, unless hidden, when no line has the accent; the HEAD of each Checkout is drawn as HEAD.
A branch listed above it that merged it draws its side to it in a lane of its own, joining lane 0 where its line starts.
Its bar has the order, branch tips only, the look of the list and a refresh, which asks again for the commits and for `/api/graph`; both are asked again as History is, and when the GUI regains focus.
A branch moved without a checkout, e.g. by `git branch -f`, shows only then: the Watcher reads the reflogs of HEADs.
The tab says `Graph: proj`, whether it shows Worktrees only, branch tips only, and how many branches are hidden: `Graph: proj, tips only, 2 hidden`.
Once its rows scroll under the header, a row stays below it, as sticky headers do: the tips of the lines going on below the row at the top that start in it or above it, their nodes in their lanes, their badges by lane, in one line cut off at the end of the column; a tip slides into it with its row, its node and badges, and stays as its row passes under; while a row comes in under it, the part of the graph in that row is drawn in it as it is, but not above a tip that stays, and a tip whose line ends in that row is pushed out by it; lines without a badge, or opened by a merge, pass; a click on the badges of a tip goes to it, and rows gone to come below the row (`tipsBand`).
Below a stretch at the top, its lane passes the row dashed, as below the stretch itself.

Its Checkouts:
- the badge of a branch checked out says where, by the icon and name of the Clone or Worktree; a detached HEAD has a badge of its own, `detached`, with the HEAD icon and where; badges come first for the default branch, then for branches checked out, other local branches, remote-tracking ones and tags;
- what is not committed in a Checkout, from its State, has a row above its HEAD, with links to its Changes and Diff;
- below the bar, a chip per Checkout, neutral as the buttons of the bar, marked at its start in the colour of the line its HEAD is on, as its badge is framed: its name, its branch or `detached at abc1234` in the words of git, and how far it is ahead of the default branch and behind it (`↑3 ↓12`, zero parts left out; the default branch against its upstream), said in words in its tooltip;
- the lines of the HEADs come from `/api/graph/lines`, laid out ahead of the list as it will lay them out, up to 10,000 commits, until all HEADs have come: the colour of a line comes only from the rows above it, the line of a HEAD may be that of another branch, and a HEAD may be far below the first page; until then a chip has no mark, but on the default branch the accent, whose line is pinned from the top;
- a click on a chip goes to its HEAD: older pages load until its row is listed, then it comes in at the top, with what is not committed above it, flashed as a tab is, and focused, unless the focus went elsewhere meanwhile, e.g. to a Terminal View; the focus ring shows only once keys are used; after 300 ms, as most are done by then, the chip turns, its tooltip and a live region saying how far, and a click on it stops, as Escape in the View does; its chip says with a warning if no page lists it; a note above the list would move it;
- the chip of the Checkout the Graph is at is marked, filled as a toggle that is on: the Clone, or a Worktree (`at`), as opened from its row in Repositories; a click on a chip is a jump only, and keeps the address;
- the chip of a Checkout whose branch is hidden is faint; a click shows the branch again.
It opens from the rows of Clones and Worktrees in Repositories, and from the bar of History.

## Explorer

The Explorer View shows what a Directory holds, as a tree (`explorer?path=…`), on disk, as `/api/files` lists it: any Directory this user may list, the home directory without `path`.
With `root`, it never shows a Directory above that one, `root` itself without `path` or for a `path` outside it.
`root` shapes the View only: the Server lists any Directory for the Token, as the command line would.
The bar shows the path, from the name of `root`, else from `~` under the home directory, as breadcrumbs, each showing that Directory instead, in the same Panel; it shows once the home directory is known, so that it does not change from `/home/me` to `~`.
"Go into folder", in the menu of the row of a directory, shows that directory instead, as the breadcrumbs go back up.
The bar makes a new Terminal in the Directory shown; where it lies in a registered Checkout, it links after that to its History, Changes and Diff, as the row of the Checkout in Repositories does, after the reload button, as Changes and the Diff place theirs.
Directories come first, then files, by name as people sort them: case ignored, numbers by their value, as VS Code does.
A directory opens and closes; it is asked for once opened, or once pointed at or focused, so that opening shows it at once.
A directory known to show nothing, once its listing came, opened or asked for ahead, or as the size column says `0 items`, has no chevron, keeps its closed icon and opens nothing, as VS Code has it; one holding only hidden entries is so while they are left out.
What is opened is kept per browser for each Directory shown (`hephaistos.folds.explorer`); "Close all folders" closes them.
A directory holding just one directory and nothing else opens through it, the two shown joined: `src/hephaistos`; not a symlink, which may lead back to a directory above it.
A registered Checkout's top is never joined, as its own row says what it is: a directory holding only it keeps its row, the Checkout its row below.
Hidden entries, whose names start with `.`, show in italics, as the file system hides them; a toggle leaves them out, kept per browser for all Explorers (`hephaistos.explorer`).
Names are coloured as git's letter for them says, as Changes colours its kinds of change: added and untracked green, modified, renamed and type changed amber, unmerged red; directories with changes below them amber.
Ignored entries show quieter, as does `.git`, git's own, so that the colour says what git tracks: a hidden directory git tracks, as `.github`, shows in italics in the colour of the tracked.
A column shows the letter, or a dot for changes below a directory; its tooltip spells out what is staged and what is not.
A file's size shows its amount, then its unit; a directory's, its number of entries, as GNOME's Files shows it, then `items`; either in a box as wide as the widest, so that all numbers line up.
The size and the time last modified are columns hidden until shown, as each costs a `stat` per entry: what a directory holds is asked for twice, its names and kinds to show at once, then git's letters and the shown columns' fields to fill in; showing another column keeps the fields shown until its answer comes.
On an invalidation or focus, only the second is asked again, as it holds the names too.
Icons say what an entry is: a directory, open or not; a Checkout's top, registered; a symlink, to a file or a directory, or pointing nowhere, in the problem colour; a directory this user may not list (403); else a file's kind.
A file's kind comes from its name: exact names first, ours then GitHub's Linguist's (`CMakeLists.txt`), but for locks and configs, which our extensions say better than Linguist's formats (`uv.lock`); then extensions, our own table first, for binary files and some we show otherwise, then Linguist's, by the language's type or, for a few, the language (`components/files/kinds.ts`).
Extensions Linguist leaves undecided, as languages of different types claim them, are listed in a test, so that an update leaving more fails there.
Files open nothing yet.
Pointing at a row shows its links after its name: a new Terminal in a directory; its History, inside a registered Checkout or for the top of one, all its files, not for what git ignores or does not track, as it has no commits of those, nor for `.git`, and before it its Diff since HEAD, for a file with changes.
Its menu has them too, after going into a directory, then copying its absolute path, and its path in its Checkout.
What was copied shows in the status bar for a while (`notice.ts`).
A file's row is marked while a Diff of it comparing the working tree, either way, is shown in any Group, from wherever it was opened: it is about the file as the Explorer shows it, on disk; a commit's changes or the staged ones are not.
It is asked again on an invalidation, on focus and by its reload button.
The Explorer opens from the row of a Checkout in Repositories, limited to it (`root`), and from the View menu, at the home directory.
Its menu has the new Terminal, "Terminal", after going into a directory.

### Finding by name

The Explorer finds files and directories below its Directory by name, in the find row ([interaction](interaction.md#find)), opened by its bar's button or Ctrl+F.
It matches names as typed, or, where what is typed has a `/`, paths below the Directory: `explorer/col`.
The Server lists every path below once as the row opens (`/api/files/paths`), and the find row's worker matches them, so typing asks for nothing; the list is asked again on focus and by the reload button, not on invalidations, as listing all may take seconds.
It finds what the tree would show: hidden entries only while they show; what git ignores only with the row's own toggle (`ignored` in the fragment), as ignored directories such as `node_modules` would drown the rest.
The tree shows only the matches, in the directories holding them, each directory its own row, not joined, as each may be a match; a directory matched that holds no other match opens to all it holds.
It shows the first 1,000 paths matched, in the order listed, and the row says so, as it says when listing stopped at `files.max_paths` or after `files.search_seconds`; its limit counts paths, not matches, as a name may match many times.
Entries and paths that the Server leaves out, as their names are not UTF-8, are counted in a last row of their directory, and in the find row: "3 items not shown: their names are not UTF-8"; so are files in the Changes View and in the stack of the Diff View.
Where all the changes of a comparison were left out, these Views say so, not that there are none.
The History View and the Revision picker say so of refs below their lists, "1 branch and 1 tag not shown: their names are not UTF-8", and the Graph View of Branches and of the Checkouts whose paths or Branches are not UTF-8.
While it finds again, or lists the paths again below the same Directory, it shows what it found before, in the paths it found it in.
Their rows show at once from the list, their fields once their directories' listings come; a directory holding matches is asked for once its row comes into view, or near it, not all at once.
Until it has found something, it says it is finding, rather than show the whole tree.
The directories holding matches open for the search only, apart from those kept; folding one, or "Close all folders", hides its matches until the search ends or looks for something else, which starts with all its directories open.
Enter and Shift+Enter step through the matches in the tree's order, opening the directories holding the one stepped to and scrolling it into view below the rows stuck above it.
Closing the row shows the tree as kept, with the directories holding the match stepped to opened, scrolled to it.
Showing another Directory searches that one.
