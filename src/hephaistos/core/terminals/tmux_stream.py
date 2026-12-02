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
import contextlib
import dataclasses
import logging
import os
import re
import unicodedata
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from typing import Self

from hephaistos.core.terminals.keeper import (
    Discarded,
    Ended,
    Ending,
    Event,
    KeeperError,
    NoSuchSessionError,
    Output,
    Resized,
    Screen,
    Session,
)
from hephaistos.core.utils import logs

log = logging.getLogger(__name__)

#: Bytes of output queued at least for a reader that lags; past them, the stream discards them
#: (`Discarded`). It reads tmux at once whatever the reader does, so tmux never holds output for it:
#: tmux would hold it without bound beside another client, and its `pause-after` discards output,
#: depending on timing, also for a client alone, and with tmux 3.8 at times without saying so
#: (`%pause`).
QUEUE_LIMIT = 1 << 20
#: Screens of output queued at least, by the size of the last: discarding output must save more
#: than the Screen that shows all again costs, or a reader that always lags gets one after the
#: other.
QUEUE_SCREENS = 2
#: Bytes in one `send-keys -H`: a command takes about 8000 at most, and sends nothing past that
#: while saying it did; its time grows faster than its length.
KEYS_PER_COMMAND = 256
#: The first that takes the colours of a control client (`refresh-client -r`); before, the
#: style of the pane gives them, which a terminal attached beside shows too.
REPORTS = (3, 5)
#: The first that gives joined lines as they are (`capture-pane -J`); before, padded with spaces.
PADDED_BEFORE = (3, 3)
#: The name of the subscription of a client (`refresh-client -B`) by which tmux tells it how the
#: program of its pane ended.
SUBSCRIPTION = "hephaistos-ended"
#: Seconds that closing waits for the client to end after `detach-client`, after SIGTERM and
#: after SIGKILL, then for its reader, and that a command run beside the client may take; past
#: them it gives up on it.
CLOSE_TIMEOUT = 5.0
#: Seconds the first Screen may take, and `FIRST_PER_LINE` for each line of the history limit of
#: the pane (`first_timeout`); a client still silent after that hangs, e.g. as its server is
#: stopped, and the stream gives up on it.
FIRST_TIMEOUT = 10.0
#: Seconds the first Screen may take for each line of the history limit of the pane, as it
#: captures the history twice, as it is and joined: about 18 μs a line with tmux 3.4 (1000000
#: lines of colours in 18 s, 10.7 s by `-N` and 7.3 s by `-J`), and five times that as margin.
FIRST_PER_LINE = 100e-6
#: Bytes read from the client at most at once: what a pipe holds by default on Linux
#: (`man 7 pipe`), so that one read takes a full pipe.
READ_SIZE = 1 << 16
#: Our option on a pane kept once ended: a marker that our hook kept it (`TmuxKeeper`).
ENDED_OPTION = "@hephaistos_ended"
#: Ctrl+D, as a terminal emulator sends it, typed alone: our config binds it to close a dead
#: pane, as a shell closes, and to pass it on to any other (`tmux.config_text`), for clients that
#: run key bindings; control mode runs none, so the stream does the same.
CTRL_D = b"\x04"
#: Whether a pane is dead, its program ended: the condition of that binding.
DEAD = "#{pane_dead}"
#: Lines of an output block of tmux that a log record quotes at most.
QUOTED_LINES = 3

#: Modes a program may have set earlier, which a fresh terminal does not know: the format of
#: tmux, and the sequence that sets them.
MODES = {
    "keypad_cursor_flag": b"\x1b[?1h",
    "keypad_flag": b"\x1b=",
    "mouse_standard_flag": b"\x1b[?1000h",
    "mouse_button_flag": b"\x1b[?1002h",
    "mouse_all_flag": b"\x1b[?1003h",  # not mouse_any_flag, which any of these sets
    "mouse_sgr_flag": b"\x1b[?1006h",
    "mouse_utf8_flag": b"\x1b[?1005h",
    "origin_flag": b"\x1b[?6h",
    "insert_flag": b"\x1b[4h",
    "bracket_paste_flag": b"\x1b[?2004h",  # since tmux 3.8; empty before
}
#: How the program of a pane ended, as `ending` reads it.
_ENDING = (
    "#{pane_dead}",
    f"#{{{ENDED_OPTION}}}",
    "#{pane_dead_status}",
    "#{pane_dead_signal}",
    "#{pane_dead_time}",
)
#: The state of the pane, numbers and IDs only, so spaces separate them, empty ones too.
_STATE = (
    "pane_id",
    "window_id",
    "pane_width",
    "pane_height",
    "history_size",
    "history_limit",  # of the pane: `history-limit` as it was made; from tmux 3.7, as set since
    "alternate_on",
    "alternate_saved_x",
    "alternate_saved_y",
    "cursor_x",
    "cursor_y",
    "cursor_flag",
    "scroll_region_upper",
    "scroll_region_lower",
    "wrap_flag",
    "cursor_shape",  # since tmux 3.8, as the next; empty before
    "cursor_blinking",
    *MODES,
)
#: The shapes of the cursor, as `DECSCUSR` sets them blinking; steady is one more.
_SHAPES = {"block": 1, "underline": 3, "bar": 5}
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
#: A colour as tmux takes it, to give programs, and as the Server takes it from a client.
COLOUR = re.compile(r"#[0-9a-fA-F]{6}")
#: The title a program set last (OSC 0 or 2), which tmux keeps of each pane; empty for the name of
#: the host, which tmux gives a pane as it makes it, before any program sets one.
TITLE = "#{?#{==:#{pane_title},#{host}},,#{pane_title}}"
#: What a title loses for the Screen to write it: control characters, C0 and C1, which would end
#: its sequence or start another.
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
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
        exit_status=int(status) if status else None,
        exit_signal=int(signal) if signal and not status else None,
        ended_at=tmux_time(at) if at else None,
    )


