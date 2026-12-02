"""The stream of a Terminal through tmux control mode, with real tmux (each version, by
scripts/test_tmux_versions.sh): first screens, keys, sizes, ends, pauses and colours."""

import asyncio
import contextlib
import fcntl
import functools
import os
import pty
import re
import shlex
import signal
import struct
import sys
import termios
import textwrap
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

import support
from hephaistos.core.terminals import tmux_stream
from hephaistos.core.terminals.keeper import (
    Discarded,
    Ended,
    Event,
    KeeperError,
    NoSuchSessionError,
    Output,
    Resized,
    Screen,
    Session,
    Stream,
)
from hephaistos.core.terminals.tmux import TmuxKeeper
from support import (
    Gate,
    Reaped,
    eventually,
    keeper_like,
    process_state,
    running,
    signal_own,
    silent_client,
)

pytestmark = pytest.mark.tmux

SIZE = (80, 24)
TIMEOUT = 30.0


#: tmux on the socket of a Keeper, in UTF-8 whatever the locale, with the config of tmux.
tmux = functools.partial(support.tmux, config=None, utf8=True)


def program(path: Path, code: str) -> list[str]:
    """A Python program at `path`, as the command of a Terminal."""
    path.write_text(textwrap.dedent(code), encoding="utf-8")
    return [sys.executable, str(path)]


def new(keeper: TmuxKeeper, tmp_path: Path, command: list[str] | None, name: str = "t") -> Session:
    return keeper.create(uuid.uuid4(), name, tmp_path, command, {"SHELL": "/bin/sh"}, size=SIZE)


def run[T](scenario: Coroutine[Any, Any, T]) -> T:
    """Runs a coroutine, failing it after TIMEOUT."""
    return asyncio.run(asyncio.wait_for(scenario, TIMEOUT))


async def collect(stream: Stream, until: Callable[[list[Event]], bool]) -> list[Event]:
    """The events of `stream` up to the first for which `until` holds of those so far."""
    found: list[Event] = []
    async for event in stream.events():
        found.append(event)
        if until(found):
            break
    return found


def output(events: list[Event]) -> bytes:
    return b"".join(event.data for event in events if isinstance(event, Output))


async def for_a_while(stream: Stream, seconds: float) -> list[Event]:
    """The events of `stream` for `seconds`, or up to their end."""
    found: list[Event] = []
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            async for event in stream.events():
                found.append(event)  # noqa: PERF401 (those before the time is up)
    return found


def detached(stream: Stream) -> bool:
    """Whether the client of `stream` ended, and its reader with it: nothing of it stays."""
    assert isinstance(stream, tmux_stream.TmuxStream)
    return stream.detached


# The first screen.

#: An SGR sequence, or SO or SI, which tmux puts around cells of line drawing.
CODES = re.compile(r"\x1b\[([0-9;:]*)m|([\x0e\x0f])")
#: The attribute of cells of line drawing, between SO and SI.
DRAWING = "line drawing"


Cells = list[list[tuple[str, tuple[tuple[str, object], ...]]]]


def cells(capture: str) -> Cells:
    """A capture with `-e -N` as rows of (character, attributes), the state carried across rows,
    without plain spaces at their ends: two captures of what looks the same compare equal,
    however tmux placed the codes, while spaces that carry a background count.

    With `-N`, tmux gives the cells it allocated to a row, a quarter, a half or all of its width
    at once (`grid_expand_line`), and SI before those after a cell of line drawing: so SO and SI
    count as attributes, as SGR does, and those spaces look as none.
    """
    state: dict[str, object] = {}
    rows: Cells = []
    for line in capture.split("\n"):
        row: list[tuple[str, tuple[tuple[str, object], ...]]] = []
        pos = 0
        for match in [*CODES.finditer(line), None]:
            end = match.start() if match else len(line)
            row.extend((ch, tuple(sorted(state.items()))) for ch in line[pos:end])
            if match is None:
                break
            if match[2] == "\x0e":
                state[DRAWING] = True
            elif match[2]:
                state.pop(DRAWING, None)
            else:
                styled(state, match[1].replace(":", ";").split(";"))
            pos = match.end()
        while row and row[-1] == (" ", ()):  # plain spaces at the end look as none
            row.pop()
        rows.append(row)
    while rows and not rows[-1]:
        rows.pop()
    return rows


def styled(state: dict[str, object], codes: list[str]) -> None:
    """Applies the codes of one SGR sequence to `state`."""
    i = 0
    while i < len(codes):
        code = int(codes[i] or 0)
        if code in (38, 48, 58):  # a colour by number or RGB
            width = 2 if codes[i + 1] == "5" else 4
            state[str(code)] = tuple(codes[i + 1 : i + 1 + width])
            i += width
        elif code in (39, 49, 59):
            state.pop(str(code - 1), None)
        elif 30 <= code <= 37 or 90 <= code <= 97:
            state["38"] = str(code)
        elif 40 <= code <= 47 or 100 <= code <= 107:
            state["48"] = str(code)
        elif code in (22, *range(23, 30)):  # off: bold and dim, or the one 20 below
            for off in ("1", "2") if code == 22 else (str(code - 20),):
                state.pop(off, None)
        elif code == 0:  # which leaves line drawing on, as tmux has it (`GRID_ATTR_CHARSET`)
            for key in [key for key in state if key != DRAWING]:
                del state[key]
        else:
            state[str(code)] = True
        i += 1


#: What a pane shows beside its cells, and how it takes what comes: the cursor, the modes.
STATE = " ".join(
    f"{name}=#{{{name}}}"
    for name in (
        "cursor_x", "cursor_y", "cursor_flag", "cursor_shape", "cursor_blinking", "alternate_on",
        "scroll_region_upper", "scroll_region_lower", "wrap_flag", *tmux_stream.MODES,
    )
)  # fmt: skip
SAVED = "#{?alternate_on,saved=#{alternate_saved_x}/#{alternate_saved_y},}"


def shown(keeper: TmuxKeeper, target: str) -> tuple[Cells, str]:
    """The cells of a pane, its history too, and its cursor and modes."""
    screen = tmux(keeper, "capture-pane", "-p", "-e", "-N", "-S", "-", "-t", target)
    state = shown_state(keeper, target)
    shown_cells = cells(screen)
    if "saved=" in state:  # the main screen under the alternate one too
        saved = tmux(keeper, "capture-pane", "-p", "-e", "-N", "-a", "-q", "-t", target)
        shown_cells += [[("saved under it:", ())], *cells(saved)]
    return shown_cells, state


def shown_state(keeper: TmuxKeeper, target: str) -> str:
    """The cursor and modes of a pane (`STATE`), and the cursor saved under the alternate screen."""
    return tmux(keeper, "display-message", "-p", "-t", target, f"{STATE} {SAVED}").strip()


