"""The streams of Terminals: a WebSocket per Terminal View (`/api/terminals/{id}/stream`).

Between its terminal emulator and the Keeper.
The client sends the token and its size first, as a live connection sends the token; then keys
as binary messages, and sizes, acknowledgements, colours and a close as JSON. The Server sends
output as binary messages; a Screen as JSON with its size, history limit and length, then its
bytes in binary messages of at most `SCREEN_PART`; and new sizes, output discarded, the end of the
program, why nothing shows, and what became of a close, as JSON; and, while it sends nothing
else, a heartbeat, as a live connection does, so that the client finds a connection that stalls.

A close goes over the stream, so that the Server detaches its own client first: the Core then
closes the Terminal only where no other client shows it, e.g. `terminal attach`, and with
`only_at_prompt` only at its prompt, as it finds it right before ending its session. Refused,
the Server shows the Terminal again on the same connection, with the size and colours the
client gave last.

Flow control, as the guide of xterm.js has it: the Server takes events from the stream only
while the client has acknowledged enough of the bytes sent. Meanwhile the stream holds what
comes, then discards it and says so; once the client has caught up, the Server asks for a Screen.
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from functools import partial
from typing import Annotated, Any, Literal, TypedDict

import anyio
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import Discriminator, Field, Tag, TypeAdapter, ValidationError

from hephaistos.core.db.sessions import read_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.state import terminals
from hephaistos.core.state.terminals import GoneBecause, NoSuchTerminalError, TerminalStatus
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import (
    AttachedElsewhereError,
    Discarded,
    Ended,
    Event,
    NoSuchSessionError,
    Output,
    ProgramRunningError,
    Resized,
    Screen,
    Session,
    Stream,
)
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.terminals.tmux_stream import COLOUR, TmuxStream
from hephaistos.core.utils import logs, processes
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.times import iso_text
from hephaistos.daemon.server.guard import Guard
from hephaistos.daemon.server.live import (
    FAILED,
    HEARTBEAT,
    INTERVAL,
    REFUSED,
    RENEWED,
    TOKEN,
    TOKEN_TIME,
    HeartbeatJson,
    LiveTokenJson,
    heartbeat,
)

#: Bytes sent and not acknowledged past which the Server takes no events, and to which they must
#: fall before it takes them again.
HIGH = 512 * 1024
LOW = 128 * 1024
#: The sizes of a terminal emulator the Server takes, in columns and rows, for a new Terminal
#: as for a stream.
MIN_CELLS = 2
MAX_CELLS = 1000
#: Bytes a WebSocket close reason may take: a control frame holds 125, 2 of them for the code.
REASON_BYTES = 123
#: Bytes of a Screen in one binary message at most: a WebSocket delivers only whole messages, so
#: a large Screen in one would show nothing on a slow link for longer than the GUI waits for a
#: message (`SILENCE` in gui/web/src/api/sockets.ts), and reconnect again and again; a part takes
#: about 16 s at 4 KiB/s.
SCREEN_PART = 64 * 1024
#: Messages of a client held while its stream starts, e.g. its colours, sent before the first
#: Screen; past them, the Server reads no more until the stream started, which takes at most
#: `tmux_stream.first_timeout` of the history limit of its pane.
EARLY = 64

#: Close codes, beside those of live connections: the Terminal is still there, so the client
#: connects again soon, e.g. once its pane was killed by hand beside another. As the Daemon stops,
#: uvicorn closes each WebSocket with 1012 ("service restart"), which the client takes alike.
AGAIN = 4000
POLICY = 1008  # "policy violation" of WebSocket: a first message without a size

log = logging.getLogger(__name__)

# What the client sends is checked strictly, e.g. `true` is no count, as JSON tells them apart.
Cells = Annotated[int, Field(strict=True, ge=MIN_CELLS, le=MAX_CELLS)]
Colour = Annotated[str, Field(pattern=f"^{COLOUR.pattern}$")]


class SizeJson(TypedDict):
    """The size of a terminal emulator, in columns and rows."""

    columns: int
    rows: int


class CellsJson(TypedDict):
    """A size of a terminal emulator that the Server takes, in columns and rows."""

    columns: Cells
    rows: Cells


class StreamOpenJson(LiveTokenJson):
    """The first message, from the client: this Machine's token, and its size."""

    columns: Cells
    rows: Cells


