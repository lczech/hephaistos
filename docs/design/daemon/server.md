# Server

How the Server listens, checks its clients, answers and serves the GUI ([ADR 004](../../decisions/004-server.md)).

## Address

The Server is a part of the Daemon (`server.enabled`, on by default).
It listens on `127.0.0.1` at `server.port` (8264).
Other Machines and the phone reach it through the network, outside our code: `ssh -L 8264:127.0.0.1:8264 <machine>`, or `tailscale serve`.
A port already in use fails only the Server, which is retried like any crashed part ([Daemon](daemon.md#running)).
Setting `server.port` for that host fixes it.
A client learns another Machine's port by asking over SSH (`daemon status --json`).

## Someone else's port

Any user of a Machine can listen on a free port of 127.0.0.1, also on 8264 before our Daemon starts.
Clients connecting there would send that user the token.
So our clients send the token only to a port that Linux lists as the user's (`/proc/net/tcp` and `/proc/net/tcp6`, as a dual-stack IPv6 socket takes connections to 127.0.0.1 too).
`daemon token --url` refuses otherwise.
A Server that finds its port taken says by whom, and to renew the token.
Our links name `127.0.0.1`, as `localhost` may first try IPv6, where someone else could listen.
curl by hand, forwards set up by hand and the phone do not check.
`browse` checks, but hands the link to the browser on its command line, which other users can read.
On personal Machines only the user has an account.
On a shared one, `server.port = 0` takes a free port at each start, reported once listening, so nobody can take it first.

## Token

The token is 32 random bytes as URL-safe base64.
It is kept in `server.token` in the data directory, mode 0600, and created on first use.
It is written whole to a file of a unique name beside it, then linked as `server.token`, which fails if that exists: of two creating it at once, e.g. the Server and `daemon token`, the second removes its file and gives the token of the first.
A `server.token` that holds no token, as it is empty or not UTF-8, is replaced by a new one; one that is not UTF-8 with a warning in the log.
`daemon token --renew` replaces it, renaming a file written whole over it; the Server reads it again when the file changes.

## Sending the token

Requests send it as `Authorization: Bearer <token>`.
A browser gets it once from a link's fragment, `http://127.0.0.1:8264/#token=<token>` (`daemon token --url`), which it never sends.
The GUI keeps it in the browser's local storage for that origin, and takes it out of the address bar.
It does so also for a link opened in the page later, e.g. the Desktop's after a renewal.
It forgets the token on a 401, unless a newer one came meanwhile.
A live connection is a WebSocket, to which a browser cannot add headers, so it sends the token as its first message.
At most 16 WebSockets, live connections and streams together, wait for their token at once (`MAX_UNAUTHENTICATED` in `guard.py`), each for up to 5 s; the Server refuses any more at once, before accepting them, as it refuses a foreign one, until one of them gives its token or ends.
uvicorn limits no WebSockets (its `limit_concurrency` counts none), so this limit is ours; those with the token are not limited.
Tokens are compared in constant time.
Refusals are logged as warnings, never with the token.

## Host check

Requests must name `localhost` or `127.0.0.1` as their host, against DNS rebinding.
The check covers all requests, also those for the GUI's files.
The Host header is read as the authority of a URL, by `urllib.parse.urlsplit`: it must be that whole, a host and maybe a port in range, without user information; the host, in any case as host names are, must be one of the two exactly, so `localhost.` and `[::1]` are refused, as are a missing or malformed header, e.g. `localhost:bogus`.

## Answers

The API returns what the CLI's `--json` prints, built by the same Core functions (`core/serialize.py`, TypedDicts).
A test requires an endpoint for every command with `--json`.
Entities are addressed by full ID; other entities are referred to as `{id, name}`.
The settings are those the Daemon finds, each with the value it applies.
JSON with something unusual to say, e.g. an outdated schema, says it in `warnings` next to the data.
The OpenAPI schema at `/openapi.json` describes the endpoints; this document does not list them.
FastAPI's `/docs` page is off: it runs scripts from a CDN, which would see the token.

## Paging

Lists come whole, with three exceptions:
- Events page back with `before=<id>`;
- the log pages back with `before=<position>`;
- a table's rows page with `offset`.

Paging back, lists by time come newest first, as the CLI's do with `--reverse`.

## Observing

`POST /api/observe` has the Watcher pass ([Watcher](watcher.md)).
It answers 204 once the pass ended, and 503 if it failed.
The other endpoints show what changed.

## Git

Four endpoints have no command:
- `/api/changes`: a Checkout's changes;
- `/api/diff`: a file's change, with git's patch; `context=` sets the lines around each change, as `--unified` does;
- `/api/diff/files`: the file's two versions, to show where the file ends and more around the changes;
- `/api/history`: the file's commits.

They come from git each time they are asked, and are never stored, as `git status`, `git diff` and `git log` already show them on the command line.
`commit=` asks for what a commit changed against its first parent.
The answer says whether a branch, tag or HEAD still leads to the commit; if not, it says what amends of it led to, by the Events.
Untracked files count as added to the working tree, and as deleted from it.
Bare Clones answer only what compares commits.
Patches and versions come only up to `gui.diff.max_bytes`.
git runs read-only, with no external diff tools, but for the commit-graph file (below).
The Revisions compared are checked with `rev-parse --verify --end-of-options`.
Paths must lie within the Checkout, also with symlinks resolved: a version in the working tree is read only where its directories do, else there is none, as git shows the file deleted; a symlink reads as its target, as git shows it.

History pages on from where a page ended, and follows a file's renames.
It lists in the order of `git log`, or by date or topologically (`order`), each commit only after all its children, as a graph needs; with clocks apart, the order of `git log` may list a parent first.
In either order, git walks all commits before listing the first, unless the commit-graph file of git holds them (`core/utils/commit_graph.py`, [ADR 004](../../decisions/004-server.md)).
A walk in an order writes it in the background, where it is missing or a day old: `git commit-graph write --reachable --split`, which adds the commits new since as a layer.
Each Clone is tried at most once a day in a process, whether it worked or not, and a failure is logged; walks never wait for it, and go on without it, only slower.
That day is one of the monotonic clock, which stops while the Machine is suspended on Linux: there it counts awake hours only.
`git.write_commit_graph = false` turns it off.
A graph of a Clone walks its branches (`branches`): all local ones, or those of its Checkouts and the default branch, with the HEADs of all its Checkouts, detached ones too, which `--branches` misses; less those hidden (`hide`).
Its pages go on by skipping, from the same branches, as with `all`.
With branch tips only (`tips`), the walk comes in one page, of the commits where something happens, and `lines` between them (`core/utils/tips.py`).
Kept are the commits it starts from, those in `keep` where it has them (the HEAD of a Checkout on a hidden branch, with what is not committed above it), the first commits its lines end in, and those where lines part or join; lines go down first parents, and the side of a merge is drawn only between two of them, so that a branch merged and gone draws nothing.
A line between two commits kept counts the commits it leaves out: those the newer has and the older has not, as ahead and behind count them, the sides not drawn too, with the author dates of the newest and oldest.
The whole walk is read at once, hashes, parents and dates only, and worked out in memory: on the repository of git, 86,000 commits, about 1.3 s.
`/api/graph` gives what else the graph shows (`core/utils/graph.py`): the default branch, how far each local branch is ahead of it and behind it, and where the HEAD of each Checkout is, by the IDs of the Clones and Worktrees there.
`/api/graph/lines` gives the commits of the same walk as the graph lays them out, hashes, parents and refs only (`history.lines`): up to `limit`, and only until each commit of `until_commit`, repeated, has come, so that the GUI knows the lines of the HEADs of Checkouts before their pages are listed.
The default branch is the one `origin/HEAD` names, else the one `init.defaultBranch` names, else main, else master, among the local branches.
Branches are counted against it in one call where git can (`%(ahead-behind:…)`, git 2.41), else one by one; the default branch against its upstream.
Where a file's history ends, its oldest commit is checked for having renamed it.
`search=` keeps the commits whose message has all its words, as `git log --grep` with `--all-match` does.
It also names the commit of a hash searched for, with where it is.
`all=` walks all branches and tags, as `git log --all` does.
Refs come with their short and full names.
Refs whose names are not UTF-8 are left out, and counted by kind in `skipped` of `/api/history`; so are the HEADs of Checkouts in the graph whose paths or Branches are not, counted in `skipped` of `/api/graph` with its local Branches left out, each once: a GUI would name them again with their bytes replaced, which may be other refs.
The history of a Checkout on such a Branch is refused, as its changes are.

## Files

`/api/files?path=<absolute path>` is `files list --json`: what a Directory holds, one at a time, as the Explorer opens its directories.
It lists any Directory this user may, as the command line would; the token already allows as much, and more once Terminals come.
`fields=` asks for more than names and kinds, repeated: `size`, `modified`, `git`.
A relative path is refused with 400, a missing one with 404, one this user may not list with 403.
One that fails to read otherwise, as a network filesystem may, gives 500 with what the system said.
`/api/files/paths?path=<absolute path>` is `files paths --json`: every path below a Directory, for the Explorer to find by name itself, as typed, asking nothing more.
Hidden ones come unless `hidden=false`; what git ignores only with `ignored=true`.
`stopped` says whether it stopped at `files.max_paths` or after `files.search_seconds`, and `limit` at how many.
Both leave out entries whose names are not UTF-8, below a directory so named too, and count them in `skipped`, as `/api/changes` and `/api/diffs` do for files whose paths are not ([development](../../development.md#principles)): a client would ask for them again by a name with those bytes replaced, which may be another.
The target of a symlink, only shown, has `�` for them.
With `git`, `top` names the working tree that a Directory lies in, as git finds it, through symlinks; it is null where that path is not UTF-8, which no registered Checkout has, and the letters of git still come.

## Terminals

`POST /api/terminals` creates a Terminal, `PATCH /api/terminals/{id}` renames it, and `close`, `kill` and `restore` below it do as their commands do ([actions](../core/terminals.md#actions)), by the same Core functions, which find it by its ID once they observed, as a name may have changed by hand.
A new Terminal starts in an absolute `directory`, else the home directory, with the variables tmux takes from the Daemon, i.e. from the systemd user manager (no SSH agent, for one), and at the size of the View about to show it, if given, from 2 to 1000 columns and rows, as a stream takes.
`close` with `{"only_at_prompt": true}` closes an open Terminal only at its prompt, as the Core finds it right before closing it ([actions](../core/terminals.md#actions)); else it answers 409, its message naming the program, e.g. `'make' is running in build` for a command Terminal, and the GUI asks, then closes without it.
With `"only_detached": true`, it leaves a Terminal that a client shows as it is, from the same listing, before what runs counts, as the close over a stream does, for a Terminal View that is not connected.
It answers what became of the Terminal, as the stream says it: `{"became": "closed"}`, `"closing"` while processes of it are left, or `"attached"`, left to the client that shows it.
A close waits half a second for what runs in the Terminal to end on SIGHUP; what ignores it leaves the Terminal `closing`, with `closed_at`, and `still_running` once `terminals.kill_after_seconds` passed, and the Daemon looks at it each second until it is gone ([daemon](daemon.md#running)); `kill` on it sends SIGKILL to what is left; what it cannot kill is refused with 400 and the message of the CLI, once the Daemon was told to look at it.
A lost Terminal, or an ended one whose session went with its server, or by itself (`gone_because` `closed`, e.g. a shell that exited leaving a job), carries the programs left of it in `still_running` at once; `close` leaves it `closing` while any is, and `kill` kills them, then removes it, but a lost one stays lost, to be restored.
A stream of one that closed by itself with programs of it left says it `ended`, as the Terminals say what is left of it.
`restore` starts a lost Terminal again, as attaching from the CLI does; one open or ended stays as it is, and one closing is refused, as nothing of it is left to show; so is one lost while processes of it are left, with 400 and the message of the CLI ("'make' is still running in terminal api; kill it first, or open a new terminal").

`/api/terminals/{id}/stream` is a WebSocket per Terminal View, which shows the Terminal until either side closes ([streaming](../core/terminals.md#streaming)).
It streams only the Terminals of its own Machine, and never relays the stream of another: a Terminal of another Machine is to be shown through the Server of that Machine, as live actions on another Machine go to that Machine ([ADR 001](../../decisions/001-data-ownership.md)).
It is admitted as a live connection is, its first message giving the size of the View besides the token, else it closes with 1008; a renewed token closes it within a second, as it does live connections.
That holds from its admission on, also while the Server finds its Terminal, which may take a whole observation, and between streams; once the token was renewed, nothing more is sent, the Terminal found or not (`_unless_renewed` in `streams.py`).
It receives and checks the token from the start, also while the stream starts, so that a View that leaves, or a renewed token, ends the stream before its first Screen; what the View sends meanwhile, e.g. its colours, is held and passed to the stream once it started, in order; past 64 messages, the Server reads no more until then, so that nothing is dropped.
A first Screen that does not come within the time the stream gives it closes the connection with 1011 ([streaming](../core/terminals.md#streaming)).
The View sends keys as binary messages, and its size, its colours, acknowledgements and a close as JSON; the Server sends output as binary messages, a Screen as JSON with its size, the history limit of its pane (`history_limit`) and its `length`, followed by its bytes in binary messages of at most 64 KiB (`SCREEN_PART`), and new sizes, output discarded (`{"discarded": true}`), the end of the program and what became of a close as JSON.
The Server checks the JSON of the View strictly, by the schema of each message, which its first key names (`ack`, `resize`, `colours`, `close`, in that order; other keys beside mean nothing): a count of bytes is an integer from 0, a size from 2 to 1000 columns and rows, a colour `#rrggbb`, and `only_at_prompt` a boolean, so `true` is no count; it logs a message it cannot read, and passes it over.
A WebSocket delivers only whole messages, so a large Screen in one would bring nothing on a slow link for longer than the View waits for a message, which then connects again and again ([connection](../gui/data.md#connection)); the View gathers the parts, then shows the Screen.
The Server finds the session to show by one listing of tmux, of the panes of that Terminal alone (`list-panes -f`), each command of which has the deadline of tmux commands, where tmux lists one session alone holding the ID, and the row stored for the Terminal has a session too.
Otherwise, it observes the Terminals first, which takes as long as all of them do: to tell why the Terminal has none, which of several sessions holding its ID is its own, the others given IDs of their own.
It finds it so again once a stream ends.
A Terminal with nothing to show says why, as the Core knows it, then closes: `{"gone": …, "gone_because": …}`, `gone` being `closed`, by hephaistos or by itself, e.g. its shell exited or Ctrl+D closed it once ended, with nothing of it left, or never there; `closing`, closed by hephaistos while processes of it are left, until none is; `ended`, with its session gone; or `lost`, to restore first.
`gone_because` is that of the Terminal once its session is gone ([terminals](../core/terminals.md#observing)): for one ended, `closed` where its session closed by itself while processes of it are left, its row kept until none is, and `server` or `reboot` where its last screen went with its server.
The end of the program has the keys of the Terminal (`exit_status`, `exit_signal`, `exit_signal_name`, `ended_at`); the name of a signal is the one Python gives it on this Machine, as the numbers differ between Linux and macOS, so that a client needs no table of them.
A View closes its Terminal over its stream, as its Panel closes (`{"close": {"only_at_prompt": true}}`), so that the Server ends its own client first; the Core then closes it only where no other client shows it, and with `only_at_prompt` only at its prompt, from one listing right before ending its session ([actions](../core/terminals.md#actions)).
Closed, the stream says `closed`, or `closing` while processes of it are left, then closes; where another client shows it, e.g. another GUI or `terminal attach`, `{"detached": true}`, then closes, the Terminal staying for that client; refused, `{"refused": {"message": …, "running": …}}`, e.g. `'sleep' is running in api`, with `running` where a program runs, so that the View asks, and the Server shows the Terminal again on the same connection, in the size and colours the View gave last, from a new Screen.
A stream that ends while its Terminal is still there, e.g. as its pane was killed by hand beside another, closes with 4000, and the View connects again; one that tmux cannot show at all closes with 1011, its reason cut to the 123 bytes of UTF-8 a close frame holds.
Flow control follows the [guide of xterm.js](https://xtermjs.org/docs/guides/flowcontrol/): the View acknowledges the bytes of each binary message of output once it has shown them, and those of a Screen once it has shown all of it; past 512 KiB not acknowledged (the watermark of the guide), the Server takes no events from the stream until they fall to 128 KiB, so the stream queues what comes, then discards it; once they are down to 128 KiB after output was discarded, the Server asks the stream for a Screen.
The Server counts the bytes of a message as sent before sending it, so that those acknowledged while it still sends count.
Keys wait while tmux is behind, e.g. on a long paste, so the Server reads no more from the View meanwhile, and the View waits too.
From the token admitted on, while it sends nothing else, the Server sends a heartbeat every 10 s, as on live connections (`{"heartbeat": "<time>"}`): also while it finds the Terminal to show, while the stream starts, and while flow control holds the output; never between a Screen and its parts, also while a slow View takes them; so the View finds a connection that stalls without closing ([connection](../gui/data.md#connection)).
The Server finds a View that stalls so by the pings of WebSocket, which uvicorn sends every 20 s and browsers answer by themselves, closing a connection that does not answer one within 20 s (`PING_INTERVAL` and `PING_TIMEOUT` in `server.py`, as websockets has them); its stream ends then, so that its client detaches.
A pong comes only after what was sent before its ping, so the timeout leaves a slow link time to carry that.
A View that stalls while much is on its way to it, e.g. a large Screen, detaches only once the transport of asyncio has sent what it holds, or TCP gives up on the connection: uvicorn closes the transport, which sends what it holds first, and the stream learns of it only then.
The Server closes the streams still open as it stops, so that their clients detach.

## Errors

Errors are `{"error": "<the message of the CLI>", "checkout": …}` with 400, 401, 403, 404, 409, 410 or 503.
What the Core refuses is 400, a fault of the request.
A close only at its prompt of a Terminal running a program is 409, the status alone telling it apart.
Where the Keeper fails, e.g. tmux is missing or does not answer, or its server ends as a Terminal starts, it is 503, a fault of this Machine.
So is a close, kill or restore of a Terminal of this boot that ran in a systemd scope, where the systemd user manager does not answer the Daemon, as what is left of it could not be told: refused before anything is done, its message stating the fact, without where to do it instead, which only the CLI adds ([actions](../core/terminals.md#actions)).
That lasts where no user manager answers here, e.g. a Daemon run by hand in a shell without one (`terminal api runs in a systemd scope, and systemctl --user cannot connect to the user manager`); it may pass where the manager did not answer within 5 s, e.g. under heavy load, and the message says to try again.
So is a database another process keeps busy for longer than the Server waits: 503 says that it may pass (RFC 9110, 15.6.4), so the GUI says that it could not load, rather than that it cannot show it.
A name taken, a session missing, or arguments for tmux too long for the kernel (`E2BIG`), e.g. a long command, is 400.
So is a query that is not UTF-8, which Starlette would decode with `�` for such bytes, naming another file, and a body that is not JSON in UTF-8, or holds a lone surrogate escaped (`\udcff`), which `json`, as Starlette uses it, takes, and other encodings too.
The Guard refuses such a query for any path, with its bytes as sent too, which ASGI has percent-encoded and h11 refuses, before Starlette would decode it, raising; the routes read both through `_UTF8Request` (`api.py`), FastAPI's way for a request of its own, and the body is parsed once, by Pydantic (`TypeAdapter(JsonValue)`), its message saying why.
The message for a query names its first parameter that is not UTF-8, by name alone, escaped (`parameter b\xffd of the query is not UTF-8`), never its value, which may be a secret (`query_refusal` in `guard.py`, by `parse_qsl`).
Unexpected ones are 500, with their traceback only in the log.
An error about a Clone or Worktree names it in `checkout`, and its Clone too, with which of them is `gone`.
410 is for a Worktree git removed or a Clone unregistered, whose rows stay for their Events.
A Checkout that is only missing, its path empty, is 404, as is an ID never known.
The schema declares this shape as every endpoint's `default` answer.

## Live

`/api/live` is a WebSocket over which the Server invalidates what changed, e.g. `{"invalidate": ["data", "daemon", "log"]}`.
Invalidations never carry the data; GUIs ask the endpoints again.
While any connection is open, one loop looks every second, and at once after `POST /api/observe`.
It looks at the `data_version` of the database, at the status of the Daemon except its counts (which asking again changes), and at the size of the log.
It reads the database in a thread of its own, as SQLite requires, and closes it there once no connection is open, also when cancelled, e.g. as the Server stops; the event loop does not wait for that, as Python joins the thread as it exits.
A `data` invalidation also has the Daemon look at the Terminals that close ([daemon](daemon.md#running)), as another process, e.g. `terminal close`, may have left one closing; an invalidation does not say what changed, and a look that finds none closing only reads.
A heartbeat every 10 s lets GUIs notice a Server that hangs, or a connection that stalls without closing, e.g. half open after a suspend; streams send it too.
With each heartbeat, the loop checks that the clock did not move without a `data` invalidation; it logs a change it missed, and invalidates it.
A client that falls behind is closed, rather than sent fewer invalidations.
Renewing the token closes all connections.
Browsers let any page open WebSockets to localhost, so a connection with an `Origin` must come from the page of the Server.
Each endpoint names what keeps it current (`KEPT_CURRENT`): an invalidation, the GUI gaining focus, or reconnecting.
A test holds these names to the endpoints.
The messages are in the OpenAPI schema.

## Types

The TypedDicts become the API's OpenAPI schema, from which the GUI generates its TypeScript types.

## The GUI's files

The Server serves the GUI's build from `gui/web/dist/` in the checkout it runs from: `/` and `/assets/…`.
These need no token, as they hold no data, and a browser cannot send a header when opening a link.
Everything else needs the token, the API above all.
Every response sets a Content-Security-Policy, as the page keeps the token:
- only our own files and connections to this Server;
- no inline or foreign scripts, and no framing;
- workers only from this Server; they highlight diffs;
- inline styles, which the diff renderer sets; they can send nothing out, as nothing else may load or connect.

Responses also set `Referrer-Policy: no-referrer` and `nosniff`.
So the GUI uses no CDNs, web fonts or analytics.
`/assets/` is named by content and cached for good; the page is checked each time, so a rebuild needs no Daemon restart.
Without a build, `/` names the build command.

## Version

`GET /api/info` gives the running version, and `api: {major, minor}` (`API_VERSION` in `core/serialize.py`).
A test holds the schema to a recorded snapshot, and requires the right bump.
It refuses 1.x until it has rules that tell requests from answers, as a new required parameter breaks clients and a new value in an answer may.
The GUI knows the version it was built for.
It stops at another major.
For a Daemon with an older minor, or before 1.0 another version, it names `hephaistos daemon restart`.

## Running

The Server runs in the Daemon's process, as an asyncio task (uvicorn).
Its endpoints run in threads, with read sessions.
FastAPI and uvicorn are imported only when the Server starts; a test keeps them out of the CLI's start.
Each request is logged at DEBUG, with its path and query from the scope, the query decoded by `parse_qsl`, bytes that are not UTF-8 as `\xff`, and the value of any parameter `token`, however spelt, as `…` ([logs](../core/logs.md#secrets)).
