# Interaction

What the GUI's elements do when clicked or typed at, and the words for them.
These words are lowercase design words for the GUI; the capitalised terms are the [glossary](../../glossary.md)'s.
How each looks is in [looks](looks.md).

## Words

### Links

A link shows something: another View (`ViewLink`), or a page outside the GUI (a forge's logo, `ForgeLink`).
A new Terminal in a directory is a link too (`TerminalLink`), the same button: each click makes another Terminal, then opens its Terminal View as a link opens a View.
The buttons of a row and its menu come from one list of `Link`s (`views/links.tsx`), so that they cannot differ.
A click opens it in its own Group, the middle button or Alt+click beside it ([layout](layout.md#opening)).
A link to a View that needs no look is greyed out, e.g. a Checkout's changes when it has none.

### Buttons

A button does something in place and has no state: refresh, close, swap, the next match.
An icon alone is an `IconButton`; words are framed, maybe after an icon (`.action` in `components/controls.module.css`).
No button is filled.

### Toggles

A toggle (`Toggle`) has a state.
It has one icon where it turns something on or off, e.g. matching case.
It has two icons where it switches between two separate modes, e.g. side by side or inline; the mode in effect shows as on.
Of two modes, the one showing more comes first, e.g. side by side, wrapped, whole files, all files unfolded.
This is a guide, not a strict rule.

### Pickers

A picker is a framed field that opens a list to choose from: a Revision picker, a filter's button in two lines, the sort in two lines, the Database View's table.
The last two are `Picker` (`components/Picker.tsx`), our own, as the browser's `select` does not follow the GUI's look; one-choice filters share its menu (`PickMenu`).

### Rows

A row of a list is one of four kinds:
- with a chevron in its first column, it opens its details below it;
- with a chevron, it folds the rows within it;
- without a chevron, it opens a View, as a link does, e.g. a file of the Explorer or a Terminal, and is marked while that View is shown;
- or it is plain and does nothing.

Every row is filled grey under the pointer, so that a long row reads as one.
Only rows that do something show the hand cursor.
How lists work is in [lists](lists.md).

### Icons

Where space is short or icons repeat, they stand alone, named by their tooltips: a column of icons down a list's rows, a View's bar, a set of toggles and buttons.
Where there is room and their names help, icons carry their names: a single link, a short list of Views, a menu.
An icon beside data (an Event's kind, a subject's type, a commit's hash) labels it and does nothing.
This is a guide, not a strict rule.

An icon in a View's colour leads to that View ([looks](looks.md#fills-and-colours-by-state)).
Grey icons work within their own View: toggles, filters, copying, layout.

### States

- *Hover*: under the pointer.
- *Focus*: where the keys are; in menus and pickers, the pointer moves it too.
- *On*: a toggle's lasting state.
- *Marked*: content shown as current, e.g. a row whose View is shown, the Revision picked.

### Fold, collapse, expand

- *Fold*: a row, file or directory reduced to its header by a click on it, its contents hidden; another click unfolds it.
- *Collapse*: unchanged lines of a diff left out, a separator standing in for them.
- *Expand*: show collapsed lines again, by their separator.

Lines collapse; rows, files and directories fold.

## In place or another View

A link shows another View.
A View changes itself, in its own Panel, only through its own parameters: a filter, a Revision picked, a table of the database.
The Group's back (the mouse's back button, Alt+←) returns from either.

## Wording

The GUI's text is in sentence case, its terms lowercase: "this checkout", "No events match", "Open a view".
A View's name keeps its capital where it names that View: "the Status view", tab titles, the "+" menu ([glossary](../../glossary.md)).

## Tooltips

Tooltips are native (`title`).
An icon alone has its label as its tooltip.
A cell has its own where it adds something (a full time, a status spelled out), else its whole text, as it may be cut off.
A list's header says what the column shows, if its label does not.
A tab's tooltip is its whole title.

## Keys

- Ctrl+W closes the active Panel, or the active empty Group, and so does Ctrl+Shift+W, also in a Terminal View, where Ctrl+W goes to the program; only the Desktop passes either to the page ([layout](layout.md#empty-groups)).
- Ctrl+F goes to the active Panel's search field, the one its View names (`views/keys.ts`), or presses the button opening it, e.g. the Diff's find bar; else the browser finds in the page.
- Alt+← and Alt+→ go back and forward in the active Group ([layout](layout.md#going-back-and-forward)).
- In the Desktop, its window keeps Ctrl+Shift+R (reload), Ctrl+Shift+Q (quit), Ctrl+Shift+I (developer tools), F11 (full screen), and Ctrl+=, Ctrl++, Ctrl+- and Ctrl+0 (zoom), in every View; Ctrl+R, F5 and Ctrl+Q reach the page ([desktop](../desktop/desktop.md#the-window)).

A letter of a key is the one typed, in either case; where that is not Latin, e.g. on a Cyrillic layout, it is the one at the place of the key on a US keyboard (`event.code`), as the Desktop does.

In a list, as VS Code's ([lists](lists.md#rows)), on the row focused:
- ↑ and ↓ go to the row before or after it, PageUp and PageDown a page of rows, Home and End to the first or the last; ↑ on the first stays there.
- → unfolds it, or opens its details; on a row unfolded, it goes to the first row within. ← folds it, or closes its details; else it goes to the row holding it.
- Enter and Space open it as a click does: its details, its rows, or its View.
- Escape closes its details, also from within them, and focuses it again.
- The menu key and Shift+F10 open its menu; on the header, the header's.
- Tab goes through what it holds, its links, its actions and its details, then out of the list; Shift+Tab back, then to the header.
- A key that does nothing there is left to the page, e.g. Escape; with Alt, the arrows are the Group's, back and forward, and Enter opens beside.

## Controls

React Aria Components (`react-aria-components`, unstyled), styled with our tokens, provide controls beyond the browser's own.
Menus and popovers open by our own buttons (`Pressable`), for their tooltips: the "+" menu, filters (a menu for one choice, a dialog for many), and the other pickers (`Picker`).
The button of the View menu says its name, so it is a React Aria button, without a tooltip.
Every right-click menu is a `ContextMenu` (`components/ContextMenu.tsx`): those of rows (`RowMenu`), of a list header (`ColumnsMenu`) and of the Terminal View.
React Aria opens it (`useContextMenu`), by the right button, a long press, the menu key or Shift+F10, and keeps the browser's own menu from showing; its popover lies at the point asked for (`getTargetRect`), drawn over the page, so where the element sits, e.g. in a Panel, does not move it.
In a Terminal View, xterm.js sends Shift+F10 to the program and cancels it, so of the two keys only the menu key opens it.
By a key, its first item has the focus, and it opens below what was focused, in a list; closed, it gives the focus back to where it was.
A right-click elsewhere while it is open closes it, and is left to the browser, which shows its own menu, the Desktop none; on the header of the list whose header menu is open, it opens that menu anew there.
React Aria's `MenuTrigger` with `trigger="contextMenu"` does not fit these: it takes what opens it to be pressable (`usePress`), whose handling of clicks and keys would take those of rows and of xterm.js.

### Search field

A search field (`components/SearchField`) puts its text in the View's parameters at each key.
The View asks with it once typing pauses (`useDebounced`), or on Enter.

### Revision picker

A Revision picker (`components/GitRevisionPicker`) has fixed rows (working tree, index, HEAD) and tabs of branches, tags and commits, as each use chooses.
Its list (`RevisionPopover`) is made each time it opens; two buttons open it: one holding the Revision picked (`GitRevisionPicker`), and one that only goes to it, saying "Go to…" (`GoToRevision`, in the Graph View).
All comes first: a few of each, with a row leading to their tab.
Typing shows All, filtered.
Refs are filtered in the browser and ranked: the same name, starting with it, at a word's start, within.
Commits are searched by the Server, from HEAD, everywhere, or in the walk of a graph.
An exact name, or a hash's commit, comes on top.
A kind's tab lists all of it, virtualized; commits load more on scrolling.
Enter picks the first row; with none, it resolves the text as git does.
Ctrl+← and Ctrl+→ move between tabs.
Refs are named by their full names (`refs/heads/main`), never mistaken for another ref or a Revision, and shown short.

## Find

Find searches a View's content from a row below its bar (`components/find/`), opened by a button at the bar's end or Ctrl+F.
Where the View is narrow, its field narrows, down to a few words, before what follows it wraps.
The Diff finds in its diffs ([views](views.md#finding)), the Explorer files and directories by name ([views](views.md#finding-by-name)), with a toggle of its own; Terminals are to follow.
It matches as typed, or matching case, whole words, or a regular expression.
Regular expressions are those of JavaScript, with `\w`, `\b` and `\d` meaning words and digits in any script, as whole words do.
What is typed is looked for once typing pauses for 150 ms, or at once on Enter, an option or leaving the field: each key draws the field alone, not all the View shows, which may be many rows.
It says which match of how many, from the first, and why there may be more than shown.
While it looks, its search icon turns, as the reload button does.
Enter and Shift+Enter go to the next match and the one before; Escape closes the row.
The match stepped to stays current while it is found again: where the order moves it, as the content is asked for again or more of it comes, or the case is matched; until other text is looked for, which makes the first current.
Matches are marked on what is drawn, the current one stronger, its line too: in a diff by the CSS Custom Highlight API, as its renderer draws its lines itself; in a list's names by `<mark>` (`components/find/Marked.tsx`).
The current match is brought into view, also from lines not drawn yet; once only, not again as its diff is drawn anew, e.g. an untracked file's scrolled away and back (`seen`).
What is looked for is in the address's fragment while the row is open (`find=`, and `case`, `word`, `regex` while on); the current match is not.
Matching runs in a Web Worker, ended after 5 s, so that a regular expression running away cannot hang the page.
It runs on the page only where there are no workers (WebKit's tests).