class StreamResizeJson(TypedDict):
    """From the client: its new size."""

    resize: CellsJson


class StreamAckJson(TypedDict):
    """From the client: so many more bytes of the binary messages are shown."""

    ack: Annotated[int, Field(strict=True, ge=0)]


class ColoursJson(TypedDict):
    """The colours of a terminal emulator, as `#rrggbb`, which programs may ask for."""

    foreground: Colour
    background: Colour


class StreamColoursJson(TypedDict):
    """From the client: its colours, at the start and once its theme changes."""

    colours: ColoursJson


class CloseJson(TypedDict):
    """How to close the Terminal: with `only_at_prompt`, only while its shell is at its prompt."""

    only_at_prompt: Annotated[bool, Field(strict=True)]


class StreamCloseJson(TypedDict):
    """From the client: close the Terminal, as its Panel closes; this client detaches first."""

    close: CloseJson


class ScreenJson(SizeJson):
    """The size of a Screen, and the lines its Terminal keeps above it at most, its own limit."""

    history_limit: int


class StreamScreenJson(TypedDict):
    """All the Terminal shows, for a fresh terminal emulator of this size.

    The next binary messages hold its `length` bytes, in parts of at most `SCREEN_PART`; the
    output after them follows.
    """

    screen: ScreenJson
    length: int


class StreamResizedJson(TypedDict):
    """The pane took this size, e.g. of a CLI attached beside: the output after it is for it."""

    resized: SizeJson


class StreamDiscardedJson(TypedDict):
    """Output was discarded while the client lagged; a Screen follows once it caught up."""

    discarded: Literal[True]


class EndingJson(TypedDict):
    """How the program of a Terminal ended, in the words of `TerminalJson`.

    Its exit status, or the signal, if tmux says, with its name on this Machine, if it has one;
    and when.
    """

    exit_status: int | None
    exit_signal: int | None
    exit_signal_name: str | None
    ended_at: str | None


class StreamEndedJson(TypedDict):
    """The program of the Terminal ended; it stays, showing its last screen, until closed."""

    ended: EndingJson


#: Why a Terminal shows nothing, as the Core knows it: closed, by hephaistos or by itself, with
#: nothing of it left, or never there; closing, closed by hephaistos while processes of it are
#: left, which the Terminals name, until none is; ended, with its session gone; lost, until
#: restored.
Gone = Literal["closed", "closing", "ended", "lost"]


class StreamGoneJson(TypedDict):
    """The Terminal shows nothing, and why; the connection closes.

    With `gone_because` of `TerminalJson` once its session is gone: an ended one whose session
    closed by itself while processes of it are left (`closed`), or whose last screen went with
    its server (`server`, `reboot`).
    """

    gone: Gone
    gone_because: str | None


class StreamDetachedJson(TypedDict):
    """A close asked only detached the client, as another shows the Terminal; the connection closes.

    The Terminal stays for that client, and closes as the last client goes.
    """

    detached: Literal[True]


class RefusalJson(TypedDict):
    """Why a close was refused, e.g. "'vim' is running in api", and whether as a program runs."""

    message: str
    running: bool


class StreamRefusedJson(TypedDict):
    """A close asked was refused, e.g. as a program runs; the Terminal shows again.

    A Screen follows, as for a new connection, unless the Terminal went meanwhile.
    """

    refused: RefusalJson


type Message = (
    StreamScreenJson
    | StreamResizedJson
    | StreamDiscardedJson
    | StreamEndedJson
    | StreamGoneJson
    | StreamDetachedJson
    | StreamRefusedJson
    | HeartbeatJson
)

#: The messages, for the API's schema, which describes only what HTTP endpoints use.
MESSAGES = (
    StreamOpenJson,
    StreamResizeJson,
    StreamAckJson,
    StreamColoursJson,
    StreamCloseJson,
    StreamScreenJson,
    StreamResizedJson,
    StreamDiscardedJson,
    StreamEndedJson,
    StreamGoneJson,
    StreamDetachedJson,
    StreamRefusedJson,
    HeartbeatJson,
)