def unescape(data: bytes) -> bytes:
    r"""Output as control mode writes it: each byte below 0x20 and `\` as `\ooo`.

    So every backslash starts an escape, which the codec of Python string escapes reads; the
    other bytes come back as they are through Latin-1.
    """
    return data.decode("unicode_escape").encode("latin-1")


@dataclasses.dataclass(frozen=True)
class OutputBlock:
    """The answer of tmux to one of our commands, from `%begin` to `%end` or `%error`, in order."""

    ok: bool
    lines: list[bytes]


@dataclasses.dataclass(frozen=True)
class PaneOutput:
    """What the program of a pane wrote, unescaped."""

    pane: bytes  # e.g. b"%3"
    data: bytes


@dataclasses.dataclass(frozen=True)
class Notification:
    """Any other line: a notification, e.g. `%layout-change …` or `%exit`."""

    line: bytes


class Parser:
    """Splits what a control client reads into output blocks, output of panes and notifications.

    An output block ends only with the `%end` or `%error` of the time and number of its
    `%begin`: a program can print a line like those, which a capture of its screen then holds.
    Within a block every line is its own, as tmux runs our commands without reading panes between.
    The blocks tmux gives itself, e.g. to the attach, are discarded.
    """

    def __init__(self) -> None:
        """A parser at the start of a stream."""
        self._rest = b""
        self._block: list[bytes] | None = None
        self._stamp = b""  # the time and number of the block
        self._ours = False

    def feed(self, data: bytes) -> list[OutputBlock | PaneOutput | Notification]:
        """What `data` completes, in order."""
        lines = (self._rest + data).split(b"\n")
        self._rest = lines.pop()
        found: list[OutputBlock | PaneOutput | Notification] = []
        for line in lines:
            if self._block is not None:
                ending = line.startswith((b"%end ", b"%error "))
                if ending and b" ".join(line.split(b" ")[1:3]) == self._stamp:
                    if self._ours:
                        found.append(OutputBlock(line.startswith(b"%end "), self._block))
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
                found.append(Notification(line))
        return found


def layout_size(layout: bytes, pane: bytes) -> tuple[int, int] | None:
    """The size of `pane`, e.g. b"%3", in a window layout as `%layout-change` gives it."""
    number = pane.removeprefix(b"%")
    for match in _LEAF.finditer(layout):
        if match[3] == number:
            return int(match[1]), int(match[2])
    return None


_SGR = re.compile(rb"\x1b\[([0-9;:]*)m")
_PEN = re.compile(rb"\x1b\[([0-9;:]*)m|[\x0e\x0f]")  # what `Pen` takes
#: Overline (53), as tmux writes codes of two figures in a capture, which terminals read as
#: blinking: the Screen writes it as 53 again.
_OVERLINE = b"5:3"


def _overlined(line: bytes) -> bytes:
    """A row of a capture with overline as terminals read it."""
    if _OVERLINE not in line:
        return line
    return _SGR.sub(
        lambda match: (
            b"\x1b[%sm" % b";".join(b"53" if p == _OVERLINE else p for p in match[1].split(b";"))
        ),
        line,
    )


_COLOURS = {38: "foreground", 48: "background", 58: "underline"}
#: SGR codes that unset something, and what, as `Pen` keys it: neither bold nor dim, not
#: italic, ..., the default colours.
_OFF = {
    22: ("1", "2"), 23: ("3",), 24: ("4",), 25: ("5",), 27: ("7",), 28: ("8",), 29: ("9",),
    55: ("53",), 39: ("foreground",), 49: ("background",), 59: ("underline",),
}  # fmt: skip


