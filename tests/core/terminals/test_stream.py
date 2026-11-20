"""The stream of a Terminal through tmux control mode, with real tmux (each version, by
scripts/test_tmux_versions.sh): first screens, keys, sizes, ends, pauses and colours."""

import asyncio
import contextlib
import fcntl
import os
import pty
import re
import signal
import struct
import subprocess
import sys
import termios
import textwrap
import uuid
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hephaistos.core.terminals import tmux_stream
from hephaistos.core.terminals.keeper import (
    Dropped,
    Ended,
    Event,
    NoSuchSessionError,
    Output,
    Resized,
    Screen,
    Session,
    Stream,
)
from hephaistos.core.terminals.tmux import TmuxKeeper
from support import eventually

pytestmark = pytest.mark.tmux

SIZE = (80, 24)
TIMEOUT = 30.0


def tmux(keeper: TmuxKeeper, *args: str) -> str:
    """Runs tmux on the socket of `keeper`; returns its output."""
    command = [keeper.binary, "-u", "-L", keeper.socket, *args]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"tmux {args[0]} failed: {result.stderr}"
    return result.stdout


def program(path: Path, code: str) -> list[str]:
    """A Python program at `path`, as the command of a Terminal."""
    path.write_text(textwrap.dedent(code))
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


# The first screen.

SGR = re.compile(r"\x1b\[([0-9;:]*)m")


Cells = list[list[tuple[str, tuple[tuple[str, object], ...]]]]


def cells(capture: str) -> Cells:
    """A capture with `-e -N` as rows of (character, attributes), the state carried across rows,
    without plain spaces at their ends: two captures of what looks the same compare equal,
    however tmux placed the codes, while spaces that carry a background count."""
    state: dict[str, object] = {}
    rows: Cells = []
    for line in capture.split("\n"):
        row: list[tuple[str, tuple[tuple[str, object], ...]]] = []
        pos = 0
        for match in [*SGR.finditer(line), None]:
            end = match.start() if match else len(line)
            row.extend((ch, tuple(sorted(state.items()))) for ch in line[pos:end])
            if match is None:
                break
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
        elif code == 0:
            state.clear()
        else:
            state[str(code)] = True
        i += 1


def shown(keeper: TmuxKeeper, target: str) -> tuple[Cells, str]:
    """The cells of a pane, its history too, and its cursor."""
    screen = tmux(keeper, "capture-pane", "-p", "-e", "-N", "-S", "-", "-t", target)
    cursor = tmux(keeper, "display-message", "-p", "-t", target, "#{cursor_x},#{cursor_y}")
    return cells(screen), cursor.strip()


def assert_same(keeper: TmuxKeeper, replay: str, pane: str) -> None:
    """Fails naming the first row where the screens of two panes differ, history included.

    But for the colours the program set just before the capture, which `Screen` loses: on at
    most two rows, the text written after the capture in them may show without them.
    """
    (got, got_cursor), (want, want_cursor) = shown(keeper, replay), shown(keeper, pane)
    lost = 0
    for row in range(max(len(got), len(want))):
        mine, theirs = (got[row : row + 1] or [[]])[0], (want[row : row + 1] or [[]])[0]
        if mine == theirs:
            continue
        uncoloured = [ch for ch, _ in mine] == [ch for ch, _ in theirs] and all(
            a == b or not a for (_, a), (_, b) in zip(mine, theirs, strict=True)
        )
        lost += 1
        if not uncoloured or lost > 2:
            captures = [
                tmux(keeper, "capture-pane", "-p", "-e", "-N", "-S", "-", "-t", t)
                for t in (replay, pane)
            ]
            around = [capture.split("\n")[max(0, row - 2) : row + 1] for capture in captures]
            pytest.fail(f"row {row} differs:\n replayed {around[0]!r}\n pane     {around[1]!r}")
    assert got_cursor == want_cursor


def replayed(keeper: TmuxKeeper, tmp_path: Path, data: bytes, size: tuple[int, int]) -> str:
    """A fresh pane of `size` that got `data` as it is: tmux as the terminal. Its target."""
    replay = tmp_path / "replay.bin"
    replay.write_bytes(data)
    done = tmp_path / "replayed"
    script = f"sleep 0.3; stty -opost; cat {replay}; touch {done}; exec sleep 600"
    columns, rows = map(str, size)
    tmux(keeper, "new-session", "-d", "-s", "replay", "-x", columns, "-y", rows, "sh", "-c", script)
    # tmux 3.2a starts a detached session at its default size, whatever -x and -y say.
    tmux(keeper, "resize-window", "-t", "=replay:", "-x", columns, "-y", rows)
    eventually(done.exists)
    return "=replay:"