#: The keys that tell the messages of the client after the first apart, the first found winning;
#: other keys beside mean nothing.
_KINDS = ("ack", "resize", "colours", "close")


def _kind(message: object) -> str | None:
    """Which message of the client this is, by its key; None for one that names none."""
    if not isinstance(message, dict):
        return None
    return next((kind for kind in _KINDS if kind in message), None)


type Taken = StreamAckJson | StreamResizeJson | StreamColoursJson  # what a stream takes
type Received = Taken | StreamCloseJson
_RECEIVED: TypeAdapter[Received] = TypeAdapter(
    Annotated[
        Annotated[StreamAckJson, Tag("ack")]
        | Annotated[StreamResizeJson, Tag("resize")]
        | Annotated[StreamColoursJson, Tag("colours")]
        | Annotated[StreamCloseJson, Tag("close")],
        Discriminator(_kind),
    ]
)
_OPEN = TypeAdapter(StreamOpenJson)


async def _send(websocket: WebSocket, message: Message) -> None:
    await websocket.send_text(json.dumps(message))


class Sender:
    """Sends to a client, and a heartbeat whenever it sent nothing else for `HEARTBEAT`.

    From the token admitted on: also while the Server finds the session to show, which observes
    the Terminals, while the stream starts, which may take long (`tmux_stream.first_timeout`),
    and while the client lags, as flow control holds the output. One message at a time, so that
    no heartbeat comes between a Screen and its bytes, also while sending the Screen waits for a
    slow client.
    """

    def __init__(self, websocket: WebSocket) -> None:
        """Sends to `websocket`, counting the time from now."""
        self._websocket = websocket
        self._lock = asyncio.Lock()
        self._sent = time.monotonic()  # when it last sent

    async def text(self, message: Message) -> None:
        """Sends a JSON message."""
        async with self._lock:
            await _send(self._websocket, message)
            self._sent = time.monotonic()

    async def binary(self, data: bytes) -> None:
        """Sends a binary message."""
        async with self._lock:
            await self._websocket.send_bytes(data)
            self._sent = time.monotonic()

    async def screen(self, screen: ScreenJson, data: bytes) -> None:
        """Sends a Screen: its JSON message, then its bytes in parts of at most SCREEN_PART."""
        async with self._lock:
            await _send(self._websocket, StreamScreenJson(screen=screen, length=len(data)))
            self._sent = time.monotonic()
            for start in range(0, len(data), SCREEN_PART):
                await self._websocket.send_bytes(data[start : start + SCREEN_PART])
                self._sent = time.monotonic()

    @contextlib.asynccontextmanager
    async def beating(self) -> AsyncGenerator[None]:
        """Beats while in the context."""
        beat = asyncio.create_task(self._beat())
        try:
            yield
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat

    async def _beat(self) -> None:
        """Sends a heartbeat whenever nothing else was sent for `HEARTBEAT`, until cancelled."""
        # Until the client is gone: WebSocketDisconnect, or RuntimeError while sending as it closes.
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            while True:
                await asyncio.sleep(self._sent + HEARTBEAT - time.monotonic())
                async with self._lock:
                    if time.monotonic() - self._sent >= HEARTBEAT:
                        await _send(self._websocket, heartbeat())
                        self._sent = time.monotonic()


class Given:
    """What a client gave last that a stream starts with: its size, and its colours, if any.

    So that a stream started again on the same connection, as a close was refused, has them.
    """

    def __init__(self, size: tuple[int, int]) -> None:
        """The size of its first message, and no colours yet."""
        self.size = size
        self.colours: StreamColoursJson | None = None