def assert_same(  # noqa: PLR0913 - the panes, then what may differ
    keeper: TmuxKeeper,
    replay: str,
    pane: str,
    uncoloured: int = 2,
    oldest: int = 0,
    *,
    outside: bool = False,
) -> None:
    """Fails naming the first row where the screens of two panes differ, history included, but
    for the `oldest` rows of the history, and with tmux 3.2a rows without text.

    But for the colours the program set just before the capture, which `Screen` loses: on at
    most `uncoloured` rows, the text written after the capture in them may show without them.
    And for a cursor `outside` the scroll region at the capture, with origin mode, which the
    Screen places in the region (`in_region`).
    """
    (got, got_state), (want, want_state) = shown(keeper, replay), shown(keeper, pane)
    keeper.check()
    if keeper.version is not None and keeper.version < tmux_stream.PADDED_BEFORE:
        # tmux 3.2a pads joined lines with spaces: a row a line wrapped into with spaces alone,
        # e.g. one ending in a space past a row, cannot be told from them, so it is not there.
        got, want = [row for row in got if row], [row for row in want if row]
    if oldest:  # rows counted from the newest, as the oldest may be gone
        rows = min(len(got), len(want)) - oldest
        got, want = got[-rows:], want[-rows:]
    lost = 0
    for row in range(max(len(got), len(want))):
        mine, theirs = (got[row : row + 1] or [[]])[0], (want[row : row + 1] or [[]])[0]
        if mine == theirs:
            continue
        same_text = [ch for ch, _ in mine] == [ch for ch, _ in theirs] and all(
            a == b or not a for (_, a), (_, b) in zip(mine, theirs, strict=True)
        )
        lost += 1
        if not same_text or lost > uncoloured:
            captures = [
                tmux(keeper, "capture-pane", "-p", "-e", "-N", "-S", "-", "-t", t)
                for t in (replay, pane)
            ]
            around = [capture.split("\n")[max(0, row - 2) : row + 1] for capture in captures]
            pytest.fail(f"row {row} differs:\n replayed {around[0]!r}\n pane     {around[1]!r}")
    assert got_state == (in_region(want_state) if outside else want_state)


def in_region(state: str) -> str:
    """`state` of a pane with the cursor where origin mode keeps it, in the scroll region, as the
    Screen places one tmux has outside it (see `Screen`)."""
    values = dict(re.findall(r"(\w+)=(\S*)", state))
    if values["origin_flag"] != "1":
        return state
    upper, lower = int(values["scroll_region_upper"]), int(values["scroll_region_lower"])
    row = min(max(int(values["cursor_y"]), upper), lower)
    return re.sub(r"\bcursor_y=\d+", f"cursor_y={row}", state)


def oldest(keeper: TmuxKeeper, pane: str) -> int:
    """How many of the oldest rows of `pane` a replay may lack: tmux drops a tenth of a full
    history at once, so two panes given the same rows drop them at other times."""
    fields = "#{history_size} #{history_limit}"
    size, limit = map(int, tmux(keeper, "display-message", "-p", "-t", pane, fields).split())
    return limit // 10 + 200 if size + SIZE[1] >= limit * 9 // 10 else 0


def assert_same_narrower(
    keeper: TmuxKeeper, replay: str, pane: str, uncoloured: int = 2, *, outside: bool = False
) -> None:
    """As `assert_same`, once both are narrower: rows wrapped by the program join again and
    wrap anew, those it broke stay broken.

    tmux 3.2a pads joined lines with spaces, also the cell a wide character left at the end of
    a row, so a Screen cannot tell them from those written.
    """
    keeper.check()
    if keeper.version is not None and keeper.version < tmux_stream.PADDED_BEFORE:
        return
    if oldest(keeper, pane):  # reflowing a full history, tmux drops rows as it goes
        return
    for target in (replay, pane):
        tmux(keeper, "resize-window", "-t", target, "-x", "50", "-y", str(SIZE[1]))
    assert_same(keeper, replay, pane, uncoloured, outside=outside)


def replayed(keeper: TmuxKeeper, tmp_path: Path, data: bytes, size: tuple[int, int]) -> str:
    """A fresh pane of `size` that got `data` as it is: tmux as the terminal. Its target."""
    name = f"replay-{uuid.uuid4().hex[:8]}"
    replay = tmp_path / f"{name}.bin"
    replay.write_bytes(data)
    done = tmp_path / f"{name}.done"
    sized = Gate(tmp_path / f"{name}.sized")
    script = f"read _ < {sized.quoted}; stty -opost; cat {replay}; touch {done}; exec sleep 600"
    columns, rows = map(str, size)
    tmux(keeper, "new-session", "-d", "-s", name, "-x", columns, "-y", rows, "sh", "-c", script)
    # tmux 3.2a starts a detached session at its default size, whatever -x and -y say.
    tmux(keeper, "resize-window", "-t", f"={name}:", "-x", columns, "-y", rows)
    sized.open()
    eventually(done.exists)
    return f"={name}:"