class Pen:
    """The colours, attributes and line drawing of the cells of a capture, as its codes set them.

    `capture-pane -e` carries them from cell to cell, also from row to row: a row that goes on
    in the colours of the one before it has no code. The codes a row starts with are `codes`.
    """

    def __init__(self) -> None:
        """As a fresh terminal: none set."""
        self._set: dict[str, bytes] = {}  # by what each sets, e.g. "foreground" or "1" (bold)
        self.drawing = False  # shifted to G1 (SO), which draws lines in a Screen

    @property
    def background(self) -> bool:
        """Whether a background is set."""
        return "background" in self._set

    def blank(self) -> bool:
        """Whether a space looks as none: without a background, reverse, lines or the like."""
        return not self._set.keys() & {"background", "4", "7", "9", "53"}

    def codes(self) -> bytes:
        """The codes that set them, after a reset and SI; empty if none is."""
        sgr = b"\x1b[0;%sm" % b";".join(self._set.values()) if self._set else b""
        return sgr + (b"\x0e" if self.drawing else b"")

    def write(self, data: bytes) -> None:
        """Takes the codes in `data`, in order."""
        for match in _PEN.finditer(data):
            if match[1] is not None:
                self._apply(match[1].split(b";"))
            else:
                self.drawing = match[0] == b"\x0e"

    def _apply(self, params: list[bytes]) -> None:
        i = 0
        while i < len(params):
            param = params[i]
            if param == _OVERLINE:  # as tmux writes 53
                param = b"53"
            code = int(param.split(b":")[0] or 0)
            i += 1
            if code in _COLOURS:  # by number or RGB, as `38:5:n` or `38;5;n`
                if b":" not in param:
                    count = {b"5": 2, b"2": 4}.get(params[i] if i < len(params) else b"", 0)
                    param, i = b";".join(params[i - 1 : i + count]), i + count
                self._set[_COLOURS[code]] = param
            elif code == 0:
                self._set.clear()
            elif code in _OFF or param == b"4:0":
                for kind in _OFF.get(code, ("4",)):
                    self._set.pop(kind, None)
            else:
                self._set[_kind(code)] = b"4:2" if code == 21 else param  # noqa: PLR2004


def _kind(code: int) -> str:
    """What an SGR code that sets something sets, e.g. "1" for bold, as `Pen` keys it."""
    if 30 <= code <= 37 or 90 <= code <= 97:  # noqa: PLR2004
        return "foreground"
    if 40 <= code <= 47 or 100 <= code <= 107:  # noqa: PLR2004
        return "background"
    return "4" if code == 21 else str(code)  # noqa: PLR2004 (double underlined)


def rows_of(lines: list[bytes], kept: list[int | None] | None = None) -> list[bytes]:
    """The rows of one capture, each on its own: with the codes it starts with, and a reset.

    The reset keeps a background from filling a row a line feed scrolls in, as it does. Each
    row ends after the characters of its text `kept`: the cells tmux cleared after them, written,
    would count as text once the terminal wraps its lines anew, so they are cleared again, each
    run in its background (`ECH`), the cursor moved past them. A row without `kept` ends where
    only spaces that look as none are left.
    """
    pen, rows = Pen(), list[bytes]()
    for i, raw in enumerate(lines):
        line = _overlined(raw)
        start, characters = pen.codes(), kept[i] if kept else None
        row, rest = _cut(line, characters) if characters is not None else (b"", line)
        pen.write(row)
        if characters is not None and not plain(rest).strip(" "):
            row += _cleared(rest, pen)
        else:
            trimmed = rest.rstrip(b" ")
            pen.write(trimmed)
            row += trimmed if pen.blank() else rest
            pen.write(rest[len(trimmed) :])
        rows.append(start + row + b"\x1b[0m\x0f")
    return rows


def _cleared(rest: bytes, pen: Pen) -> bytes:
    """Cells tmux cleared, spaces and codes in a capture, as cleared again after `pen`."""
    data = bytearray()
    runs = list(_TOKENS.finditer(rest))
    i = 0
    while i < len(runs):
        if runs[i][1] is not None:  # a code
            data += runs[i][0]
            pen.write(runs[i][0])
            i += 1
            continue
        count = 0
        while i < len(runs) and runs[i][1] is None:
            count, i = count + 1, i + 1
        if pen.background:
            data += b"\x1b[%dX" % count
        if i < len(runs) or pen.background:  # those at the end, blank, are so already
            data += b"\x1b[%dC" % count
    return bytes(data)


#: A code of a capture with `-e`, or a character, as UTF-8 or a byte that is none.
_TOKENS = re.compile(
    rb"(\x1b\[[0-9;:]*m|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)|[\x0e\x0f])"
    rb"|[\x00-\x7f]|[\xc0-\xff][\x80-\xbf]*|[\x80-\xbf]"
)


def _cut(line: bytes, characters: int) -> tuple[bytes, bytes]:
    """A row of a capture with `-e` cut after so many characters and the codes after them."""
    count = 0
    for match in _TOKENS.finditer(line):
        if match[1] is None:
            if count == characters:
                return line[: match.start()], line[match.start() :]
            count += 1
    return line, b""


#: What a capture with `-e` adds to the text of its rows: colours, line drawing, links.
_CODES = re.compile(rb"\x1b\[[0-9;:]*m|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)|[\x0e\x0f]")


def plain(row: bytes) -> str:
    """The text of a row of a capture with `-e`, as one without it gives it."""
    return _CODES.sub(b"", row).decode(errors="replace")