class Streams:
    """The streams of Terminals, each admitted as a live connection is."""

    def __init__(self, paths: Paths, guard: Guard) -> None:
        """Streams the Terminals in `paths`, admitted by `guard`."""
        self._paths = paths
        self._guard = guard
        self._open: set[Stream] = set()  # until closed, also once their connection was cancelled

    async def stop(self) -> None:
        """Closes the streams still open, as the Server stops: their clients detach."""
        await asyncio.gather(*(stream.close() for stream in self._open), return_exceptions=True)
        self._open.clear()

    async def serve(self, websocket: WebSocket, terminal_id: uuid.UUID) -> None:
        """A stream: refused, or a Terminal shown until either side closes."""
        where = websocket.client.host if websocket.client else "?"
        if (reason := self._guard.socket_refusal(websocket)) is not None:
            self._guard.refused("terminal stream", where, reason)
            await websocket.close(REFUSED, reason)  # before accepting: the handshake fails
            return
        with self._guard.waiting_for_token():
            await websocket.accept()
            opened = await _opening(websocket)
        if opened is None:
            return  # gone
        given, size = opened
        if (reason := self._guard.token_refusal(given)) is not None:
            self._guard.refused("terminal stream", where, reason)
            await websocket.close(REFUSED, reason)
            return
        if size is None:
            await websocket.close(POLICY, "the first message must give columns and rows")
            return
        self._guard.admitted()
        started = time.monotonic()
        log.debug("terminal stream of %s from %s", terminal_id, where)
        sender = Sender(websocket)
        try:
            async with sender.beating():  # from now: finding the session may take long too
                await self._show(websocket, sender, terminal_id, size, given)
        except HephaistosError as error:
            log.warning("terminal stream of %s failed: %s", terminal_id, error)
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                await websocket.close(FAILED, close_reason(str(error)))
        finally:
            duration = round(time.monotonic() - started, 3)
            log.debug("terminal stream of %s closed", terminal_id, extra={"duration": duration})

    async def _show(
        self,
        websocket: WebSocket,
        sender: Sender,
        terminal_id: uuid.UUID,
        size: tuple[int, int],
        token: str,
    ) -> None:
        """Shows the Terminal until either side closes, as long as the token is not renewed.

        Each lookup (`_find`) and close watches the token too, as a stream does, and nothing is
        sent after one once the token was renewed meanwhile: the connection is closed then.
        """
        keeper = TmuxKeeper.from_settings(self._paths)
        given = Given(size)

        async def lookup() -> Session | StreamGoneJson:
            return await asyncio.to_thread(_find, self._paths, keeper, terminal_id)

        async def find() -> Session | StreamGoneJson | None:
            return await self._unless_renewed(websocket, token, lookup)

        found = await find()
        while isinstance(found, Session):
            if await self._closed_if_renewed(websocket, token):
                return
            stream = keeper.stream(found, given.size)
            shown, left, asked = await self._pump(websocket, sender, stream, token, given)
            if asked is not None:
                close = partial(self._close, keeper, terminal_id, asked)
                found = await self._closed(websocket, sender, token, close, find)
                continue
            if left:
                return
            found = await find()
            if isinstance(found, Session) and not shown:  # there, but it cannot be shown
                raise HephaistosError("tmux could not show the terminal; see the log")
            if isinstance(found, Session):
                with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                    await websocket.close(AGAIN, "the stream ended; connect again")
                return
        if found is None or await self._closed_if_renewed(websocket, token):
            return
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):  # the client left first
            await sender.text(found)
            await websocket.close()

    async def _closed(
        self,
        websocket: WebSocket,
        sender: Sender,
        token: str,
        close: Callable[[], StreamDetachedJson | StreamRefusedJson | StreamGoneJson],
        find: Callable[[], Awaitable[Session | StreamGoneJson | None]],
    ) -> Session | StreamGoneJson | None:
        """What comes after the client asked to close the Terminal (`close`, run in a thread).

        Why it shows nothing, if gone; its session again, if refused, to show it again; None once
        the connection is done.
        """

        async def closing() -> StreamDetachedJson | StreamRefusedJson | StreamGoneJson:
            return await asyncio.to_thread(close)

        answer = await self._unless_renewed(websocket, token, closing)
        if answer is None or await self._closed_if_renewed(websocket, token):
            return None
        if "gone" in answer:
            return answer
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await sender.text(answer)
        if "detached" in answer:
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                await websocket.close()
            return None
        return await find()

    async def _unless_renewed[T](
        self, websocket: WebSocket, token: str, work: Callable[[], Awaitable[T]]
    ) -> T | None:
        """What `work` gives; None once the token was renewed first, after closing the connection.

        `work` is then cancelled: a thread it waits for runs on to its end, unwaited. What `work`
        raises is raised as it is, not in the group of the tasks.
        """
        done: list[T] = []
        failed: list[Exception] = []
        async with anyio.create_task_group() as group:

            async def run() -> None:
                try:
                    done.append(await work())
                except Exception as error:  # noqa: BLE001 - raised again below
                    failed.append(error)
                group.cancel_scope.cancel()

            async def watch() -> None:
                await self._while_token(websocket, token)
                group.cancel_scope.cancel()

            group.start_soon(run)
            group.start_soon(watch)
        if failed:
            raise failed[0]
        return done[0] if done else None

    def _close(
        self, keeper: TmuxKeeper, terminal_id: uuid.UUID, asked: CloseJson
    ) -> StreamDetachedJson | StreamRefusedJson | StreamGoneJson:
        """Closes a Terminal as its client asked, once that detached: what became of it.

        Why it shows nothing now, as for a stream of it (`closed`, or `closing` while processes
        of it are left); else detached, as another client shows it, or refused, saying why.
        """
        try:
            closed = actions.close(
                self._paths,
                terminal_id,
                only_at_prompt=asked["only_at_prompt"],
                only_detached=True,
                keeper=keeper,
            )
        except AttachedElsewhereError:
            return StreamDetachedJson(detached=True)
        except NoSuchTerminalError:
            return _gone("closed")  # closed meanwhile: as asked
        except ProgramRunningError as error:
            return StreamRefusedJson(refused=RefusalJson(message=str(error), running=True))
        except HephaistosError as error:  # e.g. the systemd user manager not answering
            log.info("terminal stream of %s: close refused: %s", terminal_id, error)
            return StreamRefusedJson(refused=RefusalJson(message=str(error), running=False))
        return _gone("closed" if closed.closing is None else "closing")

    async def _pump(
        self, websocket: WebSocket, sender: Sender, stream: TmuxStream, token: str, given: Given
    ) -> tuple[bool, bool, CloseJson | None]:
        """Starts a stream, then passes on events and what the client sends, until either ends.

        Whether it started; whether the client left, or was closed, or asked to close the
        Terminal, rather than the events ended, or the session was gone as it started; and the
        close it asked for, once the stream is closed. It receives and checks the token from the
        start, so that a client that leaves while the stream starts, or a renewed token, ends
        that too; what the client sends meanwhile waits for it (`Inbox`), after the colours it
        gave before, to a stream before. A failure to start other than the session gone, e.g.
        tmux not answering, raises KeeperError.
        """
        inbox = Inbox()
        if given.colours is not None:
            await inbox.put(given.colours)
        shown = False
        left = True
        asked: CloseJson | None = None
        failure: HephaistosError | None = None
        # From before it starts, so that `stop` waits for its client, also once cancelled.
        self._open = {each for each in self._open if not each.detached}
        self._open.add(stream)

        async def show() -> None:
            nonlocal shown, failure
            try:
                async with stream:
                    shown = True
                    flow = FlowControl(stream)
                    await inbox.start(stream, flow)
                    await _send_events(sender, stream, flow)
            except NoSuchSessionError:
                pass  # gone meanwhile: found so after
            except HephaistosError as error:
                failure = error

        async with anyio.create_task_group() as group:

            async def until_done(work: Coroutine[Any, Any, None], *, events: bool) -> None:
                nonlocal left
                # A client gone: WebSocketDisconnect, or RuntimeError while sending as it closes.
                with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                    await work
                    left = left and not events
                group.cancel_scope.cancel()

            async def receive() -> None:
                nonlocal asked
                asked = await _receive(websocket, inbox, given)

            group.start_soon(partial(until_done, events=True), show())
            group.start_soon(partial(until_done, events=False), receive())
            group.start_soon(partial(until_done, events=False), self._while_token(websocket, token))
        await stream.close()  # what its context began, cancelled with the others
        self._open.discard(stream)  # closed: not when cancelled, so `stop` waits for it
        if failure is not None and asked is None:
            raise failure
        return shown, left, asked

    async def _while_token(self, websocket: WebSocket, token: str) -> None:
        """Returns once the token was renewed, after closing the connection, as live ones are.

        It checks as often as live connections do, so that all close at about the same time.
        """
        while True:
            await asyncio.sleep(INTERVAL)
            if await self._closed_if_renewed(websocket, token):
                return

    async def _closed_if_renewed(self, websocket: WebSocket, token: str) -> bool:
        """Whether the token was renewed since the connection was admitted; it is closed then."""
        if self._guard.token() == token:
            return False
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            await websocket.close(REFUSED, RENEWED)
        return True