#: A program that writes until the file `stop` appears, then a title, `done`, after its last step.
WRITERS = {
    "history": """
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
    "pending": """
        import os, sys, time
        os.write(1, b"before \\x1b[3")  # a sequence the program has not finished
        while not os.path.exists(sys.argv[1]):
            time.sleep(0.01)
        os.write(1, b"1mred\\x1b[0m after\\x1b]0;done\\x07")
        time.sleep(600)
    """,
}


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

    async def scenario() -> list[Event]:
        await asyncio.sleep(0.3)
        async with keeper.stream(session, SIZE) as stream:
            stop.touch()
            return await collect(stream, lambda found: b"\x1b]0;done\x07" in output(found))

    events = run(scenario())
    first = events[0]
    assert isinstance(first, Screen)
    assert (first.columns, first.rows) == SIZE
    target = replayed(keeper, tmp_path, first.data + output(events), SIZE)
    assert_same(keeper, target, session.key)


def test_the_first_screen_holds_the_history(keeper: TmuxKeeper, tmp_path: Path) -> None:
    command = program(tmp_path / "lines.py", """
        import time
        for i in range(500):
            print(f"line {i}")
        time.sleep(600)
    """)  # fmt: skip
    session = new(keeper, tmp_path, command)
    eventually(lambda: "line 499" in tmux(keeper, "capture-pane", "-p", "-t", session.key))

    async def scenario() -> Screen:
        async with keeper.stream(session, SIZE) as stream:
            async for event in stream.events():
                assert isinstance(event, Screen)
                return event
        raise AssertionError

    data = run(scenario()).data
    assert re.search(rb"line 0 *\x1b\[0m\r\n", data)  # tmux 3.2a pads it with spaces
    assert data.count(b"\r\n") >= 499


# Keys.

LOGGER = """
    import os, sys, tty
    tty.setraw(0)
    with open(sys.argv[1], "a", buffering=1) as log:
        log.write("ready\\n")
        while data := os.read(0, 65536):
            log.write(data.hex() + "\\n")
"""


def received(log: Path) -> bytes:
    lines = log.read_text().splitlines() if log.exists() else []
    return bytes.fromhex("".join(lines[1:]))


@pytest.fixture
def logger(keeper: TmuxKeeper, tmp_path: Path) -> tuple[Session, Path]:
    """A Terminal whose program logs what it reads, raw."""
    log = tmp_path / "keys.log"
    session = new(keeper, tmp_path, [*program(tmp_path / "logger.py", LOGGER), str(log)])
    eventually(lambda: log.exists() and "ready" in log.read_text())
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
            stream.keys(KEYS)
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
            stream.keys(paste)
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
            stream.keys(keys)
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
                os.kill(pid, signal.SIGWINCH)
                await asyncio.sleep(0.5)
                os.write(fd, b" ")
                return await collect(stream, lambda found: isinstance(found[-1], Resized))
            finally:
                os.kill(pid, signal.SIGKILL)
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
    assert ended.ending.status == 3


def test_a_program_a_signal_ended_says_so(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            assert session.pid is not None
            os.kill(session.pid, signal.SIGTERM)
            return await collect(stream, lambda found: isinstance(found[-1], Ended))

    ended = run(scenario())[-1]
    assert isinstance(ended, Ended)
    assert ended.ending.status is None
    assert ended.ending.signal in (signal.SIGTERM, None)  # tmux 3.2a does not name it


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
    assert ended.ending.status == 4


def test_the_events_end_once_the_shell_exits(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, None)

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            stream.keys(b"exit\r")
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
                keeper.kill("t")
            else:
                tmux(keeper, "kill-server")
            return [event async for event in stream.events()]

    events = run(scenario())
    assert [type(event) for event in events] == [Screen]


def test_a_terminal_gone_cannot_be_streamed(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])
    new(keeper, tmp_path, ["sleep", "600"], name="other")
    keeper.kill("t")

    async def scenario() -> None:
        async with keeper.stream(session, SIZE):
            pass

    with pytest.raises(NoSuchSessionError):
        run(scenario())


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


def test_a_cancelled_close_still_detaches(keeper: TmuxKeeper, tmp_path: Path) -> None:
    session = new(keeper, tmp_path, ["sleep", "600"])

    async def scenario() -> None:
        stream = await keeper.stream(session, SIZE).__aenter__()
        stream.colours("#d0d0d0", "#1e2024")  # before 3.5, closing then asks tmux first
        closing = asyncio.create_task(stream.close())
        await asyncio.sleep(0)
        closing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await closing
        await stream.close()  # waits for the end it began: no process or pipe stays

    run(scenario())
    assert keeper.session("t").attached == 0


# Flow control.


def test_a_stream_not_read_drops_output_says_so_and_repaints(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream reads tmux at once whatever its reader does: the program runs on, and past
    `HELD` the stream drops output, says so, and once asked gives a Screen, then output again."""
    monkeypatch.setattr(tmux_stream, "HELD", 64 * 1024)
    go = tmp_path / "go"
    ticking = "while :; do echo tick; sleep 0.1; done"
    script = f"while [ ! -e {go} ]; do sleep 0.05; done; seq 1 300000; {ticking}"
    session = new(keeper, tmp_path, ["sh", "-c", script])

    async def scenario() -> list[Event]:
        async with keeper.stream(session, SIZE) as stream:
            go.touch()

            def written() -> bool:  # all, while the stream is not read
                return "tick" in tmux(keeper, "capture-pane", "-p", "-t", session.key)

            await asyncio.to_thread(eventually, written)
            events = await collect(stream, lambda found: isinstance(found[-1], Dropped))
            stream.repaint()
            screen = await collect(stream, lambda found: isinstance(found[-1], Screen))
            after = await collect(stream, lambda found: b"tick" in output(found))
            return events + screen + after

    events = run(scenario())
    kinds = [type(event) for event in events]
    assert kinds[0] is Screen
    dropped = kinds.index(Dropped)
    repainted = events[dropped + kinds[dropped:].index(Screen)]
    assert isinstance(repainted, Screen)
    assert b"300000" in repainted.data
    assert len(output(events)) < len(b"\r\n".join(str(n).encode() for n in range(1, 300001)))


def test_keys_reach_the_pane_shown_also_once_another_is_active(
    keeper: TmuxKeeper, logger: tuple[Session, Path]
) -> None:
    """A pane split off by hand, e.g. from the CLI, becomes the active one; the stream stays
    on the first."""
    session, log = logger

    async def scenario() -> None:
        async with keeper.stream(session, SIZE) as stream:
            tmux(keeper, "split-window", "-t", session.key, "sleep", "600")
            stream.keys(b"still here")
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
        async with keeper.stream(session, SIZE), keeper.stream(session, SIZE):
            pass  # the second closes first, the first shows the pane still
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
            stream.keys(b"\r")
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