def _shared(text: str, other: str) -> int:
    """How many characters `text` and `other` begin with alike."""
    # Not by `os.path.commonprefix`, for paths, deprecated since Python 3.15.
    return next(
        (i for i, (a, b) in enumerate(zip(text, other, strict=False)) if a != b),
        min(len(text), len(other)),
    )


def wrapped(
    joined: list[str], rows: list[str], *, padded: bool = False
) -> tuple[list[bool], list[int | None]]:
    """Which rows wrap on into the next, and how many characters of each are text.

    From the text of a capture with `-J` and of its rows, as tmux gives no format for it: the
    text a joined line has, the cells cleared after it it has not. Each joined line covers rows
    in turn: a row wraps if the line goes on past it, while the row has only spaces left, e.g.
    the cell a wide character found too small at its end. Joined lines `padded` with spaces go
    on only with more than spaces, but after a row full of text, and tell not where the text of
    their last rows ends: those are None.
    """
    wraps = [False] * len(rows)
    kept: list[int | None] = [None] * len(rows)
    i = 0
    for line in joined:
        rest = line
        while i < len(rows):
            row = rows[i]
            shared = kept[i] = _shared(rest, row)
            i += 1
            full = shared == len(row) and not row.endswith(" ")  # then no padding follows
            more = rest[shared:].strip(" ") if padded and not full else rest[shared:]
            if row[shared:].strip(" ") or not more:
                kept[i - 1] = None if padded else shared
                break  # its last row
            wraps[i - 1] = True
            rest = rest[shared:]
    return wraps, kept


@dataclasses.dataclass(frozen=True)
class Capture:
    """The output blocks of a capture, from which `screen_of` makes a Screen.

    The state of a pane (`_STATE`), the rows of its history and screen, as they are (`-e -N`)
    and joined where they wrapped (`-J`), the normal screen under the alternate one, the
    incomplete escape sequence tmux holds (`-P`), and the title a program set (`TITLE`).
    """

    state: dict[str, str]
    rows: list[bytes]
    joined: list[bytes]
    normal: list[bytes]
    incomplete: bytes
    normal_joined: list[bytes] = dataclasses.field(default_factory=list[bytes])  # -J of `normal`
    padded: bool = False  # joined lines padded with spaces, as before tmux 3.3
    title: str = ""


def screen_of(capture: Capture) -> Screen:
    """The Screen from the blocks of a capture, for a fresh terminal of the size of the pane.

    The title, empty if none was set, as a terminal keeps the one it had; the rows of the history
    and the screen, each with the spaces at its end, which carry their background; those that
    wrapped written to the end, so the terminal wraps them as tmux did, and again at another
    width; under the alternate screen, after the history, the normal screen; then the scroll
    region, the cursor and its shape, the modes, and the incomplete escape sequence.
    """
    state, rows = capture.state, capture.rows
    columns, height = int(state["pane_width"]), int(state["pane_height"])
    history = max(0, len(rows) - height)
    cursor = int(state["cursor_y"]) + history if int(state["cursor_x"]) >= columns else None
    written, wraps = _rows_wrapped(rows, capture.joined, columns, cursor, padded=capture.padded)
    alternate = state["alternate_on"] == "1"
    # tmux marks cells of line drawing by SO and SI (`\x0e`, `\x0f`): so G1 draws lines.
    data = bytearray(b"\x1b]2;" + _CONTROLS.sub("", capture.title).encode() + b"\x07\x1b)0")
    if alternate:  # which saves the cursor, as the program left it there
        data += _lines(written[:history], wraps[:history]) + (b"\r\n" if history else b"")
        saved_y, saved_x = int(state["alternate_saved_y"]), int(state["alternate_saved_x"])
        waiting = saved_y if saved_x >= columns else None
        normal, normal_wraps = _rows_wrapped(
            capture.normal, capture.normal_joined, columns, waiting, padded=capture.padded
        )
        data += _lines(normal, normal_wraps)
        if saved_x >= columns and saved_y < len(normal):  # waiting to wrap, as the cursor below
            data += b"\x1b[%d;1H" % (saved_y + 1) + normal[saved_y]
        elif saved_y < height:
            data += b"\x1b[%d;%dH" % (saved_y + 1, saved_x + 1)
        # Which saves the cursor; none was, after `?1047h` or `?47h`, which save none.
        data += b"\x1b[?1049h\x1b[H" if saved_y < height else b"\x1b[?1047h\x1b[H"
        data += _lines(written[history:], wraps[history:])
    else:
        data += _lines(written, wraps)
    data += _modes(state, written[history:], columns, height)
    data += b"\x0f\x1b)B"  # G0 again, and G1 as a fresh terminal has it
    return Screen(bytes(data + capture.incomplete), columns, height, int(state["history_limit"]))