#: A program that writes until the file `stop` appears, then a title, `done`, after its last step.
WRITERS = {
    "history_limit": """
        import os, sys, time
        for i in range(300):
            line = f"\\x1b[3{i % 8}mline {i}\\x1b[0m of the history, with words to wrap "
            os.write(1, line.encode() * (1 + i % 3) + b"\\r\\n")
        os.write(1, b"\\x1b[44mstatus to the end of the line\\x1b[K\\x1b[0m\\r\\nuser@host:~$ ")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "lines": """
        import os, sys, random
        rng, n = random.Random(1), 0
        while not os.path.exists(sys.argv[1]):
            colour = rng.choice([31, 32, 33, 34, 1, 7])
            words = b"word " * rng.randint(1, 30)
            os.write(1, f"\\x1b[{colour}mline {n}\\x1b[0m ".encode() + words + b"\\r\\n")
            n += 1
        os.write(1, b"\\x1b]0;done\\x07")
        import time; time.sleep(600)
    """,
    "tui": """
        import os, sys, random, time
        rng, n, size = random.Random(2), 0, None
        # The alternate screen, application keys, the mouse.
        os.write(1, b"\\x1b[?1049h\\x1b[?1h\\x1b=\\x1b[?1000h\\x1b[?1006h")
        while not os.path.exists(sys.argv[1]):
            if os.get_terminal_size(1) != size:  # drawn again at a new size, as programs do
                size = os.get_terminal_size(1)
                rows = size.lines
                # Cleared, with a scroll region.
                os.write(1, f"\\x1b[r\\x1b[H\\x1b[2J\\x1b[2;{rows - 1}r".encode())
            os.write(1, f"\\x1b[1;1H\\x1b[7m status {n:8d} \\x1b[K\\x1b[0m".encode())
            item = f"\\x1b[{rows - 1};1H\\n\\x1b[3{n % 8}mitem {n}\\x1b[0m ".encode()
            os.write(1, item + b"x" * rng.randint(0, 60))
            os.write(1, f"\\x1b[{rows};1H\\x1b[44m bottom {n % 97:3d} \\x1b[K\\x1b[0m".encode())
            os.write(1, f"\\x1b[{rng.randint(3, rows - 2)};{rng.randint(1, 70)}H".encode())
            n += 1
            time.sleep(0.001)
        os.write(1, b"\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "edges": """
        import os, sys, time
        columns = os.get_terminal_size(1).columns
        # Wide and combining characters, and a wide one that does not fit at the end of a row.
        os.write(1, "wide 日本語 😀, combining e\\u0301 a\\u0308\\r\\n".encode())
        os.write(1, ("x" * (columns - 1) + "日 after\\r\\n").encode())
        os.write(1, ("a line longer than a row " * 8 + "\\r\\n").encode())
        os.write(1, b"y" * columns)  # the cursor waits to wrap at the end of the row
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"wrapped\\r\\n\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "alternate": """
        import os, sys, time
        # Text on the main screen, the cursor saved by entering the alternate one, drawn on.
        os.write(1, b"\\x1b[44mmain\\x1b[0m screen\\r\\n$ \\x1b[3;9H\\x1b[?1049h\\x1b[2;2Hdrawn")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"\\x1b[?1049lZ\\x1b]0;done\\x07")  # back where it was
        time.sleep(600)
    """,
    "cleared": """
        import os, sys, time
        columns = os.get_terminal_size(1).columns
        # A row cleared while the cursor waits to wrap, then written: it wrapped, not to its end.
        os.write(1, b"first\\r\\n" + b"y" * columns + b"\\x1b[2Knext\\r\\n")
        os.write(1, b"z" * columns + b"\\x1b[2J\\x1b[Hafter\\r\\n")
        # Cells cleared in two backgrounds, and overline.
        os.write(1, b"\\x1b[104m\\x1b[9X\\x1b[20C\\x1b[49m\\x1b[5X\\r\\n")
        os.write(1, b"\\x1b[53mover\\x1b[55m lined")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"\\r\\ndone\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "drawn under": """
        import os, sys, time
        columns = os.get_terminal_size(1).columns
        # Line drawing wrapped from one row into the next, under the alternate screen.
        os.write(1, b"\\x1b(0" + b"q" * (columns + 3) + b"k\\x1b(B main\\r\\n")
        os.write(1, b"y" * columns + b"\\x1b[?1049h\\x1b(0lqk\\x1b(B on the alternate screen")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"\\x1b[?1049lZ\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "charset": """
        import os, sys, time
        # Lines drawn by G0 and by G1; left on, they would be lost, as colours are (see Screen).
        os.write(1, b"\\x1b(0lqqk\\x1b(B by G0\\r\\n\\x1b)0\\x0ex  x\\x0f by G1\\r\\n")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"\\x1b(0mqqj\\x1b(B\\r\\n\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "origin": """
        import os, sys, time
        rows = os.get_terminal_size(1).lines
        # A scroll region, rows counted from it (origin mode), scrolled; the cursor left inside.
        os.write(1, f"\\x1b[2J\\x1b[3;{rows - 3}r\\x1b[?6h".encode())
        os.write(1, b"".join(f"\\x1b[{rows};1Hscrolled {n}\\n".encode() for n in range(40)))
        os.write(1, b"\\x1b[4;10H")
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"here\\x1b[2;3Hand here\\x1b]0;done\\x07")
        time.sleep(600)
    """,
    "pending": """
        import os, sys, time
        os.write(1, b"before \\x1b[3")  # a sequence the program has not finished
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"1mred\\x1b[0m after\\x1b]0;done\\x07")
        time.sleep(600)
    """,
}


def attached_midway(keeper: TmuxKeeper, session: Session, stop: Path) -> tuple[Screen, str, bytes]:
    """The first screen of a stream attached to the program of `session`, which writes until
    `stop` appears, then `done` as its title; the state of the pane then (`STATE`); and the
    output after it, up to that title."""

    async def scenario() -> tuple[str, list[Event]]:
        await asyncio.sleep(0.3)
        async with keeper.stream(session, SIZE) as stream:
            state = await asyncio.to_thread(shown_state, keeper, session.key)
            await asyncio.to_thread(stop.touch)
            found = await collect(stream, lambda found: b"\x1b]0;done\x07" in output(found))
            return state, found

    state, events = run(scenario())
    first = events[0]
    assert isinstance(first, Screen)
    assert (first.columns, first.rows) == SIZE
    return first, state, output(events)


#: Writers whose screens a terminal cannot be given so that it wraps them again as tmux does: a
#: row cleared while the cursor waited to wrap at its end, then written after, wrapped, but
#: has fewer cells than written ones would: tmux joins it, a Screen can only break it.
UNREFLOWED = frozenset({"cleared"})


@pytest.mark.parametrize("kind", list(WRITERS))
def test_the_first_screen_and_the_output_after_it_show_the_pane(
    keeper: TmuxKeeper, tmp_path: Path, kind: str
) -> None:
    """Attached while the program writes, then stopped at once: what the first screen got wrong
    stays. The colours set just before the capture are lost (see `Screen`), so the writers set
    them in the same write as their text."""
    stop = tmp_path / "stop"
    command = [*program(tmp_path / "writer.py", WRITERS[kind]), str(stop)]
    session = new(keeper, tmp_path, command)
    first, _, after = attached_midway(keeper, session, stop)
    target = replayed(keeper, tmp_path, first.data + after, SIZE)
    assert_same(keeper, target, session.key, oldest=oldest(keeper, session.key))
    if kind not in UNREFLOWED:
        assert_same_narrower(keeper, target, f"{session.key}:")


def _codes(final: str, counts: st.SearchStrategy[str]) -> st.SearchStrategy[bytes]:
    return counts.map(lambda count: f"\x1b[{count}{final}".encode())


LINK = b"\x1b]8;;https://example.org\x1b\\a link\x1b]8;;\x1b\\"  # lost where it wraps, unseen

SGR_CODES = [
    "0", "1", "2", "3", "4", "4:3", "7", "9", "53", "21", "22", "24", "27", "39", "49",
    "31", "42", "91", "104", "38;5;123", "48;2;10;20;30", "38:2::1:2:3", "58;5;9", "58;2;1;2;3",
]  # fmt: skip


#: Pieces of what programs write: text, controls, colours, moves, erasing and editing, the scroll
#: region, modes, the alternate screen, line drawing, tab stops, the saved cursor, keys, the
#: mouse, pasting, the cursor and its shape.
PIECES = st.one_of(
    st.lists(st.sampled_from(["word", " ", "-", "日本", "😀", "e\u0301", "x" * 30]), min_size=1)
    .map("".join)
    .map(str.encode),
    st.sampled_from([b"\r\n", b"\n", b"\r", b"\b", b"\t", b"\x1bM", b"\x1bD", b"\x1bE"]),
    st.sampled_from([b"\x1b[?6h", b"\x1b[?6l", b"\x1b[4h", b"\x1b[4l", b"\x1b[?7l", b"\x1b[?7h"]),
    st.sampled_from([b"\x1b[?1049h", b"\x1b[?1049l", b"\x1b(0", b"\x1b(B", b"\x1b[r"]),
    st.sampled_from([b"\x1bH", b"\x1b[g", b"\x1b[3g", b"\x1b7", b"\x1b8"]),
    st.sampled_from([b"\x1b[?1h", b"\x1b[?1l", b"\x1b=", b"\x1b>", b"\x1b[?25l", b"\x1b[?25h"]),
    st.sampled_from([b"\x1b[?1000h", b"\x1b[?1002h", b"\x1b[?1003h", b"\x1b[?1006h"]),
    st.sampled_from([b"\x1b[?1000l", b"\x1b[?2004h", b"\x1b[?2004l", b"\x1b[5 q", b"\x1b[2 q"]),
    st.sampled_from([b"\x1b)0", b"\x0e", b"\x0f", b"\x1b[?1047h", b"\x1b[?1047l", LINK]),
    st.lists(
        st.sampled_from(SGR_CODES),
        min_size=1,
        max_size=3,
    ).map(lambda codes: f"\x1b[{';'.join(codes)}m".encode()),
    st.tuples(st.integers(1, 26), st.integers(1, 82)).map(
        lambda at: f"\x1b[{at[0]};{at[1]}H".encode()
    ),
    st.tuples(st.integers(1, 24), st.integers(1, 24)).map(
        lambda rows: f"\x1b[{min(rows)};{max(rows)}r".encode()
    ),
    *(_codes(final, st.integers(0, 30).map(str)) for final in "ABCDEFGd`"),  # moves
    *(_codes(final, st.sampled_from(["", "0", "1", "2", "3"])) for final in "JK"),  # erasing
    *(_codes(final, st.integers(1, 10).map(str)) for final in "LMP@XST"),  # editing, scrolling
)
WRITTEN = """
    import os, sys, time
    os.write(1, open(sys.argv[2], "rb").read())
    while not os.path.exists(sys.argv[1]):
        time.sleep(0.01)
    os.write(1, open(sys.argv[3], "rb").read() + b"\x1b]0;done\x07")
    time.sleep(600)