def close_reason(text: str) -> str:
    """`text` cut to what a close reason may take, in UTF-8, without splitting a character."""
    cut = text.encode(errors="replace")[:REASON_BYTES]
    return cut.decode(errors="ignore")  # only the end may be a part of one


def _find(paths: Paths, keeper: TmuxKeeper, terminal_id: uuid.UUID) -> Session | StreamGoneJson:
    """The session of a Terminal, or why it has none to show.

    Usually one listing of tmux, of this Terminal alone, each command within the tmux deadline:
    its session, if listed alone by its ID and its row stored has one, as an observation would
    find it then. Otherwise, as observed now: an observation takes as long as all Terminals do,
    unbounded; it gives a session that copied the ID one of its own, so that one is left.
    """
    if (listed := keeper.session_of(terminal_id)) is not None and _why(paths, terminal_id) is None:
        return listed
    observer.observe(paths, keeper)
    if (why := _why(paths, terminal_id)) is not None:
        return why
    listed = [item for item in keeper.sessions() if item.terminal_id == terminal_id]
    return listed[0] if listed else _gone("closed")  # closed since it was observed


def _gone(gone: Gone, because: GoneBecause | None = None) -> StreamGoneJson:
    """The message that a Terminal shows nothing, and why."""
    return StreamGoneJson(gone=gone, gone_because=None if because is None else because.value)