def _rows_wrapped(
    rows: list[bytes], joined: list[bytes], columns: int, full: int | None, *, padded: bool
) -> tuple[list[bytes], list[bool]]:
    """Rows of a capture as a Screen writes them, and which wrap on into the next.

    By the same capture joined (`wrapped`); the row `full` written to its end, as the cursor
    waits there to wrap.
    """
    texts = [plain(row) for row in rows]
    wraps, kept = wrapped([plain(line) for line in joined], texts, padded=padded)
    if full is not None and rows:
        at = min(full, len(rows) - 1)
        kept[at] = len(texts[at])
    for i, wraps_on in enumerate(wraps[:-1]):  # only once written to its end, e.g. not cleared
        if wraps_on and not _to_its_end(texts[i], kept[i], texts[i + 1], columns):
            wraps[i] = False
    return rows_of(rows, kept), wraps


def _to_its_end(text: str, kept: int | None, after: str, columns: int) -> bool:
    """Whether a row written so far goes on into the next by the terminal wrapping it.

    So it does written to its last cell, or to the one before, which a wide character after it
    found too small, so that it wraps. Rows tmux cleared have fewer cells (`-N` gives those it
    has), e.g. one cleared while the cursor waited to wrap at its end.
    """
    width = _width(text if kept is None else text[:kept])
    wide = bool(after) and _width(after[0]) == 2  # noqa: PLR2004
    return width >= columns or (width == columns - 1 and wide)


def _width(text: str) -> int:
    """The cells text takes, as tmux counts them but for characters whose width it changed."""
    return sum(
        0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
        for c in text
    )


def _lines(rows: list[bytes], wraps: list[bool]) -> bytes:
    """The rows, each wrapped on into the next or broken from it as `wraps` says."""
    data = bytearray()
    for i, row in enumerate(rows):
        data += row
        if i < len(rows) - 1 and not wraps[i]:
            data += b"\r\n"
    return bytes(data)


def _modes(state: dict[str, str], shown: list[bytes], columns: int, rows: int) -> bytes:
    """The scroll region, the cursor and its shape, and the modes, after the rows `shown`."""
    data = bytearray()
    upper, lower = int(state["scroll_region_upper"]), int(state["scroll_region_lower"])
    if (upper, lower) != (0, rows - 1):
        data += f"\x1b[{upper + 1};{lower + 1}r".encode()  # which moves the cursor home
    origin = state["origin_flag"] == "1"
    if origin:  # which moves it home too, and makes its rows count from the scroll region
        data += MODES["origin_flag"]
    x, y = int(state["cursor_x"]), int(state["cursor_y"])
    # Origin mode keeps the cursor in the scroll region, but for one restored there (`ESC 8`).
    row = max(1, y - upper + 1) if origin else y + 1
    if x >= columns:  # past the last cell, waiting to wrap: as after writing its row again
        data += f"\x1b[{row};1H".encode() + (shown[y] if y < len(shown) else b"")
    else:
        data += f"\x1b[{row};{x + 1}H".encode()
    for mode, sequence in MODES.items():  # none moves the cursor
        if state[mode] == "1" and mode != "origin_flag":
            data += sequence
    if state["wrap_flag"] == "0":
        data += b"\x1b[?7l"
    if state["cursor_flag"] == "0":
        data += b"\x1b[?25l"
    if shape := _SHAPES.get(state["cursor_shape"]):
        data += b"\x1b[%d q" % (shape + (state["cursor_blinking"] != "1"))
    return bytes(data)


class PaneState:
    """What the events of one pane are told from, as the stream gets to know it."""

    def __init__(self) -> None:
        """The state before the first Screen: no pane known, so all its output is discarded."""
        self.pane = b""  # e.g. b"%3"
        self.window = b""  # e.g. b"@2"
        self.size: tuple[int, int] | None = None  # columns and rows
        self.gone = False  # the pane, e.g. killed by hand while its session lives
        self.capturing = 0  # captures sent, not yet answered: output meanwhile is in them
        self.ended = False

    def output(self, item: PaneOutput) -> list[Event]:
        """Output, unless it is in a capture coming, or of another pane, e.g. split by hand."""
        if self.capturing or item.pane != self.pane or not item.data:
            return []
        return [Output(item.data)]

    def notification(self, line: bytes) -> list[Event]:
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
            log.info("ignored a notification of tmux: %r", line[: logs.QUOTED])
        return []

    def _resized(self, line: bytes) -> list[Event]:
        # `%layout-change @1 <layout> <visible layout> <flags>`
        match line.split(b" ", 4):
            case [_, window, layout, *visible] if self.pane and window == self.window:
                # The pane gone from the layout; its size as shown, e.g. zoomed.
                if layout_size(layout, self.pane) is None:
                    self.gone = True
                    return []
                size = layout_size(visible[0] if visible else layout, self.pane)
            case _:
                return []
        if size is None or size == self.size:  # None: another pane zoomed, which hides it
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
class _CommandList:
    """A command list written, on one line, and the output blocks that answer it so far.

    tmux answers each command in a block of its own until one fails, and none after it; a list
    it cannot parse gets one block.
    """

    count: int
    done: Callable[[list[OutputBlock]], list[Event]]
    blocks: list[OutputBlock] = dataclasses.field(default_factory=list[OutputBlock])


