"""The stream of a session from tmux: a client in control mode (`tmux -C attach`) for each.

Control mode passes the bytes a program writes as they are, before tmux parses them, so the
terminal emulator showing them keeps its own scrollback; tmux answers the queries of programs
itself. The first Screen comes from `capture-pane`, as tmux renders the session.

What the client reads is split by `Parser`; `TmuxStream` keeps the order of the stream: a
command list that captures the screen answers in a block per command, and the output before the
last of those blocks is in the capture, that after it is not.
"""

import asyncio
import collections
import dataclasses
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from typing import Self

from hephaistos.core.terminals.keeper import (
    Dropped,
    Ended,
    Ending,
    Event,
    NoSuchSessionError,
    Output,
    Resized,
    Screen,
    Session,
)

log = logging.getLogger(__name__)

#: Bytes of output held for a reader that lags; past them, the stream drops them (`Dropped`).
#: It reads tmux at once whatever the reader does, so tmux never holds output for it: tmux would
#: hold it without bound beside another client, and its `pause-after` drops output, depending on
#: timing, also for a client alone, and with tmux 3.8 at times without saying so (`%pause`).
HELD = 1 << 20
#: Bytes in one `send-keys -H`: a command takes about 8000 at most, and sends nothing past that
#: while saying it did; its time grows faster than its length.
KEYS_PER_COMMAND = 256
#: The first that takes the colours of a control client (`refresh-client -r`); before, the
#: style of the pane gives them, which a terminal attached beside shows too.
REPORTS = (3, 5)
SUBSCRIPTION = "hephaistos-ended"
CLOSE_TIMEOUT = 5.0

#: Modes a program may have set earlier, which a fresh terminal does not know: the format of
#: tmux, and the sequence that sets them.
_MODES = {
    "keypad_cursor_flag": b"\x1b[?1h",
    "keypad_flag": b"\x1b=",
    "mouse_standard_flag": b"\x1b[?1000h",
    "mouse_button_flag": b"\x1b[?1002h",
    "mouse_any_flag": b"\x1b[?1003h",
    "mouse_sgr_flag": b"\x1b[?1006h",
    "mouse_utf8_flag": b"\x1b[?1005h",
    "origin_flag": b"\x1b[?6h",
    "insert_flag": b"\x1b[4h",
    "bracket_paste_flag": b"\x1b[?2004h",  # since tmux 3.8; empty before
}
#: How the program of a pane ended, as `ending` reads it.
_ENDING = (
    "#{pane_dead}",
    "#{@hephaistos_ended}",
    "#{pane_dead_status}",
    "#{pane_dead_signal}",
    "#{pane_dead_time}",
)
#: The state of the pane, numbers and IDs only, so spaces separate them, empty ones too.
_STATE = (
    "pane_id",
    "window_id",
    "client_name",
    "pane_width",
    "pane_height",
    "history_size",
    "alternate_on",
    "cursor_x",
    "cursor_y",
    "cursor_flag",
    "scroll_region_upper",
    "scroll_region_lower",
    "wrap_flag",
    *_MODES,
)
#: Notifications the stream needs nothing from; any other is logged once.
_IGNORED = frozenset(
    b"%" + name
    for name in (
        b"session-changed",
        b"sessions-changed",
        b"session-renamed",
        b"session-window-changed",
        b"window-add",
        b"window-close",
        b"window-renamed",
        b"window-pane-changed",
        b"unlinked-window-add",
        b"unlinked-window-close",
        b"unlinked-window-renamed",
        b"client-session-changed",
        b"client-detached",
        b"pane-mode-changed",
        b"paste-buffer-changed",
        b"paste-buffer-deleted",
        b"continue",
        b"message",
        b"config-error",
    )
)
_UNKNOWN: set[bytes] = set()  # notifications logged already
_COLOUR = re.compile(r"#[0-9a-fA-F]{6}")
_LEAF = re.compile(rb"(\d+)x(\d+),\d+,\d+,(\d+)")  # a pane in a layout: size, offsets, number


def tmux_time(text: str) -> datetime:
    """A time as tmux gives it, in seconds since the epoch."""
    return datetime.fromtimestamp(int(text), UTC)


