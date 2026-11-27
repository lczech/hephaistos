# Looks

How the GUI looks, and where each look is set.
The words for elements and states are [interaction](interaction.md)'s.

## Styling

Styles are CSS modules and the custom properties of `theme.css`, with VS Code's greys.
dockview's light theme gives sizes, with its colours from `theme.css` (`layout/dock.css`), so it follows light or dark as the page does.
Each look is set in one place.
`theme.css` names the colours, sizes, widths, opacities, weights and fills.
The controls' looks are in `components/controls.module.css`: icon buttons, word buttons, fields, menu items.
Text's looks are in `components/text.module.css`: notes, cut-off text, code, figures, dimming, a page's padding.
They are used directly, composed (`composes:`), or through components: `IconButton`, `ViewBar`, `List`.
`List` also draws groups of rows, the quieter second line in two lines, and figures for times and counts, by column ([lists](lists.md)).

### Composing

A class composing a look sets none of its properties again, as the build keeps no order between stylesheets.
Variants go through the custom properties a look reads, which what holds it may set too: `--icon-size`, `--icon-pad-y`, `--icon-pad-x`, `--inline-margin`, `--inline-start`, `--item-padding`.
A second class on the same element names both (`.link.named`).
So a View's bar sizes all it holds alike: its buttons and links as large as a toggle's halves, fields keeping text-sized icons.
Inline styles hand the stylesheets only values known at runtime, as custom properties (`components/cssVars.ts`).

Lines and the room around things are whole device pixels, at any zoom and scale of the screen: `theme.css` rounds them to `--device-px`, which `followDevicePixels` keeps on the page.
A line is rounded up, so that its text always fits; `--leading` sets its height in sizes of the text instead of `line-height`.
Rows made of them are then whole device pixels high too, and drawn alike, with no edge between pixels showing lighter in one row and not in the next.

### Enforced

`styles.test.ts` fails on a stylesheet's own colours, sizes, opacities, weights and state fills.
Sizes allowed are 1px hairlines, `ch`, `lh`, percentages and viewport units.
It also fails on a composed property set again.
A lint rule (`gui/lint/inline-styles.grit`) rejects other inline styles.

## Light and dark

Light or dark is decided in one place (`theme.ts`): the setting `gui.theme`, `system` following the system's as it changes.
It is said as `data-theme` on the page's root, which `theme.css`'s dark colours and the browser's own controls (`color-scheme`) follow; diffs get it as their scheme.
Like the other `gui` settings, it applies once the Daemon restarts.
The desktop app's window, before its page loads, follows the system.

## Fills and colours by state

- Hover is grey: lighter for rows (`--fill-hover-row`) than for controls, fields clicked to open, and menu items (`--fill-hover`).
- A toggle on is a stronger grey (`--fill-on`).
- Content marked is the accent (`--fill-marked`), the only fill in it: a row whose View is shown, the Revision picked.
- What is on or marked is a step stronger again under the pointer or the keys (`--fill-on-hover`, `--fill-marked-hover`).
- Keyboard focus outlines a control in the accent.
- A resize line, in the header between columns, is a thin line as high as the text (`--line`); under the pointer, wider, darker grey and as high as the header; the accent while dragged.

