# Data

How the GUI gets the Server's answers, keeps them current, and what it keeps in the browser.

## Live updates

The GUI asks the Server again only when its live connection invalidates what it shows, never on a timer (`api/live.ts`).
`api/live.ts` maps each invalidation to the queries it covers, by the names in `KEYS`.
The versions of a file are asked again only after its patch, which they follow, so an invalidation asks for them once: their key (`VERSIONS_KEY`) is not among `KEYS`, so that no invalidation, focus nor connecting names them.
A query still loading anew when an invalidation, focus or connecting asks again is not cut short, but asked again once it ends, once for all that came meanwhile: invalidations come up to once a second, and a list of many pages may take longer, which would then never end, nor load its next page.
Connecting asks again for everything shown, as invalidations may have been missed meanwhile; the rest is asked again once shown.
Each time the page gains focus, it asks again for what changes by hand: the settings, and the working trees of Checkouts (their changes, Diffs and files), as editing a file changes no State.
At most every 10 s, it also asks for a pass, and again for commits, as the History and Graph Views show them: they change only with git activity, which the pass finds and invalidates too.
Focus is TanStack's `focusManager`, for which the page's window gaining it counts too, e.g. back from the editor.
Answers stay current while a View shows them, until an invalidation, focus or connecting asks again (`staleTime: Infinity`).
One that no View has used for 5 minutes is dropped (the default `gcTime` of TanStack), and asked again once shown.

## While the next answer loads

A View whose parameters change, e.g. another branch, filter or file, keeps showing the answer before, greyed out, until the new one arrives: History, Changes, Diff, Events and the Log.
Its bar and title show what was asked at once; what the answer shows is all of that answer, never mixed with what was asked next:
- its rows, and what their texts and links say, e.g. on which branch a commit was found, or which commit a file's diff opens in, follow the query it answers, which History and Changes keep with their answers;
- a message about an empty list says that it is loading, or names what was answered, never the filters asked for next;
- finding in a diff waits for the diff of the file asked for.

A refetch with the same parameters, e.g. on a live invalidation, keeps what shows, the current match of Find included ([interaction](interaction.md#find)).

## Connection

The live connection reconnects after 1, 2, 4 … 30 s, as the streams of Terminals do (`Retry` in `api/sockets.ts`), and at once on focus or as the network comes back (`focusManager` and `onlineManager` of TanStack Query), if it waits to: one connecting is left to its deadline, so that a slow connection is not cut and made again on each focus.
A WebSocket closed with 1012 ("service restart"), as uvicorn closes each one when the Daemon stops or restarts, or a stream closed with 4000 ([Terminals](../daemon/server.md#terminals)), connects again after 1 s, the first wait, without making the next wait longer (`soon` in `api/sockets.ts`).
A WebSocket that does not open within 10 s, or once open brings no message for 25 s, counts as lost, for the live connection and the streams alike (`CONNECT`, `SILENCE` and `Silence` in `api/sockets.ts`): the Server accepts a WebSocket before it waits for the token, and once it admitted the token sends a message at least every 10 s, a heartbeat where it has nothing else to send ([live](../daemon/server.md#live)).
So a connection stuck before it opens, or half open after a suspend, is dropped and made again, which focus, the network coming back and typing cannot do, as they cannot tell it from one that is fine.
The Server sends a large Screen in parts, so that each comes within the silence on a slow link too ([terminals](../daemon/server.md#terminals)).
Both count by the monotonic clock of the page (`performance.now`), which a step of the wall clock, e.g. by NTP, does not move.
Whether that clock runs on over a suspend differs between browsers and systems: where it stops, a connection stays live on waking until a silence after it; where it runs on, the connection counts as lost at the first look after waking, and is made again.
The status bar says live, or since when disconnected; the health icon turns lost, and the Status View says what to check.
Since when is a time of the wall clock; the time left until the next try ("trying again in 8 s") counts by the clock of the page, as the wait itself does.

## Failed requests

A View of a Checkout notes a failed request above what it showed before, which stays, greyed out (`views/CheckoutError.tsx`).
Once the Checkout is gone, removed or its Clone unregistered, the Server answers 410, and the View says so in place of all it showed.
Either way, it links to the Events that tell what happened.

## Kept in the browser

Per browser, in localStorage, and not part of addresses:
- the token (`hephaistos.token`), taken from a link's `#token=` and forgotten once the Server refuses it ([Server](../daemon/server.md#sending-the-token));
- the Layout (`hephaistos.layout`; [layout](layout.md#saving));
- lists' widths, hidden columns, order and layout (`hephaistos.lists.<kind>.<part>`; [lists](lists.md#kept));
- the Diffs' look (`hephaistos.diff`) and the Changes View's (`hephaistos.changes`);
- what is folded or opened (`hephaistos.folds.diff`, `hephaistos.folds.changes`, `hephaistos.folds.explorer`), and the Explorer's look (`hephaistos.explorer`).