def ending(dead: str, kept: str, status: str, signal: str, at: str) -> Ending | None:
    """How the program of a pane ended, from the fields of `_ENDING`; None while it runs.

    Only once our hook `kept` it, as tmux then knows how; not if it runs again, respawned by hand.
    """
    if dead != "1" or kept != "1":
        return None
    return Ending(
        status=int(status) if status else None,
        signal=int(signal) if signal and not status else None,
        at=tmux_time(at) if at else None,
    )


def unescape(data: bytes) -> bytes:
    r"""Output as control mode writes it: each byte below 0x20 and `\` as `\ooo`.

    So every backslash starts an escape, which the codec of Python string escapes reads; the
    other bytes come back as they are through Latin-1.
    """
    return data.decode("unicode_escape").encode("latin-1")


@dataclasses.dataclass(frozen=True)
class Reply:
    """The answer of tmux to one of our commands, in order."""

    ok: bool
    lines: list[bytes]


@dataclasses.dataclass(frozen=True)
class PaneOutput:
    """What the program of a pane wrote, unescaped."""

    pane: bytes  # e.g. b"%3"
    data: bytes


@dataclasses.dataclass(frozen=True)
class Notice:
    """Any other line, e.g. `%layout-change …` or `%exit`."""

    line: bytes


class Parser:
    """Splits what a control client reads into replies, output of panes and notifications.

    A block of reply ends only with the `%end` or `%error` of the time and number of its
    `%begin`: a program can print a line like those, which a capture of its screen then holds.
    Within a block every line is reply, as tmux runs our commands without reading panes between.
    The replies tmux gives itself, e.g. to the attach, are dropped.
    """

    def __init__(self) -> None:
        """A parser at the start of a stream."""
        self._rest = b""
        self._block: list[bytes] | None = None
        self._stamp = b""  # the time and number of the block
        self._ours = False

    def feed(self, data: bytes) -> list[Reply | PaneOutput | Notice]:
        """What `data` completes, in order."""
        lines = (self._rest + data).split(b"\n")
        self._rest = lines.pop()
        found: list[Reply | PaneOutput | Notice] = []
        for line in lines:
            if self._block is not None:
                ending = line.startswith((b"%end ", b"%error "))
                if ending and b" ".join(line.split(b" ")[1:3]) == self._stamp:
                    if self._ours:
                        found.append(Reply(line.startswith(b"%end "), self._block))
                    self._block = None
                else:
                    self._block.append(line)
            elif line.startswith(b"%output "):
                _, pane, text = line.split(b" ", 2)
                found.append(PaneOutput(pane, unescape(text)))
            elif line.startswith(b"%extended-output "):
                head, _, text = line.partition(b" : ")
                found.append(PaneOutput(head.split(b" ")[1], unescape(text)))
            elif line.startswith(b"%begin "):
                fields = line.split(b" ")
                self._block, self._stamp = [], b" ".join(fields[1:3])
                self._ours = fields[3:4] == [b"1"]  # 0 for those of tmux itself
            else:
                found.append(Notice(line))
        return found


def layout_size(layout: bytes, pane: bytes) -> tuple[int, int] | None:
    """The size of `pane`, e.g. b"%3", in a window layout as `%layout-change` gives it."""
    number = pane.removeprefix(b"%")
    for match in _LEAF.finditer(layout):
        if match[3] == number:
            return int(match[1]), int(match[2])
    return None


def screen_of(state: dict[str, str], history: list[bytes], screen: list[bytes],
              saved: list[bytes], pending: bytes) -> Screen:  # fmt: skip
    """The Screen from the replies of a capture, for a fresh terminal of the size of the pane.

    The history joined where it wrapped, so the terminal wraps it again at its width; the screen
    row by row, so the cursor finds its place, with the spaces at the ends of rows, which carry
    their background; under the alternate screen, the main one tmux saved; then the scroll
    region, the modes, the cursor, and the start of a sequence the program has not finished.
    """
    columns, rows = int(state["pane_width"]), int(state["pane_height"])
    data = bytearray()
    # Without history, tmux gives the first row of the screen for it.
    for line in history if state["history_size"] != "0" else []:
        data += line + b"\x1b[0m\r\n"
    if state["alternate_on"] == "1":
        data += b"\x1b[0m\r\n".join(saved) + b"\x1b[0m\x1b[?1049h\x1b[H"
    data += b"\x1b[0m\r\n".join(screen[:rows]) + b"\x1b[0m"
    upper, lower = int(state["scroll_region_upper"]), int(state["scroll_region_lower"])
    if (upper, lower) != (0, rows - 1):
        data += f"\x1b[{upper + 1};{lower + 1}r".encode()
    for mode, sequence in _MODES.items():
        if state[mode] == "1":
            data += sequence
    if state["wrap_flag"] == "0":
        data += b"\x1b[?7l"
    data += f"\x1b[{int(state['cursor_y']) + 1};{int(state['cursor_x']) + 1}H".encode()
    if state["cursor_flag"] == "0":
        data += b"\x1b[?25l"
    return Screen(bytes(data + pending), columns, rows)