The accent, orange, marks important current state, in the GUI or coming from git.
It is the highlight colour for what should be visible at a glance.
In the GUI: a row whose View is shown, keyboard focus, a filter in effect and the button clearing filters, a drag in progress, the tab of a View just focused.
In git: the refs at a commit, HEAD's too.
A toggle on is grey.
Nothing else is orange, but colours by name, e.g. the lanes of a commit graph and the badges of their branches, which take any hue ([views](views.md#the-graph)).
They are drawn at one lightness and chroma per theme, so that all read alike (`--hue-*`, `hues.ts`).

Text saying that something is wrong or gone is yellow (`problem` in `text.module.css`).
That covers a failed load, a removed Worktree, an unregistered Clone, a missing branch, a commit nothing leads to, and the Server's warnings.
A refusal by the Server reads "Cannot show this:" and its message; a request that failed reads "Could not load:" (`loadErrorText`, in every View).
Where a way on exists, a button follows, e.g. "Since HEAD" when a compared branch is gone.
Notes that only say why nothing shows, e.g. loading or no changes, stay grey (`note`).

An icon of a View is in its family's colour, the same in both themes (`views/families.module.css`): git's orange for git's Views (Changes, Diff, History), violet for overviews (Repositories, Events), blue for files (Explorer), teal for this Machine's own (Status, Log, Config, Database), green for Terminals.
It is so in tabs, in View bars, in lists of kinds, and in links beside content, e.g. a file's header in a Diff.
In a list's rows, where links repeat, they are grey until the row is hovered or holds the focus.
A test keeps the families' colours to icons of Views.
The health icon in the status bar is coloured by the health instead: green, yellow, red, or as text while connecting.
So are the icons of the checks in the Status View: green when ok, yellow for a problem, grey for a note.

The tab shown in the Group that has the focus is underlined in the accent (`--mark-line`, `layout/dock.css`).

Lines between Groups and between a list's groups of rows have their own colours (`--divider`, `--line`).

A Terminal View takes the colours of the theme unless `[gui.terminal]` sets them: its text and background (`--text`, `--background`), and its selection, a grey seen through, which reads alike over light and dark, so the same in both themes (`--terminal-selection`); it reads them from the page, as the theme shows them ([views](views.md#terminal)).

Scrollbars are as VS Code's (`scrollbars.css`): no track, a quiet thumb (`--fill-scrollbar`), lighter while the pointer is over what scrolls, lighter again over the thumb, and most while dragged.
The diffs keep their renderer's own, whose layout counts on their size, in the same shades; Firefox shows only the thumb's colour.
A Terminal View has the scrollbar of xterm.js, as wide as the others (`--scrollbar-size`), which xterm.js 6 takes from its overview ruler, whose line is hidden.
It shows only while the pointer is over the Terminal or it scrolls, so its thumb at rest is as the others are while the pointer is over what scrolls; its thumb is in the text colour of the Terminal, which stands out from its background, seen through by the same shares (`--scrollbar-share-*`).

## The title bar

The title bar (`components/TitleBar.tsx`) holds the icon and the View menu ([layout](layout.md#opening)), and at its end the buttons making columns ([layout](layout.md#columns)): Lucide's `square` and `columns-2` to `-4`.
In the Desktop, it is the title bar of the window; the window buttons come from Chromium, over its right end ([Desktop](../desktop/desktop.md#the-window)).
There it is as high as the buttons, with a line below it, and ends where they start (`env(titlebar-area-*)`).
A line parts its own buttons from the window buttons, as in the bar of a View ([toggles](#toggles)); the page learns of those from the Window Controls Overlay.
In a browser, it is as high (`--title-bar-height`; a test keeps the Desktop's alike).
Of it, all but its buttons drags the window, and a double-click maximises it.
The icon is larger than a tab icon, centred where the icon of the first tab is.
The name of a menu is quiet, as in VS Code, until hovered or opened.
The page says the bars' colour (`--bar`) as its theme colour, which the buttons take.

## Icons

Icons are monochrome, from Lucide (`lucide-react`).
One thing has one icon, defined once in `icons.tsx`: Event kinds, actions and entity types, a dot for anything else; and the health and the outcomes of checks.
A test requires one for every Event kind and chassis.
Where Lucide has none, `drawnIcons.ts` draws one from Lucide's own shapes, in its style.
A toggle or button never shows the icon of an entity, so that each icon keeps standing for its entity.

### Entities

- A Repository is a book; the Repositories View two books, as several of them.
- A Clone is a git folder; a Worktree a folder branching off another (drawn, `drawnIcons.ts`).
- A Filesystem is a drive; a Mount a linked folder.
- A Machine is its chassis: a laptop, a monitor, a server, a box for a vm or container, …; a computer if unknown.
- A commit is git's commit (Lucide's `git-commit-vertical`); the History View two on one line, following each other as it lists them, drawn as Lucide would (`drawnIcons.ts`, as the stacked Diff's several pages).
- HEAD is a circle with a chevron up; a branch is git's branch, a remote-tracking branch a cloud, a tag a tag: in pickers, badges and Events alike.
- The git branch icons stay for branches.
- The Graph View: the tips of two branches, the line of one joining that of the other (drawn), as `git-graph` of Lucide reads as a fork.
- The orders of commits: topological, a graph of two lines with the arrow of `clock-arrow-down` from Lucide (drawn, `drawnIcons.ts`); by date, `clock-arrow-down` itself.
- A Terminal is a square with a prompt (`square-terminal`); the Terminals View two of them, and a new Terminal one open at a corner, with a + (both drawn).
  Its statuses are squares too: at its prompt `square-chevron-right`, a program running `square-chevrons-right`, closing `square-dot`, what is left in it, ended `square-check`, exited with another status `square-x`, killed by a signal `square-exclamation-point`, lost `square-dashed`.

### Actions

Registering and unregistering show the icon of the entity with + and − where Lucide has one (book, folder), else a square with them.
git adding and removing show a diamond with + and −, after the git logo.
What observing finds shows a circle's (missing, found).
On Terminals, closing shows `square-power`, Kill `skull`, Restore `rotate-ccw-square`, and renaming `square-pen`.
Entity icons show where a row's type is not otherwise clear, e.g. an Event's subject, not in the Repositories tree.

### Placing

Icons beside text sit a little above the middle of its capitals, by two values in `theme.css`: `--icon-drop` inline, `--icon-lift` when centred.
There are no nudges per icon.
A `TextIcon` (`components/TextIcon`) lines up either way, sized by its context (`--icon-size`).
An icon beside text labels it and does nothing on hover.
An icon alone is a button or link, muted until hovered or focused, its label its tooltip ([interaction](interaction.md#icons)).

### Logos

Brand logos are only for links to forges (`forges.ts`), from Simple Icons (`simple-icons`, CC0, imported one by one).
Each kind of View has an icon, shown before its tab's title (`layout/ViewTab.tsx`, around dockview's own tab) and in the lists of kinds.

## Text

What Views show takes its size and font from `[gui.text]`, code from `[gui.code]` (`look.ts`), the Terminal View from `[gui.terminal]`, by default those of code ([views](views.md#terminal)).
The App applies them, and light or dark, in layout effects (`usePageLook`), and gives its Views the look it applied (`LookContext`), with the settings `[gui.terminal]`: a View that reads it from the page, as the Terminal View reads its colours and font, follows that look in a passive effect, which runs after the layout effects of the same commit, and so reads the page as applied.
Passive effects would not do, as those of the Views, its children, run before those of the App; nor would the settings read by the View itself, as TanStack Query may tell the View of them a commit before the App.
That look is a new object only as what it holds changes: `[gui.terminal]` is selected from the settings (`useConfig` with `select`), which TanStack Query keeps the same object while it stays equal, so that another setting, e.g. `gui.diff.context`, restyles no Terminal View.
Tabs, View bars and the status bar keep theirs, so zooming is not needed to read.
Controls (buttons, fields) take the font of the text around them, not the one each browser gives them, so that they and their icons, sized by `em`, look the same in all browsers.
Monospace among text is a little smaller (`--mono-size`), as its letters look larger.
Tabs are at most `--tab-width` wide, a longer title cut off.
Numbers show their thousands apart (`1,234`), a count with its noun singular for one alone, a + where a list was cut (`12+ files`); words listed read `a, b and c` (`text.ts`).

## Toggles

A toggle (`Toggle`, in `components/ViewBar.tsx`) of one icon looks as an icon button does, grey while on.
A toggle of two modes shows both icons side by side, framed, each with its tooltip, the one in effect grey; a click switches to the other.
A mode chosen that waits, e.g. side by side until the Panel is wide enough, shows on but faint, its tooltip saying why.
In a View's bar, a line parts the toggles from the links after them.
The Diff's toggles of all files show its pages with a file header's chevron, down or right; directories as a tree or a list show Lucide's `folder-tree`, or its folders with a line before each.