"""


#: Pieces not written after the first screen: on `2J`, tmux as the terminal of the replay moves
#: the rows it counts as used into the history, and one erased in a background counts not, but
#: its spaces in it do, as the Screen writes them; tabs and a cursor saved before are lost.
AFTER_NOT = frozenset((b"\x1b[2J", b"\t", b"\x1b8"))


@settings(
    max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@example(  # cells cleared in two backgrounds
    before=b"\x1bH\x1b[19;22H\x1b[17E\x1b[104m\x1b[2 q\x1b[?7l\x1b[9X\x1b=\x1b[24d\x1b[8M\x08"
    b"\x1b[14;45H\x1b[4`\x1b[27m\x1b[5T\x1b[?7h\x1b[?1000l\x1b[3J\x1b[23C\x1b[10;57H\x1b[7X"
    b"\x1b[22d\x1b[5;13r",
    after=b"\x1b[1K\x1b[12;25H\x1b(B\x1b[18E\x1b[19F",
)
@example(before=b"y" * SIZE[0] + b"\x1b[?1049hALT", after=b"")  # waiting to wrap, alternate
@example(  # origin mode on as the scroll region is set, which tmux puts the cursor above
    before=b"\x1b[4L\r\n\x1b[11A\x1b[10L\r\n\x1b[?6h\x1b[4Mword\x1b[4@\r\n\r\n\x1b[28E\x1b[4S"
    b"\r\n\x1b[15C\x1b[28A\r\n\r\n" + b"word" * 13 + b"\x1b[15;24r",
    after=b"",
)
@given(
    before=st.lists(PIECES, max_size=60).map(b"".join),
    after=st.lists(PIECES.filter(lambda piece: piece not in AFTER_NOT), max_size=30).map(b"".join),
)
def test_any_output_shows_the_same_after_the_first_screen(
    keeper: TmuxKeeper, tmp_path: Path, before: bytes, after: bytes
) -> None:
    """Attached between two parts of what a program writes; the second starts with the colours
    and line drawing reset, which the first screen loses (see `Screen`). The examples given
    were found so, by Hypothesis or by hand."""
    name = uuid.uuid4().hex[:8]
    stop, first, second = (tmp_path / f"{name}.{part}" for part in ("stop", "1", "2"))
    first.write_bytes(before)
    second.write_bytes(b"\x1b[0m\x1b(B\x0f" + after)
    command = [*program(tmp_path / "written.py", WRITTEN), *map(str, (stop, first, second))]
    session = new(keeper, tmp_path, command, name)
    first, state, later = attached_midway(keeper, session, stop)
    # Origin mode would keep the cursor in the scroll region, where the Screen places it: what
    # the program writes next, at the cursor, would show elsewhere.
    outside = in_region(state) != state
    assume(not (outside and after))
    target = replayed(keeper, tmp_path, first.data + later, SIZE)
    try:
        assert_same(keeper, target, session.key, uncoloured=0, outside=outside)
        assert_same_narrower(keeper, target, f"{session.key}:", uncoloured=0, outside=outside)
    finally:  # the next example starts afresh
        for pane in (target, session.key):
            tmux(keeper, "kill-session", "-t", pane)


def first_screen(keeper: TmuxKeeper, session: Session) -> Screen:
    """The first Screen of a stream of `session`."""

    async def scenario() -> Screen:
        async with keeper.stream(session, SIZE) as stream:
            async for event in stream.events():
                assert isinstance(event, Screen)
                return event
        raise AssertionError

    return run(scenario())


def test_the_first_screen_keeps_the_cursor_in_the_scroll_region(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """With origin mode, where it keeps the cursor: tmux puts it at the top of the screen as a
    scroll region is set, above the region, which a terminal shows at the top of the region."""
    command = program(tmp_path / "origin.py", f"""
        import os, time
        while os.get_terminal_size(1).lines != {SIZE[1]}:  # set, as the region counts from it
            time.sleep(0.01)
        os.write(1, b"\\x1b[?6h\\x1b[15;{SIZE[1]}rready")
        time.sleep(600)
    """)  # fmt: skip
    session = new(keeper, tmp_path, command)
    # tmux 3.2a starts a detached session at its default size, whatever -x and -y say.
    tmux(keeper, "resize-window", "-t", f"{session.key}:", "-x", str(SIZE[0]), "-y", str(SIZE[1]))
    eventually(lambda: "ready" in tmux(keeper, "capture-pane", "-p", "-t", session.key))
    target = replayed(keeper, tmp_path, first_screen(keeper, session).data, SIZE)
    cursor = "#{cursor_x} #{cursor_y} #{scroll_region_upper} #{origin_flag}"
    assert tmux(keeper, "display-message", "-p", "-t", session.key, cursor).split() == [
        "5", "0", "14", "1",
    ]  # fmt: skip
    assert tmux(keeper, "display-message", "-p", "-t", target, cursor).split() == [
        "5", "14", "14", "1",
    ]  # fmt: skip


def test_the_first_screen_holds_the_history(keeper: TmuxKeeper, tmp_path: Path) -> None:
    command = program(tmp_path / "lines.py", """
        import time
        for i in range(500):
            print(f"line {i}")
        time.sleep(600)
    """)  # fmt: skip
    session = new(keeper, tmp_path, command)
    eventually(lambda: "line 499" in tmux(keeper, "capture-pane", "-p", "-t", session.key))
    data = first_screen(keeper, session).data
    assert re.search(rb"line 0 *\x1b\[0m\x0f\r\n", data)  # tmux 3.2a pads it with spaces
    assert data.count(b"\r\n") >= 499


def test_the_first_screen_gives_the_title_set_before(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Which a shell sets as it draws its prompt: a stream that starts after that gets it."""
    command = program(tmp_path / "titled.py", """
        import os, time
        os.write(1, "\\x1b]2;a title, é #{host}\\x07ready".encode())
        time.sleep(600)
    """)  # fmt: skip
    session = new(keeper, tmp_path, command)
    eventually(lambda: "ready" in tmux(keeper, "capture-pane", "-p", "-t", session.key))
    assert first_screen(keeper, session).data.startswith("\x1b]2;a title, é #{host}\x07".encode())