class PaneState:
    """What the events of one pane are told from, as the stream gets to know it."""

    def __init__(self) -> None:
        """The state before the first Screen: no pane known, so all its output is dropped."""
        self.pane = b""  # e.g. b"%3"
        self.size: tuple[int, int] | None = None  # columns and rows
        self.capturing = 0  # captures sent, not yet answered: output meanwhile is in them
        self.ended = False

    def output(self, item: PaneOutput) -> list[Event]:
        """Output, unless it is in a capture coming, or of another pane, e.g. split by hand."""
        if self.capturing or item.pane != self.pane or not item.data:
            return []
        return [Output(item.data)]

    def notice(self, line: bytes) -> list[Event]:
        """The events a notification gives; any unknown is logged, once."""
        kind = line.split(b" ", 1)[0]
        if kind == b"%layout-change":
            return self._resized(line)
        if kind == b"%subscription-changed":
            name, _, value = line.removeprefix(b"%subscription-changed ").partition(b" : ")
            if name.split(b" ", 1)[0] == SUBSCRIPTION.encode():
                return self.ending(value.decode(errors="replace").split(":"))
            return []
        if kind not in _IGNORED and kind != b"%exit" and kind not in _UNKNOWN:
            _UNKNOWN.add(kind)
            log.info("tmux sent a notification we pass over: %r", line[:200])
        return []

    def _resized(self, line: bytes) -> list[Event]:
        # `%layout-change @1 <layout> <visible layout> <flags>`
        layout = (line.split(b" ", 3)[2:3] or [b""])[0]
        size = layout_size(layout, self.pane) if layout and self.pane else None
        if size is None or size == self.size:
            return []
        self.size = size
        return [Resized(*size)]

    def ending(self, fields: list[str]) -> list[Event]:
        """Ended, from the fields of `_ENDING`, once."""
        found = ending(*fields) if len(fields) == len(_ENDING) else None
        if found is None or self.ended:
            return []
        self.ended = True
        return [Ended(found)]


@dataclasses.dataclass
class _Line:
    """A line of commands written, and the replies to it so far.

    tmux answers each command in a block of its own until one fails, and none after it; a line
    it cannot parse gets one block.
    """

    count: int
    done: Callable[[list[Reply]], list[Event]]
    replies: list[Reply] = dataclasses.field(default_factory=list[Reply])


class Backlog:
    """The events a reader has not taken, with at most `limit` bytes of output.

    Past the limit, it drops the output and sizes it holds, and any that come until `resume`,
    and gives `Dropped` instead: a Screen then gives all again. Screens and ends it keeps.
    """

    def __init__(self, limit: int) -> None:
        """Empty."""
        self.limit = limit
        self.dropping = False
        self._events: collections.deque[Event] = collections.deque()
        self._bytes = 0  # of the output held
        self._ended = False
        self._ready = asyncio.Event()

    def put(self, event: Event) -> None:
        """Holds `event` for the reader, or drops it; see the class docstring."""
        if self._ended or (self.dropping and isinstance(event, Output | Resized)):
            return
        if isinstance(event, Output):
            if self._bytes + len(event.data) > self.limit:
                kept = [e for e in self._events if isinstance(e, Screen | Ended)]
                self._events = collections.deque([*kept, Dropped()])
                self._bytes = 0
                self.dropping = True
                self._ready.set()
                return
            self._bytes += len(event.data)
        self._events.append(event)
        self._ready.set()

    def resume(self) -> None:
        """Holds output again, e.g. once a Screen is asked for."""
        self.dropping = False

    def end(self, *, dropping: bool = False) -> None:
        """No more events come; with `dropping`, those held go too."""
        if dropping:
            self._events.clear()
            self._bytes = 0
        self._ended = True
        self._ready.set()

    async def take(self) -> Event | None:
        """The next event, once there is one; None once they ended."""
        while not self._events:
            if self._ended:
                return None
            self._ready.clear()
            await self._ready.wait()
        event = self._events.popleft()
        if isinstance(event, Output):
            self._bytes -= len(event.data)
        return event