class OutputQueue:
    """The events a reader has not taken, with at most `limit` bytes of output.

    Past the limit, it discards the output and sizes it holds, and any that come until `resume`,
    and gives `Discarded` instead: a Screen then gives all again. A Screen replaces all it holds
    but an end, as it shows all. The limit is `least`, or `QUEUE_SCREENS` times the size of the
    last Screen, if more.
    """

    def __init__(self, least: int) -> None:
        """Empty."""
        self.least = least
        self.limit = least
        self.discarding = False
        self._events: collections.deque[Event] = collections.deque()
        self._bytes = 0  # of the output held
        self._ended = False
        self._ready = asyncio.Event()

    def put(self, event: Event) -> None:
        """Queues `event` for the reader, or discards it; see the class docstring."""
        if self._ended or (self.discarding and isinstance(event, Output | Resized)):
            return
        if isinstance(event, Output):
            if self._bytes + len(event.data) > self.limit:
                kept = [e for e in self._events if isinstance(e, Screen | Ended)]
                self._events = collections.deque([*kept, Discarded()])
                self._bytes = 0
                self.discarding = True
                self._ready.set()
                return
            self._bytes += len(event.data)
        elif isinstance(event, Screen):
            self.limit = max(self.least, QUEUE_SCREENS * len(event.data))
            ended = [e for e in self._events if isinstance(e, Ended)]
            self._events = collections.deque([event, *ended])
            self._bytes = 0
            self._ready.set()
            return
        self._events.append(event)
        self._ready.set()

    def resume(self) -> None:
        """Queues output again, e.g. once a Screen is asked for."""
        self.discarding = False

    def end(self, *, discarding: bool = False) -> None:
        """No more events come; with `discarding`, those held go too."""
        if discarding:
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
    """The command lists written and not yet answered, in order."""

    def __init__(self) -> None:
        """None written yet."""
        self._lists: list[_CommandList] = []

    def expect(self, count: int, done: Callable[[list[OutputBlock]], list[Event]]) -> None:
        """A list of `count` commands was written: `done` gets their blocks, fewer on a failure."""
        self._lists.append(_CommandList(count, done))

    def answer(self, block: OutputBlock) -> list[Event]:
        """The events of a block: those of `done` once its list has all it gets."""
        if not self._lists:
            log.warning("tmux answered a command that was not sent: %r", block.lines[:QUOTED_LINES])
            return []
        commands = self._lists[0]
        commands.blocks.append(block)
        if len(commands.blocks) < commands.count and block.ok:
            return []
        self._lists.pop(0)
        return commands.done(commands.blocks)


