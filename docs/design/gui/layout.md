# Layout

How Views are placed in Panels and Groups, addressed, opened and kept.
Decided in [ADR 005](../../decisions/005-gui.md); the terms are the [glossary](../../glossary.md)'s.

## Views and dockview

dockview (`dockview-react`) provides Panels and Groups.
Only `layout/` uses it; a lint rule rejects imports elsewhere.
`views/` has a directory per kind of View; what several kinds share is beside them, e.g. `views/comparison/` for the Changes and Diff Views, whose directories never import each other, nor it them (a lint rule).
Each kind is named, with its icon, in `views/kinds.ts`, and its component is in `views/index.ts`.
A View gets its parameters as props, with ways to change them, its tab's title and the tooltip below it (`setTooltip`), to close its Panel (`close`), e.g. a Terminal View once its Terminal closed by Ctrl+D, and to tell what closing it would lose (`setLoss`, [closing](#closing)).
Views open other Views through `useOpenView` (`views/opening.ts`), which `layout/` provides with our `openView`, never dockview's API.
From within a Panel, a View opens from that Panel's Group.
From elsewhere, e.g. the status bar, it opens from the active Group (`layout/ViewOpener.tsx`).
The health icon in the status bar opens the Status View.
The health is lost while disconnected, waiting until connected, a warning for each problem, and good otherwise.
Problems are those of the setup, as the Daemon last checked it, whether this GUI fits the API, and how the Daemon runs: a failed pass or Server, a stalled Watcher, or what the last pass could not observe, e.g. Terminals.
Its icon is a lucide circle: dashed, with a check, with an exclamation mark, or with a cross.

## Addresses

A View's address is written as a URL's path, query and fragment, each part's values encoded (`URLSearchParams`), the parameters sorted.
Its kind and parameters say what it shows: `events?repository=…`.
Its fragment says how it is looked at, e.g. sorted or searched: `diff?…#find=beta`.
A parameter with several values repeats: `kind=clone&kind=worktree`.
Each View decides which part a value goes in as it sets it.
What changes which things it shows (a filter, a comparison) is a parameter.
What only changes how they are shown (their order, a search in them) is in the fragment.
Addresses differing only in their fragments name the same View (`viewKey`).
A link to it marks it as shown and focuses it, as it is looked at there.
Going back and forward steps through fragments too.
A Panel keeps its View's address in dockview's Panel parameters, which the View can change, e.g. by filtering, and which are saved with the Layout.
A Panel's ID is random, as a Panel's View can change.
The page's own fragment carries the token (`#token=…`).

## Opening