class Pending:
    """The lines of commands written and not yet answered, in order."""

    def __init__(self) -> None:
        """None written yet."""
        self._lines: list[_Line] = []

    def expect(self, count: int, done: Callable[[list[Reply]], list[Event]]) -> None:
        """A line of `count` commands was written: `done` gets their replies, fewer on a failure."""
        self._lines.append(_Line(count, done))

    def answer(self, reply: Reply) -> list[Event]:
        """The events of a reply: those of `done` once its line has all it gets."""
        if not self._lines:
            log.warning("tmux answered a command we did not send: %r", reply.lines[:3])
            return []
        line = self._lines[0]
        line.replies.append(reply)
        if len(line.replies) < line.count and reply.ok:
            return []
        self._lines.pop(0)
        return line.done(line.replies)


class TmuxStream:
    """One client in control mode on one session; see the module docstring and `Stream`."""

    def __init__(
        self,
        command: Sequence[str],
        version: tuple[int, int] | None,
        session: Session,
        size: tuple[int, int],
    ) -> None:
        """A client of `command`, tmux with our socket and config, of `version`, on `session`."""
        self.command = list(command)
        self.version = version
        self.session = session
        self.size = size
        # The session until the first Screen names its pane, then that pane, also once another
        # is active, e.g. split off by hand. Quoted: tmux expands `$3` as a variable otherwise.
        self._target = f"'{session.key}'"
        self._parser = Parser()
        self._pending = Pending()
        self.backlog = Backlog(HELD)
        self.state = PaneState()
        self._client_name = ""
        self._closing = False
        self._ending: asyncio.Future[None] | None = None  # the end of the client, once closing
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._first: asyncio.Future[None] | None = None

    async def __aenter__(self) -> Self:
        """Attaches, gives the size, and waits for the first Screen; see `Keeper.stream`."""
        if not re.fullmatch(r"\$\d+", self.session.key):
            raise NoSuchSessionError(f"tmux session key {self.session.key!r} is not one")
        env = {
            name: value for name, value in os.environ.items() if name not in ("TMUX", "TMUX_PANE")
        }
        self._process = await asyncio.create_subprocess_exec(
            *self.command, "-C", "attach-session", "-t", self.session.key,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env,
        )  # fmt: skip
        self._reader = asyncio.create_task(self._read())
        self._first = asyncio.get_running_loop().create_future()
        columns, rows = self.size
        self._send(f"refresh-client -C {columns}x{rows}", warn=True)
        self._capture(first=True)
        try:
            await self._first
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        """Detaches."""
        await self.close()

    def _pipes(self) -> tuple[asyncio.StreamWriter, asyncio.StreamReader]:
        """The input and output of the client; raises RuntimeError before it is entered."""
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise RuntimeError("the stream of a terminal is used before it is entered")
        return process.stdin, process.stdout

    def _fail_first(self, message: str) -> None:
        if self._first and not self._first.done():
            self._first.set_exception(NoSuchSessionError(message))

    # Commands.

    def _send(
        self,
        line: str,
        done: Callable[[Reply], list[Event]] | None = None,
        *,
        warn: bool = False,
    ) -> None:
        """Writes one command; `done` gets its reply.

        Without `done`, a failure is logged, as a warning with `warn`, e.g. for one the stream
        needs.
        """

        def logged(reply: Reply) -> list[Event]:
            if not reply.ok:
                level = logging.WARNING if warn else logging.DEBUG
                detail = b"\n".join(reply.lines)[:200]
                log.log(level, "tmux %s failed: %r", line.split(" ", 1)[0], detail)
            return []

        handler = done or logged
        self._write(line, 1, lambda replies: handler(replies[0]))

    def _write(self, line: str, count: int, done: Callable[[list[Reply]], list[Event]]) -> bool:
        """Writes a line of `count` commands; False if the client takes no more.

        `done` gets their replies, in the order of the stream, fewer if one failed.
        """
        stdin, _ = self._pipes()
        if stdin.is_closing():
            return False
        self._pending.expect(count, done)
        stdin.write(line.encode(errors="surrogateescape") + b"\n")
        return True

    def _capture(self, *, first: bool = False) -> None:
        """Asks for a Screen, by one line of commands, so that no output falls between them.

        The state, history and screen of the pane, the main screen saved under the alternate one,
        and the input tmux holds of a sequence not yet complete.
        """
        target = self._target
        state = " ".join(f"#{{{name}}}" for name in _STATE) + " " + " ".join(_ENDING)
        commands = [
            f"display-message -p -t {target} '{state}'",
            f"capture-pane -p -e -J -t {target} -S - -E -1",
            f"capture-pane -p -e -N -t {target}",
            f"capture-pane -p -e -N -a -q -t {target}",
            f"capture-pane -p -P -C -t {target}",
        ]

        def captured(replies: list[Reply]) -> list[Event]:
            self.state.capturing -= 1
            if len(replies) < len(commands) or not all(reply.ok for reply in replies):
                failed = [reply.lines[:3] for reply in replies if not reply.ok]
                if first:
                    self._fail_first(f"no terminal named {self.session.name}")
                    return []
                log.warning("capturing terminal %s failed: %r", self.session.name, failed)
                return [Dropped()]  # still: the reader may ask again
            return self._captured(replies, first=first)

        if self._write(" ; ".join(commands), len(commands), captured):
            self.state.capturing += 1
        elif first:
            self._fail_first(f"cannot attach to terminal {self.session.name}")

    def _captured(self, replies: list[Reply], *, first: bool) -> list[Event]:
        state_reply, history, screen, saved, pending = replies
        fields = b"".join(state_reply.lines[:1]).decode(errors="replace").split(" ")
        state = dict(zip(_STATE, fields, strict=False))
        if len(fields) != len(_STATE) + len(_ENDING):
            log.warning("tmux gave a state we cannot read: %r", state_reply.lines[:1])
            if first:
                self._fail_first(f"cannot read terminal {self.session.name}")
                return []
            return [Dropped()]
        self.state.pane = state["pane_id"].encode()
        self._target = f"'{state['pane_id']}'"
        self._client_name = state["client_name"]
        found = screen_of(
            state, history.lines, screen.lines, saved.lines, unescape(b"".join(pending.lines))
        )
        self.state.size = (found.columns, found.rows)
        events: list[Event] = [found]
        events += self.state.ending(fields[len(_STATE) :])
        self.backlog.resume()  # output after the Screen counts again, if dropped before
        if first:
            window = state["window_id"]
            ending = ":".join(_ENDING)
            self._send(f"refresh-client -B '{SUBSCRIPTION}:{window}:{ending}'", warn=True)
            if self._first and not self._first.done():
                self._first.set_result(None)
        return events

    # Reading.

    async def _read(self) -> None:
        _, stdout = self._pipes()
        try:
            while chunk := await stdout.read(1 << 16):
                for item in self._parser.feed(chunk):
                    for event in self._handle(item):
                        self.backlog.put(event)
                    if isinstance(item, Notice) and item.line.startswith(b"%exit"):
                        self.backlog.end()  # read on to the end of the pipe, which closes it
        except Exception:
            log.exception("reading the stream of terminal %s failed", self.session.name)
        finally:
            self._fail_first(f"no terminal named {self.session.name}")
            self.backlog.end()

    def _handle(self, item: Reply | PaneOutput | Notice) -> list[Event]:
        if isinstance(item, Reply):
            return self._pending.answer(item)
        if isinstance(item, PaneOutput):
            return self.state.output(item)
        return self.state.notice(item.line)

    # The Stream.

    async def events(self) -> AsyncIterator[Event]:
        """See `Stream.events`; once they ended, at once."""
        while (event := await self.backlog.take()) is not None:
            yield event

    def keys(self, data: bytes) -> None:
        """See `Stream.keys`: by `send-keys -H`, which passes each byte as it is, unlike `-l`."""
        for start in range(0, len(data), KEYS_PER_COMMAND):
            chunk = data[start : start + KEYS_PER_COMMAND]
            self._send(f"send-keys -t {self._target} -H {chunk.hex(' ')}")

    def resize(self, columns: int, rows: int) -> None:
        """See `Stream.resize`."""
        self.size = (columns, rows)
        self._send(f"refresh-client -C {int(columns)}x{int(rows)}")

    def colours(self, foreground: str, background: str) -> None:
        """See `Stream.colours`: since tmux 3.5 as the colours of this client.

        Before, as the style of the pane, until the last client in control mode on it detaches.
        """
        if not (_COLOUR.fullmatch(foreground) and _COLOUR.fullmatch(background)):
            raise ValueError(f"colours must be #rrggbb: {foreground!r}, {background!r}")
        version = self.version
        if version is None or version >= REPORTS:
            pane = self.state.pane.decode()
            for code, colour in ((10, foreground), (11, background)):
                red, green, blue = (colour[i : i + 2] * 2 for i in (1, 3, 5))
                self._send(f"refresh-client -r '{pane}:\x1b]{code};rgb:{red}/{green}/{blue}\x1b\\'")
        else:
            self._send(
                f"set-option -p -t {self._target} window-style 'fg={foreground},bg={background}'"
            )

    def repaint(self) -> None:
        """See `Stream.repaint`: the output before the capture is in it, that after it follows."""
        self._capture()

    async def close(self) -> None:
        """See `Stream.close`: ends the client by the end of its input, also if cancelled."""
        process = self._process
        if process is None:
            return
        if self._closing:  # closed already, or closing: done once that is
            if self._ending:
                await asyncio.shield(self._ending)
            return
        self._closing = True
        self.backlog.end(dropping=True)  # nothing reads them
        try:
            styles = self.version is not None and self.version < REPORTS
            if styles and self._reader and not self._reader.done():
                await self._unstyle()
        finally:
            await self._detach(process)

    async def _detach(self, process: asyncio.subprocess.Process) -> None:
        """Ends the client, and waits for it and for the reader to the end of its pipe.

        In a task of its own, which goes on if this is cancelled, so that nothing stays.
        """
        self._ending = asyncio.ensure_future(self._end(process))
        await asyncio.shield(self._ending)

    async def _end(self, process: asyncio.subprocess.Process) -> None:
        if process.stdin and not process.stdin.is_closing():
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), CLOSE_TIMEOUT)
        except TimeoutError:
            process.terminate()
            await process.wait()
        if self._reader:
            try:
                await asyncio.wait_for(self._reader, CLOSE_TIMEOUT)
            except TimeoutError:
                log.warning("the stream of terminal %s did not end", self.session.name)

    async def _unless_ended(self, reply: asyncio.Future[Reply]) -> Reply | None:
        """The reply, unless the client ends first."""
        if self._reader is None:
            return None
        await asyncio.wait({reply, self._reader}, return_when=asyncio.FIRST_COMPLETED)
        return reply.result() if reply.done() else None

    async def _unstyle(self) -> None:
        """Unsets the style of the pane unless another client in control mode shows it.

        Every stream does so as it closes, before tmux 3.5, also one that gave no colours: so a
        style stays only while one shows the pane, even one left by a Daemon that was killed.
        """
        done: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()

        def answered(reply: Reply) -> list[Event]:
            if not done.done():
                done.set_result(reply)
            return []

        self._send(
            f"list-clients -t {self._target} -F '#{{client_name}} #{{client_control_mode}}'",
            answered,
        )
        try:
            reply = await asyncio.wait_for(self._unless_ended(done), CLOSE_TIMEOUT)
        except TimeoutError:
            return
        if reply is None:  # the client ended meanwhile
            return
        others = [
            line
            for line in reply.lines
            if line.endswith(b" 1") and line.split(b" ")[0] != self._client_name.encode()
        ]
        if reply.ok and not others:
            self._send(f"set-option -p -u -t {self._target} window-style")