def _why(paths: Paths, terminal_id: uuid.UUID) -> StreamGoneJson | None:
    """Why a Terminal has no session to show, as its row stored says; None if it has one."""
    with read_session(paths) as session:
        found = terminals.by_id(session, terminal_id)
    if found is None:
        return _gone("closed")
    if found.status is TerminalStatus.CLOSING:
        return _gone("closing", found.gone_because)
    if found.status is TerminalStatus.LOST:
        return _gone("lost", found.gone_because)
    if found.session_gone:
        return _gone("ended", found.gone_because)
    return None


class FlowControl:
    """The bytes sent to a client and not acknowledged yet, and a Screen due once it caught up.

    The bytes are the `watermark` of the guide of xterm.js, between `HIGH` and `LOW`.
    """

    def __init__(self, stream: Stream) -> None:
        """Nothing sent yet to the client of `stream`."""
        self._stream = stream
        self.watermark = 0
        self._repaint = False
        self._drained = asyncio.Event()
        self._drained.set()

    def sent(self, count: int) -> None:
        """So many more bytes were sent."""
        self.watermark += count
        if self.watermark > HIGH:
            self._drained.clear()

    def acknowledged(self, count: int) -> None:
        """The client showed so many more bytes; more than sent count as all."""
        self.watermark = max(0, self.watermark - count)
        if self.watermark <= LOW:
            self._drained.set()
        self._caught_up()

    def discarded(self) -> None:
        """The stream discarded output: a Screen is due once the client caught up."""
        self._repaint = True
        self._caught_up()

    def _caught_up(self) -> None:
        if self._repaint and self.watermark <= LOW:
            self._repaint = False
            self._stream.repaint()

    async def drain(self) -> None:
        """Returns once the client has acknowledged enough.

        That is, while the watermark is not past `HIGH`, or once it has fallen to `LOW` since.
        """
        await self._drained.wait()


async def _send_events(sender: Sender, stream: Stream, flow: FlowControl) -> None:
    """Sends the events of the stream, while the client acknowledges them, until they end."""
    events = stream.events()
    while True:
        await flow.drain()
        event: Event | None = await anext(events, None)
        if event is None:
            return
        match event:
            # Counted before sending: the client may acknowledge the parts while they go.
            case Screen(data=data, columns=columns, rows=rows, history_limit=limit):
                flow.sent(len(data))
                await sender.screen(
                    ScreenJson(columns=columns, rows=rows, history_limit=limit), data
                )
            case Output(data=data):
                flow.sent(len(data))
                await sender.binary(data)
            case Resized(columns=columns, rows=rows):
                await sender.text(StreamResizedJson(resized=SizeJson(columns=columns, rows=rows)))
            case Discarded():
                await sender.text(StreamDiscardedJson(discarded=True))
                flow.discarded()
            case Ended(ending=ending):
                ended = EndingJson(
                    exit_status=ending.exit_status,
                    exit_signal=ending.exit_signal,
                    exit_signal_name=processes.signal_name(ending.exit_signal),
                    ended_at=iso_text(ending.ended_at),
                )
                await sender.text(StreamEndedJson(ended=ended))