def first_timeout(history_limit: int) -> float:
    """Seconds the first Screen of a pane may take that keeps `history_limit` lines above it."""
    return FIRST_TIMEOUT + FIRST_PER_LINE * history_limit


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
        self.queue = OutputQueue(QUEUE_LIMIT)
        self.state = PaneState()
        self._closing: asyncio.Future[None] | None = None  # the close, once begun
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._first: asyncio.Future[None] | None = None

    async def __aenter__(self) -> Self:
        """Attaches, gives the size, and waits for the first Screen; see `Keeper.stream`.

        Up to `first_timeout` of the history limit of the session, past which it raises
        KeeperError. Cancelled or failing, it detaches first.
        """
        if not re.fullmatch(r"\$\d+", self.session.key):
            raise NoSuchSessionError(f"invalid tmux session key {self.session.key!r}")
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
        deadline = first_timeout(self.session.history_limit)
        try:
            async with asyncio.timeout(deadline):
                await self._first
        except TimeoutError:
            await self.close()
            raise KeeperError(
                f"tmux did not show terminal {self.session.name} within {deadline:g} s"
            ) from None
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
        done: Callable[[OutputBlock], list[Event]] | None = None,
        *,
        warn: bool = False,
        count: int = 1,
    ) -> None:
        """Writes one command, which tmux answers in `count` blocks; `done` gets each block.

        Without `done`, a failure is logged, as a warning with `warn`, e.g. for one the stream
        needs.
        """

        def logged(block: OutputBlock) -> list[Event]:
            if not block.ok:
                level = logging.WARNING if warn else logging.DEBUG
                detail = b"\n".join(block.lines)[: logs.QUOTED]
                log.log(level, "tmux %s failed: %r", line.split(" ", 1)[0], detail)
            return []

        handler = done or logged
        self._write(line, count, lambda blocks: [e for block in blocks for e in handler(block)])

    def _write(
        self, line: str, count: int, done: Callable[[list[OutputBlock]], list[Event]]
    ) -> bool:
        """Writes a command list of `count` commands; False if the client takes no more.

        `done` gets their blocks, in the order of the stream, fewer if one failed.
        """
        stdin, _ = self._pipes()
        if stdin.is_closing():
            return False
        self._pending.expect(count, done)
        stdin.write(line.encode(errors="surrogateescape") + b"\n")
        return True

    def _capture(self, *, first: bool = False) -> None:
        """Asks for a Screen, by one command list, so that no output falls between them.

        The state of the pane, the rows of its history and screen, as they are and joined where
        they wrapped, the normal screen under the alternate one, the incomplete escape sequence
        tmux holds, and its title.
        """
        target = self._target
        state = " ".join(f"#{{{name}}}" for name in _STATE) + " " + " ".join(_ENDING)
        commands = [
            f"display-message -p -t {target} '{state}'",
            f"capture-pane -p -e -N -t {target} -S -",
            f"capture-pane -p -e -J -t {target} -S -",  # -e: line drawing as in the rows
            f"capture-pane -p -e -N -a -q -t {target}",
            f"capture-pane -p -e -J -a -q -t {target}",
            f"capture-pane -p -P -C -t {target}",
            f"display-message -p -t {target} '{TITLE}'",
        ]

        def captured(blocks: list[OutputBlock]) -> list[Event]:
            self.state.capturing -= 1
            if len(blocks) < len(commands) or not all(block.ok for block in blocks):
                failed = [block.lines[:QUOTED_LINES] for block in blocks if not block.ok]
                if first:
                    self._fail_first(f"no terminal named {self.session.name}")
                    return []
                log.warning("capturing terminal %s failed: %r", self.session.name, failed)
                self.queue.end()  # e.g. its pane killed: a new stream finds the session again
                return []
            return self._captured(blocks, first=first)

        if self._write(" ; ".join(commands), len(commands), captured):
            self.state.capturing += 1
        elif first:
            self._fail_first(f"cannot attach to terminal {self.session.name}")

    def _captured(self, blocks: list[OutputBlock], *, first: bool) -> list[Event]:
        state_block, rows, joined, normal, normal_joined, incomplete, title = blocks
        fields = b"".join(state_block.lines[:1]).decode(errors="replace").split(" ")
        state = dict(zip(_STATE, fields, strict=False))
        if len(fields) != len(_STATE) + len(_ENDING):
            log.warning("cannot parse the state that tmux gave: %r", state_block.lines[:1])
            if first:
                self._fail_first(f"cannot read terminal {self.session.name}")
            self.queue.end()
            return []
        self.state.pane = state["pane_id"].encode()
        self.state.window = state["window_id"].encode()
        self._target = f"'{state['pane_id']}'"
        found = screen_of(
            Capture(
                state,
                rows.lines,
                joined.lines,
                normal.lines,
                unescape(b"".join(incomplete.lines)),
                normal_joined=normal_joined.lines,
                padded=self.version is not None and self.version < PADDED_BEFORE,
                title=b"".join(title.lines[:1]).decode(errors="replace"),
            )
        )
        self.state.size = (found.columns, found.rows)
        events: list[Event] = [found]
        events += self.state.ending(fields[len(_STATE) :])
        self.queue.resume()  # output after the Screen counts again, if discarded before
        if first:
            # Of the window, as tmux from 3.3 skips a dead pane for one of the pane; of this
            # pane in it, not of the one active, e.g. split off by hand.
            window, pane = state["window_id"], state["pane_id"]
            ending = f"#{{P:#{{?#{{==:#{{pane_id}},{pane}}},{':'.join(_ENDING)},}}}}"
            self._send(f"refresh-client -B '{SUBSCRIPTION}:{window}:{ending}'", warn=True)
            if self._first and not self._first.done():
                self._first.set_result(None)
        return events

    # Reading.

    async def _read(self) -> None:
        """Reads to the end of the pipe, which closes it, also once the events ended.

        Once handling what tmux sent fails, the events end and the client detaches, as on a
        close (`_detach`).
        """
        _, stdout = self._pipes()
        failed = False
        try:
            while chunk := await stdout.read(READ_SIZE):
                if failed:
                    continue
                try:
                    self._take(chunk)
                except Exception:
                    log.exception("reading the stream of terminal %s failed", self.session.name)
                    failed = True
                    self._fail_first(f"cannot read terminal {self.session.name}")
                    self.queue.end()
                    self._detach()
        finally:
            self._fail_first(f"no terminal named {self.session.name}")
            self.queue.end()

    def _take(self, chunk: bytes) -> None:
        for item in self._parser.feed(chunk):
            for event in self._handle(item):
                self.queue.put(event)
            exited = isinstance(item, Notification) and item.line.startswith(b"%exit")
            if self.state.gone or exited:
                self.queue.end()

    def _handle(self, item: OutputBlock | PaneOutput | Notification) -> list[Event]:
        if isinstance(item, OutputBlock):
            return self._pending.answer(item)
        if isinstance(item, PaneOutput):
            return self.state.output(item)
        return self.state.notification(item.line)

    # The Stream.

    async def events(self) -> AsyncIterator[Event]:
        """See `Stream.events`; once they ended, at once."""
        while (event := await self.queue.take()) is not None:
            yield event

    async def keys(self, data: bytes) -> None:
        """See `Stream.keys`: by `send-keys -H`, which passes each byte as it is, unlike `-l`.

        Ctrl+D alone closes a dead pane, as our config binds it (`CTRL_D`): tmux tells, as it
        runs the command, whether the pane is dead, and runs the one it chose in a block of its
        own, after that of `if-shell`.
        """
        target = self._target
        if data == CTRL_D:
            passed = f"send-keys -t {target} -H {data.hex()}"
            self._send(
                f"if-shell -F -t {target} '{DEAD}' {{ kill-pane -t {target} }} {{ {passed} }}",
                count=2,
            )
        else:
            for start in range(0, len(data), KEYS_PER_COMMAND):
                chunk = data[start : start + KEYS_PER_COMMAND]
                self._send(f"send-keys -t {target} -H {chunk.hex(' ')}")
        stdin, _ = self._pipes()
        with contextlib.suppress(ConnectionError):  # the client ended: the keys go nowhere
            await stdin.drain()

    def resize(self, columns: int, rows: int) -> None:
        """See `Stream.resize`."""
        self.size = (columns, rows)
        self._send(f"refresh-client -C {int(columns)}x{int(rows)}")

    def colours(self, foreground: str, background: str) -> None:
        """See `Stream.colours`: since tmux 3.5 as the colours of this client.

        Before, as the style of the pane, until the last client in control mode on it detaches.
        """
        if not (COLOUR.fullmatch(foreground) and COLOUR.fullmatch(background)):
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

    @property
    def detached(self) -> bool:
        """Whether the client ended, and its reader with it: nothing of it stays."""
        process, reader = self._process, self._reader
        return bool(process and process.returncode is not None and reader and reader.done())

    async def close(self) -> None:
        """See `Stream.close`: ends the client by `detach-client`.

        In a task of its own, which goes on if this is cancelled, so that nothing stays; a
        second call waits for the end the first began.
        """
        process = self._process
        if process is None:
            return
        if self._closing is None:
            self.queue.end(discarding=True)  # nothing reads them
            self._closing = asyncio.ensure_future(self._close(process))
        await asyncio.shield(self._closing)

    def _detach(self) -> None:
        """Asks the client to detach, which ends it once tmux answered.

        The ordinary way to end a client in control mode, rather than the end of its input: up
        to tmux 3.8, the end of the input, or an empty line, while output of the pane is queued
        for the client, can make the server exit with "fatal: not enough data" (tmux issue
        5905, fixed by commit 608f3078).
        """
        self._send("detach-client")

    async def _close(self, process: asyncio.subprocess.Process) -> None:
        """Ends the client by `detach-client`, else SIGTERM, else SIGKILL; then its input.

        Each is given `CLOSE_TIMEOUT`. The client is ours, so killing it detaches it, as any
        client of tmux that ends: its session runs on. Its input closes once its output was
        read to the end, so that tmux never sees the end of the input of a client it serves.
        """
        ends = (
            ("detach-client", self._detach),
            ("SIGTERM", process.terminate),
            ("SIGKILL", process.kill),
        )
        for name, end in ends:
            if name != "detach-client":
                terminal = self.session.name
                log.warning("the client of terminal %s did not exit; sending %s", terminal, name)
            with contextlib.suppress(ProcessLookupError):  # it ended meanwhile
                end()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), CLOSE_TIMEOUT)
                break
        else:
            log.warning("the client of terminal %s did not exit on SIGKILL", self.session.name)
        if self._reader:
            try:
                await asyncio.wait_for(self._reader, CLOSE_TIMEOUT)
            except TimeoutError:
                log.warning("the stream of terminal %s did not end", self.session.name)
        if process.stdin:
            process.stdin.close()
        if self.version is not None and self.version < REPORTS and self.state.pane:
            await self._unstyle()

    async def _tmux(self, *args: str) -> bytes | None:
        """The output of a command of tmux, beside the client; None if it failed.

        One that does not end within `CLOSE_TIMEOUT`, or whose wait is cancelled, e.g. as the
        event loop ends, is killed if it still runs, and waited for, so that nothing of it stays:
        by `communicate`, which reads its output to the end, also of one that ended, as reading
        may have paused on output not read; its pipe closes only then, and `wait` of Python 3.12
        ends only then too (fixed by gh-119710). Shielded, so that this goes on if cancelled
        again.
        """
        process = await asyncio.create_subprocess_exec(
            *self.command, *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        communicated = False
        try:
            output, _ = await asyncio.wait_for(process.communicate(), CLOSE_TIMEOUT)
            communicated = True
        except TimeoutError:
            return None
        finally:
            if not communicated:
                if process.returncode is None:
                    process.kill()
                await asyncio.shield(process.communicate())
        return output if process.returncode == 0 else None

    async def _unstyle(self) -> None:
        """Unsets the style of the pane unless another client in control mode shows it.

        Every stream does so once detached, before tmux 3.5, also one that gave no colours: so
        a style stays only while one shows the pane, even one left by a Daemon that was killed.
        Two closing at once: the last to detach sees none.
        """
        pane = self.state.pane.decode()
        clients = await self._tmux("list-clients", "-t", pane, "-F", "#{client_control_mode}")
        if clients is not None and b"1" not in clients.split():
            await self._tmux("set-option", "-p", "-u", "-t", pane, "window-style")