def test_the_first_screen_gives_no_title_if_none_was_set(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """tmux gives a new pane the name of the host as its title, which no program set."""
    command = program(tmp_path / "untitled.py", """
        import os, time
        os.write(1, b"ready")
        time.sleep(600)
    """)  # fmt: skip
    session = new(keeper, tmp_path, command)
    eventually(lambda: "ready" in tmux(keeper, "capture-pane", "-p", "-t", session.key))
    assert tmux(keeper, "display-message", "-p", "-t", session.key, "#{pane_title}").strip()
    assert first_screen(keeper, session).data.startswith(b"\x1b]2;\x07")


def test_the_first_screen_says_the_history_limit_of_the_pane(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """As tmux has it: `terminals.history_limit` as the pane was made; before tmux 3.7, it keeps
    that one, and from 3.7 it takes another `history-limit` set later."""
    other = keeper_like(keeper, history_limit=1234)
    session = new(other, tmp_path, None)

    async def scenario() -> Screen:
        async with keeper.stream(session, SIZE) as stream:
            async for event in stream.events():
                assert isinstance(event, Screen)
                return event
        raise AssertionError

    assert run(scenario()).history_limit == 1234
    tmux(keeper, "set-option", "-g", "history-limit", "50")
    keeper.check()
    assert keeper.version is not None
    limit = tmux(keeper, "display-message", "-p", "-t", session.key, "#{history_limit}")
    assert int(limit) == (50 if keeper.version >= (3, 7) else 1234)
    assert run(scenario()).history_limit == int(limit)


# Keys.

LOGGER = """
    import os, sys, tty
    tty.setraw(0)
    with open(sys.argv[1], "a", buffering=1, encoding="utf-8") as log:
        log.write("ready\\n")
        while data := os.read(0, 65536):
            log.write(data.hex() + "\\n")
"""


def received(log: Path) -> bytes:
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return bytes.fromhex("".join(lines[1:]))


@pytest.fixture
def logger(keeper: TmuxKeeper, tmp_path: Path) -> tuple[Session, Path]:
    """A Terminal whose program logs what it reads, raw."""
    log = tmp_path / "keys.log"
    session = new(keeper, tmp_path, [*program(tmp_path / "logger.py", LOGGER), str(log)])
    eventually(lambda: log.exists() and "ready" in log.read_text(encoding="utf-8"))
    return session, log


KEYS = (
    # Enter, Alt+Enter, Backspace with Ctrl and Alt, Tab, Shift+Tab, Esc, Ctrl+C, +Space, +W, Alt+X
    b"a\r\x1b\r\x7f\x08\x1b\x7f\t\x1b[Z\x1b\x03\x00\x17\x1bx"
    b"\x1b[H\x1b[F\x1bOH\x1bOF\x1b[A\x1bOA\x1b[1;5D\x1b[3~\x1b[5~\x1bOP\x1b[15;2~\x1b[24~"
    + "äöü€😀".encode()
    + b"\x1b[<0;10;5M\x1b[<0;10;5m\x1b[I\x1b[200~pasted\nlines\x1b[201~\x1b[13;2u\xff"
)


def test_keys_reach_the_program_as_they_are(
    keeper: TmuxKeeper, logger: tuple[Session, Path]
) -> None:
    session, log = logger

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            await stream.keys(KEYS)
            await asyncio.to_thread(eventually, lambda: received(log) == KEYS)

    run(scenario())


def test_a_long_paste_reaches_the_program_whole(
    keeper: TmuxKeeper, logger: tuple[Session, Path]
) -> None:
    """Past about 8000 bytes, one `send-keys` sends nothing: the stream sends them in parts."""
    session, log = logger
    paste = bytes(range(256)) * 200

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            await stream.keys(paste)
            await asyncio.to_thread(eventually, lambda: len(received(log)) >= len(paste))

    run(scenario())
    assert received(log) == paste


@settings(
    max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(keys=st.binary(min_size=1, max_size=600))
def test_any_bytes_reach_the_program_as_they_are(
    keeper: TmuxKeeper, logger: tuple[Session, Path], keys: bytes
) -> None:
    session, log = logger
    before = received(log)

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            await stream.keys(keys)
            await asyncio.to_thread(
                eventually, lambda: len(received(log)) >= len(before) + len(keys)
            )

    run(scenario())
    assert received(log) == before + keys


# Sizes.


def test_the_pane_takes_the_size_of_the_stream(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> Screen:
        async with keeper.stream(session, (100, 30)) as stream:
            async for event in stream.events():
                assert isinstance(event, Screen)
                return event
        raise AssertionError

    screen = run(scenario())
    assert (screen.columns, screen.rows) == (100, 30)


def test_a_repaint_after_a_resize_has_the_new_size(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            await collect(stream, lambda _: True)
            stream.resize(100, 30)
            stream.repaint()
            return await for_a_while(stream, 1.0)

    events = run(scenario())
    screens = [event for event in events if isinstance(event, Screen)]
    assert [(screen.columns, screen.rows) for screen in screens] == [(100, 30)]
    after = events[events.index(screens[0]) :]
    assert not any(isinstance(event, Resized) for event in after)


def test_another_client_used_last_resizes_the_pane(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As the CLI attached in a terminal of 120x40, once it types: the stream says so."""
    session = new(keeper, tmp_path, ["sh"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            pid, fd = pty.fork()
            if pid == 0:  # the child: the CLI attached in a terminal
                env = {**os.environ, "TERM": "xterm-256color"}
                os.execvpe(keeper.binary, keeper.attach_command(session), env)  # noqa: S606
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                signal_own(pid, signal.SIGWINCH)
                await asyncio.sleep(0.5)
                os.write(fd, b" ")
                return await collect(stream, lambda found: isinstance(found[-1], Resized))
            finally:
                signal_own(pid, signal.SIGKILL)
                await asyncio.to_thread(os.waitpid, pid, 0)
                os.close(fd)

    events = run(scenario())
    assert events[-1] == Resized(120, 39)  # a row for the status bar of tmux


# Ends.


def test_a_command_that_ends_says_how(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sh", "-c", "sleep 1; exit 3"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            return await collect(stream, lambda found: isinstance(found[-1], Ended))

    ended = run(scenario())[-1]
    assert isinstance(ended, Ended)
    assert ended.ending.exit_status == 3


def test_a_program_a_signal_ended_says_so(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            assert session.pid is not None
            signal_own(session.pid, signal.SIGTERM)
            return await collect(stream, lambda found: isinstance(found[-1], Ended))

    ended = run(scenario())[-1]
    assert isinstance(ended, Ended)
    assert ended.ending.exit_status is None
    assert ended.ending.exit_signal in (signal.SIGTERM, None)  # tmux 3.2a does not name it


def test_an_ended_terminal_says_so_after_its_screen(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sh", "-c", "echo bye; exit 4"])
    eventually(lambda: keeper.session("t").ending)

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            return await collect(stream, lambda found: len(found) == 2)

    screen, ended = run(scenario())
    assert isinstance(screen, Screen)
    assert b"bye" in screen.data
    assert isinstance(ended, Ended)
    assert ended.ending.exit_status == 4


def test_ctrl_d_closes_an_ended_terminal_as_attached_from_the_cli(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Control mode runs no key bindings, so the stream does what ours binds to Ctrl+D."""
    session = new(keeper, tmp_path, ["sh", "-c", "exit 3"])
    eventually(lambda: keeper.session("t").ending)

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            events = await collect(stream, lambda found: isinstance(found[-1], Ended))
            await stream.keys(tmux_stream.CTRL_D)
            return events + [event async for event in stream.events()]

    events = run(scenario())
    assert [type(event) for event in events] == [Screen, Ended]
    assert not keeper.sessions()


def test_ctrl_d_reaches_a_running_program_and_the_stream_goes_on(
    keeper: TmuxKeeper, logger: tuple[Session, Path]
) -> None:
    """tmux answers the command that tells a dead pane apart in two blocks, which the stream
    takes in order: a Screen asked for after it still comes."""
    session, log = logger

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            await collect(stream, lambda found: isinstance(found[-1], Screen))
            await stream.keys(tmux_stream.CTRL_D)
            await stream.keys(b"x")
            stream.repaint()
            return await collect(stream, lambda found: isinstance(found[-1], Screen))

    assert isinstance(run(scenario())[-1], Screen)
    assert received(log) == b"\x04x"
    assert keeper.session("t").ending is None


def test_the_events_end_once_the_shell_exits(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, None)

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            await stream.keys(b"exit\r")
            return [event async for event in stream.events()]

    events = run(scenario())
    assert isinstance(events[0], Screen)
    assert not keeper.sessions()


@pytest.mark.parametrize("how", ["session", "server"])
def test_the_events_end_once_the_terminal_or_tmux_is_gone(
    keeper: TmuxKeeper, tmp_path: Path, how: str
) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])
    new(keeper, tmp_path, ["sleep", "600"], name="other")  # tmux does not switch to it

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            if how == "session":
                keeper.kill(keeper.session("t"))
            else:
                tmux(keeper, "kill-server")
            return [event async for event in stream.events()]

    events = run(scenario())
    assert [type(event) for event in events] == [Screen]


def test_a_terminal_gone_cannot_be_streamed(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])
    new(keeper, tmp_path, ["sleep", "600"], name="other")
    keeper.kill(keeper.session("t"))

    async def scenario() -> None:
        async with keeper.stream(session, SIZE):
            pass

    with pytest.raises(NoSuchSessionError):
        run(scenario())
    assert not tmux(keeper, "list-clients")


def test_another_pane_ending_leaves_the_stream_on(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """A pane split off by hand, active and ended: the stream says nothing; then its own."""
    session = new(keeper, tmp_path, ["sleep", "600"])
    shown_pane = tmux(keeper, "display-message", "-p", "-t", session.key, "#{pane_pid}")

    # The process of the pane execs a shell, then the program, and reads as of no test while it
    # does (its environment is empty): so the program says it started, after its last exec.
    started = tmp_path / "started"
    command = program(tmp_path / "split.py", """
        import pathlib, sys, time
        pathlib.Path(sys.argv[1]).touch()
        time.sleep(600)
    """)  # fmt: skip
    split = ["split-window", "-t", session.key, "-P", "-F", "#{pane_pid}"]

    async def scenario() -> tuple[list[Event], list[Event]]:
        async with keeper.stream(session, SIZE) as stream:
            pid = int(tmux(keeper, *split, shlex.join([*command, str(started)])))
            eventually(started.exists)
            signal_own(pid, signal.SIGTERM)
            others = await for_a_while(stream, 2.5)  # tmux checks once a second
            signal_own(int(shown_pane), signal.SIGTERM)
            return others, await collect(stream, lambda found: isinstance(found[-1], Ended))

    others, own = run(scenario())
    assert not any(isinstance(event, Ended) for event in others)
    ended = own[-1]
    assert isinstance(ended, Ended)
    assert ended.ending.exit_status is None
    assert ended.ending.exit_signal in (signal.SIGTERM, None)  # tmux 3.2a does not name it


def test_the_events_end_once_the_pane_shown_is_killed(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """By hand, beside another split off, so the session lives: a new stream finds that."""
    session = new(keeper, tmp_path, ["sleep", "600"])
    pane = tmux(keeper, "display-message", "-p", "-t", session.key, "#{pane_id}").strip()

    async def scenario() -> tuple[list[Event], bool]:
        async with keeper.stream(session, SIZE) as stream:
            tmux(keeper, "split-window", "-d", "-t", session.key, "sleep 600")
            tmux(keeper, "kill-pane", "-t", pane)
            events = [event async for event in stream.events()]
            await stream.keys(b"x")
            stream.repaint()
        return events, detached(stream)

    events, gone = run(scenario())
    assert isinstance(events[0], Screen)
    assert gone


def test_a_failure_reading_tmux_ends_the_events_and_detaches(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])
    real, calls = tmux_stream.screen_of, list[int]()

    def failing(*args: Any) -> Screen:  # noqa: ANN401
        calls.append(1)
        if len(calls) > 1:
            raise ValueError("a state the stream cannot read")
        return real(*args)

    monkeypatch.setattr(tmux_stream, "screen_of", failing)

    async def scenario() -> tuple[list[Event], float, bool]:
        async with keeper.stream(session, SIZE) as stream:
            stream.repaint()
            events = [event async for event in stream.events()]
            start = asyncio.get_running_loop().time()
            await stream.close()
            return events, asyncio.get_running_loop().time() - start, detached(stream)

    events, closing, gone = run(scenario())
    assert [type(event) for event in events] == [Screen]
    assert closing < tmux_stream.CLOSE_TIMEOUT
    assert gone
    assert keeper.session("t").attached == 0


def test_a_stream_takes_calls_once_ended_and_while_closing(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    session = new(keeper, tmp_path, None)

    async def calls(stream: Stream) -> None:
        await stream.keys(b"x")
        stream.resize(90, 20)
        stream.colours("#d0d0d0", "#1e2024")
        stream.repaint()

    async def scenario() -> bool:
        async with keeper.stream(session, SIZE) as stream:
            await stream.keys(b"exit\r")
            assert [event async for event in stream.events()]
            await calls(stream)
        await calls(stream)
        await stream.close()
        return detached(stream)

    assert run(scenario())

    other = new(keeper, tmp_path, ["sleep", "600"], name="other")

    async def closing() -> bool:
        async with keeper.stream(other, SIZE) as stream:
            task = asyncio.create_task(stream.close())
            await asyncio.sleep(0)
            await calls(stream)
            await task
        return detached(stream)

    assert run(closing())


def test_closing_detaches_and_leaves_the_terminal_running(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> int:
        async with keeper.stream(session, SIZE):
            return keeper.session("t").attached

    assert run(scenario()) == 1
    assert keeper.session("t").attached == 0
    assert keeper.session("t").ending is None


def unread(process: asyncio.subprocess.Process) -> bool:
    """Whether the client of tmux reads its input no more: it was reaped, or no reader of its
    input is left, which asyncio sees, and closes it then.

    The client hands a copy of its input to the server (`MSG_IDENTIFY_STDIN` in client.c), which
    closes it once the client went, and closes its own only as it exits: both may close before
    the client shows as exited, as Linux closes the files of a process first (`exit_files`
    before `exit_notify` in `do_exit`).
    """
    stdin = process.stdin
    return process.returncode is not None or (stdin is not None and stdin.is_closing())


def test_closing_while_output_flows_detaches_before_the_input_ends(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of its input while output is queued for a client in control mode can make the
    tmux server exit (tmux issue 5905): a stream asks its client to detach, and closes the
    input only once the client ended, so the server and the Terminal run on."""
    session = new(keeper, tmp_path, ["yes"])
    real = asyncio.create_subprocess_exec
    sent: list[tuple[str, bytes | None, bool]] = []  # what, whether it reached no one already

    async def spied(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:  # noqa: ANN401
        process = await real(*args, **kwargs)
        stdin = process.stdin
        if kwargs.get("stdin") == asyncio.subprocess.PIPE and stdin:  # the client
            write, close = stdin.write, stdin.close

            def written(data: bytes) -> None:
                sent.append(("write", data, unread(process)))
                write(data)

            def closed() -> None:
                sent.append(("close", None, unread(process)))
                close()

            monkeypatch.setattr(stdin, "write", written)
            monkeypatch.setattr(stdin, "close", closed)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spied)

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            await collect(stream, lambda found: len(output(found)) > 10_000)

    run(scenario())
    writes = [data for what, data, _ in sent if what == "write"]
    closes = [i for i, (what, _, _) in enumerate(sent) if what == "close"]
    assert writes.count(b"detach-client\n") == 1
    assert b"\n" not in writes  # an empty line ends it as well
    assert closes
    assert sent.index(("write", b"detach-client\n", False)) < closes[0]
    assert all(sent[i][2] for i in closes)  # once the client could read no more
    assert keeper.session("t").attached == 0
    assert keeper.session("t").ending is None


def test_the_events_end_once_closed_elsewhere(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As when a WebSocket closes: one task reads the events, another closes the stream."""
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            reading = asyncio.create_task(collect(stream, lambda _: False))
            await asyncio.sleep(0.3)
            await stream.close()
            events = await reading
            assert [event async for event in stream.events()] == []  # ended, at once
            return events

    assert [type(event) for event in run(scenario())] == [Screen]
    assert keeper.session("t").attached == 0


@pytest.mark.parametrize("after", [0.0, 0.01, 0.05])
def test_a_cancelled_close_still_detaches(keeper: TmuxKeeper, tmp_path: Path, after: float) -> None:
    """Cancelled at once, while the client ends, or while the style is unset (before 3.5)."""
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> bool:
        stream = await keeper.stream(session, SIZE).__aenter__()
        stream.colours("#d0d0d0", "#1e2024")
        closing = asyncio.create_task(stream.close())
        await asyncio.sleep(after)
        closing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await closing
        await stream.close()  # waits for the end it began: no process or pipe stays
        return detached(stream)

    assert run(scenario())
    assert keeper.session("t").attached == 0


def silent_stream(
    tmp_path: Path, *, ignoring_sigterm: bool = False, history_limit: int = 0
) -> tmux_stream.TmuxStream:
    """A stream whose client never answers; its process ID is in `tmp_path / "pid"` once it runs.

    Of a pane that keeps `history` lines.
    """
    session = Session(
        key="$0",
        terminal_id=uuid.uuid4(),
        id_text="",
        name="silent",
        directory=tmp_path,
        current_directory=None,
        program="",
        pid=None,
        attached=0,
        created_at=datetime.now(UTC),
        active_at=datetime.now(UTC),
        panes=1,
        history_limit=history_limit,
    )
    command = silent_client(tmp_path / "pid", ignoring_sigterm=ignoring_sigterm)
    return tmux_stream.TmuxStream(command, (3, 4), session, SIZE)


#: A client of tmux in control mode that writes the lines it reads to the file `$LOG`, and `EOF`
#: there at the end of its input; it leaves on `detach-client`, as tmux does, and answers nothing
#: else. It begins a reply at once, so that there is output to read.
LEAVING = (
    'echo "%begin 0 0 0"; while IFS= read -r line; do echo "$line" >> "$LOG";'
    ' if [ "$line" = detach-client ]; then echo %exit; exit 0; fi; done; echo EOF >> "$LOG"'
)


def leaving_stream(log: Path) -> tmux_stream.TmuxStream:
    """A stream of a client that leaves on `detach-client` (`LEAVING`), logging to `log`."""
    stream = silent_stream(log.parent)
    stream.command = ["env", f"LOG={log}", "sh", "-c", LEAVING]
    return stream


def test_closing_detaches_the_client_before_its_input_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the input of a client while its output is queued can make tmux up to 3.8 exit
    (tmux issue 5905): closing asks the client to detach, and closes its input only after."""
    monkeypatch.setattr(tmux_stream, "FIRST_TIMEOUT", 0.5)
    log = tmp_path / "log"
    stream = leaving_stream(log)

    async def scenario() -> None:
        with pytest.raises(KeeperError):
            await stream.__aenter__()  # gives up on the first Screen, and closes

    run(scenario())
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[-1] == "detach-client"
    assert "EOF" not in lines
    assert stream.detached


def test_a_failure_reading_detaches_the_client_before_its_input_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As closing does, without waiting for a close."""

    def failing(*_: object) -> None:
        raise ValueError("output the stream cannot read")

    monkeypatch.setattr(tmux_stream.TmuxStream, "_take", failing)
    log = tmp_path / "log"
    stream = leaving_stream(log)

    async def scenario() -> None:
        with pytest.raises(NoSuchSessionError, match=r"^cannot read terminal silent$"):
            await stream.__aenter__()

    run(scenario())
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "detach-client" in lines
    assert "EOF" not in lines
    assert stream.detached


@pytest.mark.parametrize("ignoring_sigterm", [False, True], ids=["plain", "ignoring SIGTERM"])
def test_a_client_that_never_shows_the_first_screen_is_given_up_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignoring_sigterm: bool,  # noqa: FBT001
) -> None:
    """After `FIRST_TIMEOUT`, for a pane without history, and ended within `CLOSE_TIMEOUT` of
    each of `detach-client`, SIGTERM and SIGKILL, which it cannot ignore; so nothing of it
    stays."""
    monkeypatch.setattr(tmux_stream, "FIRST_TIMEOUT", 0.5)
    monkeypatch.setattr(tmux_stream, "CLOSE_TIMEOUT", 0.3)
    stream = silent_stream(tmp_path, ignoring_sigterm=ignoring_sigterm)

    async def scenario() -> float:
        start = asyncio.get_running_loop().time()
        with pytest.raises(KeeperError, match=r"^tmux did not show terminal silent within 0.5 s$"):
            await stream.__aenter__()
        return asyncio.get_running_loop().time() - start

    took = run(scenario())
    assert took < 0.5 + 3 * 0.3 + 1.0
    assert stream.detached
    assert not running(tmp_path / "pid")


def test_the_first_screen_may_take_longer_for_a_longer_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`FIRST_PER_LINE` for each line of the history limit of the pane, beyond `FIRST_TIMEOUT`."""
    assert tmux_stream.first_timeout(0) == tmux_stream.FIRST_TIMEOUT
    assert tmux_stream.first_timeout(1_000_000) == pytest.approx(110.0)
    monkeypatch.setattr(tmux_stream, "FIRST_TIMEOUT", 0.5)
    monkeypatch.setattr(tmux_stream, "CLOSE_TIMEOUT", 0.3)
    stream = silent_stream(tmp_path, history_limit=5000)

    async def scenario() -> float:
        start = asyncio.get_running_loop().time()
        with pytest.raises(KeeperError, match=r"^tmux did not show terminal silent within 1 s$"):
            await stream.__aenter__()
        return asyncio.get_running_loop().time() - start

    assert run(scenario()) >= 1.0


def test_a_client_that_leaves_before_the_first_screen_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while it waits, e.g. as its WebSocket closed: it ends the client first."""
    monkeypatch.setattr(tmux_stream, "CLOSE_TIMEOUT", 0.3)
    stream = silent_stream(tmp_path)

    async def scenario() -> None:
        entering = asyncio.create_task(stream.__aenter__())
        await asyncio.to_thread(eventually, (tmp_path / "pid").exists)
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entering

    run(scenario())
    assert stream.detached
    assert not running(tmp_path / "pid")


def test_a_command_of_tmux_cancelled_leaves_nothing(tmp_path: Path, reaped: Reaped) -> None:
    """E.g. `list-clients`, as the event loop ends while a close unsets the style of the pane
    (before 3.5): it ends the command first."""
    stream = silent_stream(tmp_path)  # its command stands in for tmux

    async def scenario() -> None:
        command = asyncio.create_task(stream._tmux("list-clients"))  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        await asyncio.to_thread(eventually, (tmp_path / "pid").exists)
        reaped.append(int((tmp_path / "pid").read_text(encoding="utf-8")))
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command

    run(scenario())
    assert not running(tmp_path / "pid")


#: A command that stands in for tmux: it writes its process ID to the file `argv[1]`; once the
#: file `argv[2]` exists, it writes more output than a StreamReader takes before it pauses
#: reading (twice its limit of 64 KiB), into a pipe made large enough to hold it, and then the
#: file `argv[3]`; it then exits, or, with `argv[4]` "sleep", sleeps.
FLOODING = """
import fcntl, os, pathlib, sys, time
fcntl.fcntl(1, fcntl.F_SETPIPE_SZ, 512 * 1024)
pid, go, written = map(pathlib.Path, sys.argv[1:4])
pid.write_text(str(os.getpid()), encoding="utf-8")
while not go.exists():
    time.sleep(0.01)
os.write(1, b"x" * 384 * 1024)
written.touch()
if sys.argv[4] == "sleep":
    time.sleep(600)
"""


@pytest.mark.parametrize("then", ["sleep", "exit"])
def test_a_command_of_tmux_cancelled_while_its_output_waits_leaves_nothing(
    tmp_path: Path, reaped: Reaped, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """As the reading of its output paused, its output is read to the end, also of one that
    ended: asyncio sees it ended only then, and closes its pipe."""
    stream = silent_stream(tmp_path)
    pid, go, written = tmp_path / "pid", tmp_path / "go", tmp_path / "written"
    stream.command = [sys.executable, "-c", FLOODING, str(pid), str(go), str(written), then]
    started: list[asyncio.subprocess.Process] = []
    create = asyncio.create_subprocess_exec

    async def recorded(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:  # noqa: ANN401 - as create_subprocess_exec
        started.append(await create(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recorded)

    async def scenario() -> None:
        command = asyncio.create_task(stream._tmux("list-clients"))  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        await asyncio.to_thread(eventually, pid.exists)
        reaped.append(int(pid.read_text(encoding="utf-8")))
        go.touch()
        # The event loop held, so that it reads none of the output before the cancel.
        eventually(written.exists)
        if then == "exit":
            eventually(lambda: process_state(int(pid.read_text(encoding="utf-8"))) in {"Z", ""})
        command.cancel()
        await asyncio.wait([command], timeout=10.0)
        assert command.done(), "the command still waits for the end of its output"
        assert command.cancelled()
        (process,) = started
        assert process.stdout is not None
        assert process.stdout.at_eof(), "its output was not read to the end"

    run(scenario())
    assert not running(pid)


def test_a_client_killed_leaves_the_terminal_running(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As closing does, where the client ignores `detach-client` and SIGTERM: a client of
    tmux that ends detaches, whatever ends it."""
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> None:
        async with keeper.stream(session, SIZE):
            pid = int(tmux(keeper, "list-clients", "-t", "=t", "-F", "#{client_pid}"))
            signal_own(pid, signal.SIGKILL)
            eventually(lambda: keeper.session("t").attached == 0)

    run(scenario())
    assert keeper.session("t").ending is None


def test_closing_twice_at_once_both_wait_for_the_end(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As when the end of the events and the WebSocket both close the stream."""
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> list[bool]:
        stream = await keeper.stream(session, SIZE).__aenter__()

        async def closed() -> bool:
            await stream.close()
            return detached(stream)

        return list(await asyncio.gather(closed(), closed()))

    assert run(scenario()) == [True, True]


def test_two_streams_show_one_terminal(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As two Views: both get its output; one closed, the other goes on."""
    session = new(keeper, tmp_path, None)

    async def scenario() -> tuple[list[Event], list[Event], list[Event]]:
        def said(word: bytes) -> Callable[[list[Event]], bool]:
            return lambda found: word in output(found)

        async with keeper.stream(session, SIZE) as first:
            async with keeper.stream(session, SIZE) as second:
                await first.keys(b"echo o''ne\r")
                both = await collect(first, said(b"one")), await collect(second, said(b"one"))
            second_gone = [event async for event in second.events()]
            await first.keys(b"echo t''wo\r")
            return both[0] + both[1], second_gone, await collect(first, said(b"two"))

    both, second_gone, after = run(scenario())
    assert sum(isinstance(event, Screen) for event in both) == 2
    assert second_gone == []
    assert b"two" in output(after)


# Flow control.


def test_a_stream_not_read_discards_output_says_so_and_repaints(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream reads tmux at once whatever its reader does: the program runs on, and past
    `QUEUE_LIMIT` the stream discards output, says so, and once asked gives a Screen, then output
    again, which together show the pane."""
    monkeypatch.setattr(tmux_stream, "QUEUE_LIMIT", 64 * 1024)
    go, stop = tmp_path / "go", tmp_path / "stop"
    ticking = f"while [ ! -e {stop} ]; do echo tick; sleep 0.1; done"
    done = "printf '\\033]0;done\\007'; exec sleep 600"
    script = f"while [ ! -e {go} ]; do sleep 0.05; done; seq 1 300000; {ticking}; {done}"
    session = new(keeper, tmp_path, ["sh", "-c", script])

    async def scenario() -> tuple[list[Event], list[Event]]:
        async with keeper.stream(session, SIZE) as stream:
            await asyncio.to_thread(go.touch)

            def written() -> bool:  # all, while the stream is not read
                return "tick" in tmux(keeper, "capture-pane", "-p", "-t", session.key)

            await asyncio.to_thread(eventually, written)
            events = await collect(stream, lambda found: isinstance(found[-1], Discarded))
            stream.repaint()
            repainted = await collect(stream, lambda found: isinstance(found[-1], Screen))
            after = await collect(stream, lambda found: b"tick" in output(found))
            await asyncio.to_thread(stop.touch)
            after += await collect(stream, lambda found: b"\x1b]0;done\x07" in output(found))
            return events + repainted, after

    before, after = run(scenario())
    kinds = [type(event) for event in before]
    assert kinds[0] is Screen
    assert Discarded in kinds
    screen = before[-1]
    assert isinstance(screen, Screen)
    assert b"300000" in screen.data
    every = b"\r\n".join(str(n).encode() for n in range(1, 300001))
    assert len(output(before + after)) < len(every)
    assert_same(keeper, replayed(keeper, tmp_path, screen.data + output(after), SIZE), session.key)


def test_keys_reach_the_pane_shown_also_once_another_is_active(
    keeper: TmuxKeeper, logger: tuple[Session, Path]
) -> None:
    """A pane split off by hand, e.g. from the CLI, becomes the active one; the stream stays
    on the first."""
    session, log = logger

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            tmux(keeper, "split-window", "-t", session.key, "sleep", "600")
            await stream.keys(b"still here")
            await asyncio.to_thread(eventually, lambda: received(log) == b"still here")

    run(scenario())


def test_a_style_left_on_the_pane_goes_once_a_stream_closes(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Before tmux 3.5, as left by a Daemon killed while it showed the pane: any stream closing,
    also one that gave no colours, unsets it, unless another shows the pane."""
    session = new(keeper, tmp_path, ["sleep", "600"])
    keeper.check()
    assert keeper.version is not None
    if keeper.version >= tmux_stream.REPORTS:
        pytest.skip("since tmux 3.5, the colours are those of the client, never the pane")
    tmux(keeper, "set-option", "-p", "-t", session.key, "window-style", "bg=#1e2024")

    def style() -> str:
        return tmux(keeper, "show-options", "-p", "-v", "-t", session.key, "window-style")

    async def scenario() -> None:
        async with keeper.stream(session, SIZE):
            async with keeper.stream(session, SIZE):
                pass
            assert "1e2024" in style()  # the first shows the pane still
        assert "1e2024" not in style()
        tmux(keeper, "set-option", "-p", "-t", session.key, "window-style", "bg=#1e2024")
        streams = [await keeper.stream(session, SIZE).__aenter__() for _ in range(2)]
        await asyncio.gather(*(stream.close() for stream in streams))  # each sees the other
        assert "1e2024" not in style()

    run(scenario())


# Colours.

ASKER = """
    import os, select, sys, termios, tty
    tty.setraw(0)
    os.write(1, b"ready")
    while os.read(0, 1) != b"\\r":
        pass
    os.write(1, b"\\x1b]11;?\\x1b\\\\")
    got = b""
    while select.select([0], [], [], 1)[0]:
        got += os.read(0, 1024)
    open(sys.argv[1], "wb").write(got)
    import time; time.sleep(600)
"""


def test_programs_get_the_colours_given(keeper: TmuxKeeper, tmp_path: Path) -> None:
    answer = tmp_path / "answer"
    session = new(keeper, tmp_path, [*program(tmp_path / "asker.py", ASKER), str(answer)])

    async def scenario() -> str:
        async with keeper.stream(session, SIZE) as stream:
            stream.colours("#d0d0d0", "#1e2024")
            await asyncio.sleep(0.3)
            await stream.keys(b"\r")
            await asyncio.to_thread(eventually, answer.exists)
            return tmux(keeper, "show-options", "-p", "-v", "-t", session.key, "window-style")

    style = run(scenario())
    assert re.search(rb"\x1b\]11;rgb:1e(1e)?/20(20)?/24(24)?", answer.read_bytes())
    assert keeper.version is not None
    if keeper.version < tmux_stream.REPORTS:  # by the style of the pane, until the last detaches
        assert "bg=#1e2024" in style
        after = tmux(keeper, "show-options", "-p", "-v", "-t", session.key, "window-style")
        assert "1e2024" not in after
    else:
        assert "1e2024" not in style