type Item = bytes | Taken  # keys, or a message read


class Inbox:
    """What a client sends, held while its stream starts, then passed to it in order."""

    def __init__(self) -> None:
        """Nothing held, and no stream yet."""
        self._held: list[Item] = []
        self._to: tuple[Stream, FlowControl] | None = None
        self._started = asyncio.Event()

    async def put(self, message: Item) -> None:
        """Passes a message to the stream once started; till then, holds up to `EARLY`.

        Past them, it waits for the stream: so does what receives them.
        """
        if self._to is not None and not self._held:
            await _pass(message, *self._to)
            return
        self._held.append(message)  # passed by `start`, which is passing those before
        if len(self._held) >= EARLY:
            await self._started.wait()

    async def start(self, stream: Stream, flow: FlowControl) -> None:
        """The stream started: passes it what was held, in order; then `put` passes each."""
        self._to = (stream, flow)
        while self._held:
            await _pass(self._held[0], stream, flow)
            self._held.pop(0)
        self._started.set()


async def _receive(websocket: WebSocket, inbox: Inbox, given: Given) -> CloseJson | None:
    """Passes what the client sends to the stream, through `inbox`, until it leaves.

    Or until it asks to close the Terminal: returns that close. It notes in `given` what a stream
    starts with.
    """
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return None
        if (data := message.get("bytes")) is not None:
            await inbox.put(data)
        elif (text := message.get("text")) is not None and (read := _read(text)) is not None:
            if "close" in read:
                return read["close"]
            if "resize" in read:
                given.size = (read["resize"]["columns"], read["resize"]["rows"])
            elif "colours" in read:
                given.colours = read
            await inbox.put(read)


async def _pass(message: Item, stream: Stream, flow: FlowControl) -> None:
    """Acts on a message of the client: keys, or JSON."""
    if isinstance(message, bytes):
        await stream.keys(message)  # waits while tmux is behind, so the client does too
    else:
        _take(message, stream, flow)


def _read(text: str) -> Received | None:
    """A JSON message of the client; one it cannot read is logged, and None."""
    try:
        return _RECEIVED.validate_json(text)
    except ValidationError as error:
        log.info(
            "passed over a message of a terminal stream: %s: %r",
            _problems(error),
            text[: logs.QUOTED],
        )
        return None


def _take(message: Taken, stream: Stream, flow: FlowControl) -> None:
    """Acts on a JSON message of the client."""
    if "ack" in message:
        flow.acknowledged(message["ack"])
    elif "resize" in message:
        stream.resize(message["resize"]["columns"], message["resize"]["rows"])
    else:
        stream.colours(message["colours"]["foreground"], message["colours"]["background"])


def _problems(error: ValidationError) -> str:
    """What is wrong with a message, briefly, for the log."""
    found = error.errors(include_url=False, include_input=False)
    return "; ".join(
        f"{'.'.join(map(str, each['loc'])) or 'message'}: {each['msg']}" for each in found
    )


async def _opening(websocket: WebSocket) -> tuple[str, tuple[int, int] | None] | None:
    """The token and size the first message gives; None if the client left.

    "" and None for what it does not give in time.
    """
    try:
        async with asyncio.timeout(TOKEN_TIME):
            text = await websocket.receive_text()
    except TimeoutError:
        return "", None
    except WebSocketDisconnect:
        return None
    except (KeyError, RuntimeError):  # binary, not text
        return "", None
    try:
        given = TOKEN.validate_json(text)["token"]  # the token alone, refused before a size
    except ValidationError:
        return "", None
    try:
        opening = _OPEN.validate_json(text)
    except ValidationError:
        return given, None
    return given, (opening["columns"], opening["rows"])