Each kind that stands alone says where it is offered (`views/kinds.ts`); Changes, Diff and History need a Checkout, and the Graph a Clone, so they open only from other Views.
The View menu, in the title bar, lists all that stand alone, by family, and opens one in the active Group.
"+" in each Group's tab bar and an empty Group list those at hand: Repositories, Events and Terminals; the others are only in the View menu.
Views open other Views by links ([interaction](interaction.md#links)).
A link opens by a click in its own Group, and beside it by the middle button or Alt+click, as browsers open a link in place or in a new tab.
Ctrl and Shift stay free for selecting in lists.
Beside is the Group touching it on the right, else below, left or above (`layout/beside.ts`).
Of several Groups on that side, it is the topmost (right, left) or leftmost (below, above), by their sizes on screen.
A Group alone is split, to the right.
Opening a View that a Panel shows focuses that Panel, its tab flashing in the accent for a moment to show where it is.
Two Panels may show the same View.
Later, Views also open from sidebars (dockview's edge groups) and a command palette.

## Columns

The title bar's buttons make one to four columns of Groups side by side, of even widths (`layout/columns.ts`).
They deal every tab, in reading order (left to right, top to bottom), into that many runs, the longer ones first, differing by one tab at most.
So going from one count to another and back gives the same Groups again, while no tab opens, closes or moves in between.
With fewer tabs than columns, the last columns are empty Groups, whatever `gui.keep_empty_groups` says; empty Groups before are dropped.
Each run reuses its first tab's Group, unless an earlier run did, so that the Group keeps its steps back and forward; other Groups close.
Each Group shows the first of its tabs that was shown, else its first; the focus stays on its tab.
No tab stays a preview.
The buttons make no rows; rows made by hand within the columns stay while the button pressed is the one for the current count.
That button is pressed while the top has that many columns, rows within them or not; pressing it again only distributes their widths.

## Sashes

Double-clicking a sash, the line between Groups that drags to resize them, as dockview and VS Code name it, distributes the sizes of the split it divides: all its parts, side by side or one above another, not only the two beside it (`layout/sashes.ts`).
Splits within those parts keep their sizes.
Dockview distributes the sizes of a split's parts as a Group is added to it and removed (`distributeViewSizes`), so `layout/splits.ts` does that, beside one of the split's own Groups or at the top's edge; the column buttons distribute the top so too.
A split of splits only, e.g. two rows of two Groups each, is sized through a Group of each part instead.
Dockview has no event for the double-click of a sash, nor a way to name the split of a sash, so `sashes.ts` alone reads its elements: its sashes (`dv-sash`) and how its grid nests them.
A browser test keeps watch on both, for when dockview changes.

## Previews

A link opens its View as a preview, unless its kind is never one (`previews: false` in `views/kinds.ts`), e.g. a Terminal View, whose Terminal the next preview would close: it opens as an ordinary Panel, also from the Terminals View, and one a saved Layout holds as a preview is restored as an ordinary one.
A Group has one preview at a time, which the next preview replaces, also when that preview opened it: the Panel stays and its View changes.
A preview's title is in italics.
It becomes an ordinary Panel once its tab is double-clicked, once it is changed (filtered, sorted, …), or once it is dragged to another Group.
A double click on a link does not keep it, as its second click would land in the View opened.
Whether a Panel is a preview is a Panel parameter beside the parameters of its View, so the Layout keeps it.

## Going back and forward

Each Group goes back and forward through the Views it showed, as a browser tab does (`layout/visits.ts`).
The mouse's side buttons do so over a Group's tabs, its View or its watermark.
Alt+← and Alt+→ do so in the active Group; the page takes them from the browser.
Each address a Group shows is a step: one in another Panel, or another in the same Panel (a link replacing a preview, a filter, another Revision compared).
Keys typed in a row, e.g. a search, make one step, until typing is done: Enter, or leaving the field (a run's number in `layout/dock.ts`).
Going back shows a View again in its Panel, or as a preview where the Panel is gone.
A Group kept once its last View closed ([empty Groups](#empty-groups)) keeps its steps, so going back there shows that View again, as a preview.
Only closing makes a Group empty as a step: a Group empty for a moment, e.g. while its last tab is dragged out, keeps Forward.
The steps are kept until the page is left.

## Empty Groups

A Group closes when its last Panel closes or moves away, unless it is the last Group.
With the setting `gui.keep_empty_groups`, it stays, so a Layout keeps its shape (dockview's `closeEmptyGroups: false`).
An empty Group offers the Views at hand.
An empty Group other than the last offers to close; so does Ctrl+W.
Ctrl+W closes the active Panel, or the active empty Group, and so does Ctrl+Shift+W, also in a Terminal View, where Ctrl+W goes to the program.
Only the Desktop passes them to the page; browsers close their tab.

## Closing

Every way of closing a Panel goes through one function of `layout/` (`closeAsked` and `mayClose` in `layout/tabs.ts`): its close button and a middle click on its tab (`closeActionOverride` of dockview), Ctrl+W and Ctrl+Shift+W, and another View shown in its place, back or forward; a View closing its own Panel (`close`), e.g. as its Terminal closed elsewhere, does not.
A View tells what closing it would lose while it would (`setLoss` of its `ViewProps`), e.g. a Terminal View, and the Layout knows nothing of what it is about; what a View told goes as another View shows in its Panel, or the Panel closes.
Such a View keeps its preview, so that the next preview opens beside it rather than replacing it.
Before closing such a Panel, the Layout asks its View, which lets go of what it holds where that loses nothing, e.g. closes a Terminal at its prompt, or says what would be lost, or keeps its Panel, e.g. as the close failed, which the View shows itself.
A Panel whose View was never built, e.g. behind another tab of a restored Layout, tells so too, by what stands for its View, of its kind, from its parameters alone, drawing nothing (`unshownComponent` in `views/index.ts`), e.g. for a Terminal View, so that closing it loses no more than closing it shown; a Panel it keeps is shown, so that its View shows why.
What would be lost is asked about in a question, a modal dialog (`components/Dialog.tsx`, on `ModalOverlay`, `Modal` and `Dialog` of `react-aria-components`), mounted once by the Workbench (`layout/CloseDialog.tsx`): it keeps the focus within, Escape cancels, a click outside does nothing, and no key of the Workbench runs behind it, as the GUI is `inert` meanwhile and the focus outside it.
The question and its answers are those of the kind of loss, which the View gives (`CloseQuestion`), e.g. Close terminal, Keep running and Cancel for programs running, Enter taking Cancel (`autoFocus`); its text names its buttons and says what each does, as [style](../../style.md#messages) says.
Closing several Panels at once asks one question for each kind of loss, in turn, each with the text and buttons of its kind, listing all of that kind, each answer applying to all of it; Cancel keeps those asked about and asks no further; no way of closing several is offered yet.
A single Panel asked about is shown meanwhile, e.g. one behind another closed by a middle click, but not one that is to show another View, which would be a step of its Group.
A question asked while another is open is cancelled.

## Building and keeping Views

A Panel's View is built when its tab is first shown, so a restored tab never looked at costs nothing.
Until then, what closing it would lose is told for it by its kind ([closing](#closing)).
What the Views of a restored Layout need of it as a whole, not only those shown, the Workbench leaves to the kinds, as it restores it: it gives the addresses of all its Views to `useLayoutRestored` (`views/index.ts`), which `layout/` knows no kind through ([views](views.md#terminal)).
A Diff then asks for no files, and its tab keeps the title its Layout saved.
From then on it stays drawn while hidden (dockview's `always` renderer, for all Panels).
So it keeps its scroll positions, and showing it again lays nothing out anew, e.g. a Diff's lines.
Another View shown in a Panel, e.g. a preview replaced or a step back, is built anew, so it starts at its top, not at the last one's scroll positions (`showIn` in `layout/dock.ts`).
The same View looked at otherwise, e.g. with another fragment, and a View changing itself, e.g. filtered, stay as they are.
Views are drawn over their Groups, not in them, so where an element sits says nothing of its Panel or Group.
Each is drawn in an overlay of dockview (`.dv-render-overlay`), whose `transform`, `will-change` and `contain` make it the containing block of what is fixed in it: an element of a View is placed within the View, not fixed to the page, so what lies at a point of the page, e.g. a menu where clicked, is drawn over the page, as React Aria draws its popovers ([interaction](interaction.md#controls)).
Those of tabs not shown yet lie below the others, past the window, until dockview places them: the box of the Groups clips them (`overflow: clip`, `App.module.css`), and cannot be scrolled, so that `scrollIntoView` or focus in a View never moves the tabs and bars out of sight.
Shortcuts act on dockview's active Panel or Group, reaching into a View through its Panel's context.
As a Panel opens, or becomes active or shown, e.g. as its tab is clicked, the focus goes into its View, where the View says (`focusWith` of its props), e.g. into xterm.js; a View that says nothing keeps the focus where it is.
dockview moves no focus there: it still hides the View for a frame as it says the Panel became active, and a click on a tab focuses the tab after that, so `layout/focusing.ts` tries once a frame, a few frames at most, until the focus is in the View, and stops once the Panel is no longer active.
It leaves the focus in a dialog or a menu, and on a tab that keys made active, where dockview keeps it, as tabs of WAI-ARIA do.
The mouse's side buttons act on the Group our tab, View or watermark belongs to.
A lint rule (`gui/lint/dock-elements.grit`) rejects reading dockview's elements.

## Saving

The Layout is kept per browser, in localStorage, with a format number.
It is saved 300 ms after it last changed, so that a drag or resize saves once, and at once as the page goes or the Workbench closes.
A Panel whose kind no longer exists says so.
A View that fails, e.g. on parameters it no longer understands, shows its error in its Panel only.
A Layout that cannot be restored gives the default one.
There are no migrations.

## Later, Workspaces

One window switches between Workspaces, ordered by hand, e.g. one per Repository.
Lists of Repositories are ordered by name or activity instead.
Each Workspace has its own Panels in a named Layout that Workspaces share; at first, all share the same one.
Each Workspace keeps its own dockview, all of them mounted, the hidden ones not asking again until shown.
A shared Layout that changed is applied when its Workspace is shown.
