"""The stream of tmux control mode without tmux: parsing, layouts, unescaping, endings."""

import asyncio
import itertools
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hephaistos.core.terminals import tmux_stream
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
from hephaistos.core.terminals.tmux_stream import (
    Backlog,
    Notice,
    PaneOutput,
    PaneState,
    Parser,
    Pending,
    Reply,
    ending,
    layout_size,
    unescape,
)


def escaped(raw: bytes) -> bytes:
    """`raw` as control mode writes output: each byte below 0x20 and the backslash as `\\ooo`."""
    return b"".join(
        b"\\%03o" % byte if byte < 0x20 or byte == 0x5C else bytes([byte]) for byte in raw
    )


@settings(deadline=None)  # the escaping here is slow, more so beside the tests with tmux
@given(st.binary())
def test_unescape_reads_any_output_back(raw: bytes) -> None:
    assert unescape(escaped(raw)) == raw


def test_output_comes_unescaped_with_its_pane() -> None:
    parsed = Parser().feed(b"%output %3 a\\033[31mb\\015\\012\\134\n")
    assert parsed == [PaneOutput(b"%3", b"a\x1b[31mb\r\n\\")]


def test_extended_output_too() -> None:
    parsed = Parser().feed(b"%extended-output %3 120 : x\\012\n")
    assert parsed == [PaneOutput(b"%3", b"x\n")]


def test_replies_are_ours_only_and_in_order() -> None:
    parsed = Parser().feed(
        b"%begin 1700000000 10 0\n%end 1700000000 10 0\n"  # tmux's own, e.g. to the attach
        b"%begin 1700000000 11 1\none\ntwo\n%end 1700000000 11 1\n"
        b"%begin 1700000000 12 1\nno such pane\n%error 1700000000 12 1\n"
    )
    assert parsed == [
        Reply(ok=True, lines=[b"one", b"two"]),
        Reply(ok=False, lines=[b"no such pane"]),
    ]


def test_a_block_ends_only_with_its_own_end() -> None:
    """A program can print a line like `%end …`, which a capture of its screen then holds."""
    parsed = Parser().feed(
        b"%begin 1700000000 11 1\n%end 1700000000 99 1\n%error 1 11 1\n%output %1 x\n"
        b"%end 1700000000 11 1\n"
    )
    assert parsed == [
        Reply(ok=True, lines=[b"%end 1700000000 99 1", b"%error 1 11 1", b"%output %1 x"])
    ]


def test_other_lines_are_notices() -> None:
    parsed = Parser().feed(b"%session-changed $1 a\n%exit\n")
    assert parsed == [Notice(b"%session-changed $1 a"), Notice(b"%exit")]


STREAM = (
    b"%begin 1 5 1\nline\n%end 1 5 1\n%output %0 hello\\015\\012\n"
    b"%layout-change @0 a87d,100x30,0,0,0 a87d,100x30,0,0,0 *\n%exit\n"
)


@given(st.lists(st.integers(0, len(STREAM)), max_size=8))
def test_chunks_parse_as_the_whole(cuts: list[int]) -> None:
    parser = Parser()
    bounds = [0, *sorted(cuts), len(STREAM)]
    parsed = [item for a, b in itertools.pairwise(bounds) for item in parser.feed(STREAM[a:b])]
    assert parsed == Parser().feed(STREAM)


def test_layout_size_of_a_pane() -> None:
    assert layout_size(b"a87d,100x30,0,0,0", b"%0") == (100, 30)
    split = b"b25f,80x24,0,0{40x24,0,0,1,39x24,41,0[39x12,41,0,2,39x11,41,13,3]}"
    assert layout_size(split, b"%1") == (40, 24)
    assert layout_size(split, b"%3") == (39, 11)
    assert layout_size(split, b"%4") is None


def test_ending_of_a_pane() -> None:
    assert ending("0", "", "", "", "") is None  # runs
    assert ending("1", "", "3", "", "") is None  # dead, but not yet kept by our hook
    at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    stamp = str(int(at.timestamp()))
    assert ending("1", "1", "3", "", stamp) == Ending(status=3, signal=None, at=at)
    assert ending("1", "1", "", "15", stamp) == Ending(status=None, signal=15, at=at)
    assert ending("1", "1", "", "", "") == Ending(status=None, signal=None, at=None)  # tmux 3.2a


def known(pane: bytes) -> PaneState:
    """The state as after a first Screen showed `pane` at 80x24."""
    state = PaneState()
    state.pane, state.size = pane, (80, 24)
    return state


def test_a_layout_change_resizes_once() -> None:
    state = known(b"%0")
    line = b"%layout-change @0 a87d,100x30,0,0,0 a87d,100x30,0,0,0 *"
    assert state.notice(line) == [Resized(100, 30)]
    assert state.notice(line) == []
    assert state.notice(b"%layout-change @0 a87d,100x30,0,0,7 x *") == []  # another pane


def test_output_of_other_panes_and_during_a_capture_is_dropped() -> None:
    state = known(b"%0")
    assert state.output(PaneOutput(b"%0", b"a")) == [Output(b"a")]
    assert state.output(PaneOutput(b"%1", b"b")) == []
    state.capturing = 1
    assert state.output(PaneOutput(b"%0", b"c")) == []


def test_the_end_of_the_pane_once() -> None:
    state = known(b"%0")
    changed = b"%subscription-changed hephaistos-ended $0 @0 0 - : 1:1:3::"
    assert state.notice(changed) == [Ended(Ending(status=3, signal=None, at=None))]
    assert state.notice(changed) == []


def test_unknown_notifications_are_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    state = known(b"%0")
    with caplog.at_level(logging.INFO, logger=tmux_stream.__name__):
        state.notice(b"%brand-new-for-this-test 1")
        state.notice(b"%brand-new-for-this-test 2")
        state.notice(b"%session-changed $1 t")
    assert [r.getMessage() for r in caplog.records] == [
        "tmux sent a notification we pass over: b'%brand-new-for-this-test 1'"
    ]


def stream_on() -> tmux_stream.TmuxStream:
    """A stream not entered."""
    session = Session(
        key="$1", terminal_id=None, id_text="", name="t", directory=Path("/"),
        current_directory=None, program="sh", pid=None, attached=0,
        created_at=datetime.now(UTC), active_at=datetime.now(UTC), panes=1,
    )  # fmt: skip
    return tmux_stream.TmuxStream(["tmux"], (3, 4), session, (80, 24))


def test_colours_must_be_rgb() -> None:
    with pytest.raises(ValueError, match="#rrggbb"):
        stream_on().colours("red", "#000000")


def test_replies_go_to_their_line_also_after_a_failure() -> None:
    """tmux answers no command of a line after one that failed, and a line it cannot parse once:
    the next line still gets its own replies."""
    pending = Pending()
    got: list[tuple[str, list[bool]]] = []

    def done(name: str):  # noqa: ANN202
        def handler(replies: list[Reply]) -> list[Event]:
            got.append((name, [reply.ok for reply in replies]))
            return [Screen(name.encode(), 1, 1)]

        return handler

    pending.expect(3, done("failing at the second"))
    pending.expect(4, done("not parsed"))
    pending.expect(2, done("fine"))
    ok, failed = Reply(ok=True, lines=[]), Reply(ok=False, lines=[b"no such pane"])
    events = [pending.answer(reply) for reply in (ok, failed, failed, ok, ok)]
    assert got == [
        ("failing at the second", [True, False]),
        ("not parsed", [False]),
        ("fine", [True, True]),
    ]
    assert events == [
        [],
        [Screen(b"failing at the second", 1, 1)],
        [Screen(b"not parsed", 1, 1)],
        [],
        [Screen(b"fine", 1, 1)],
    ]


def test_a_session_key_that_is_none_cannot_be_streamed() -> None:
    session = Session(
        key="main", terminal_id=None, id_text="", name="t", directory=Path("/"),
        current_directory=None, program="sh", pid=None, attached=0,
        created_at=datetime.now(UTC), active_at=datetime.now(UTC), panes=1,
    )  # fmt: skip
    stream = tmux_stream.TmuxStream(["false"], (3, 4), session, (80, 24))

    async def enter() -> None:
        async with stream:
            pass

    with pytest.raises(NoSuchSessionError):
        asyncio.run(enter())


async def until_end(backlog: Backlog) -> list[Event]:
    """What a reader takes from `backlog`, up to its end."""
    found: list[Event] = []
    while (event := await backlog.take()) is not None:
        found.append(event)
    return found


def taken(backlog: Backlog) -> list[Event]:
    """What a reader takes from an ended `backlog`."""
    return asyncio.run(until_end(backlog))


def test_a_backlog_holds_events_in_order() -> None:
    backlog = Backlog(10)
    events: list[Event] = [Screen(b"s", 80, 24), Output(b"12345"), Resized(90, 30), Output(b"678")]
    for event in events:
        backlog.put(event)
    backlog.end()
    assert taken(backlog) == events


def test_past_its_limit_a_backlog_drops_output_until_resumed() -> None:
    backlog = Backlog(10)
    for event in (Screen(b"s", 80, 24), Output(b"123456"), Resized(90, 30), Output(b"78901")):
        backlog.put(event)  # the last is past the limit
    ended = Ended(Ending(status=0, signal=None, at=None))
    for event in (Output(b"dropped"), Resized(100, 40), ended):
        backlog.put(event)
    backlog.resume()
    backlog.put(Screen(b"again", 100, 40))
    backlog.put(Output(b"after"))
    backlog.end()
    assert taken(backlog) == [
        Screen(b"s", 80, 24),
        Dropped(),
        ended,
        Screen(b"again", 100, 40),
        Output(b"after"),
    ]


def test_output_taken_frees_room_in_a_backlog() -> None:
    async def scenario() -> list[Event]:
        backlog = Backlog(10)
        backlog.put(Output(b"123456"))
        first = await backlog.take()
        backlog.put(Output(b"789012"))  # fits once the first is taken
        backlog.end()
        return [first, *await until_end(backlog)] if first else []

    assert asyncio.run(scenario()) == [Output(b"123456"), Output(b"789012")]


def test_a_reader_waits_for_the_next_event() -> None:
    async def scenario() -> Event | None:
        backlog = Backlog(10)
        waiting = asyncio.create_task(backlog.take())
        await asyncio.sleep(0.01)
        assert not waiting.done()
        backlog.put(Output(b"x"))
        return await waiting

    assert asyncio.run(scenario()) == Output(b"x")


def test_a_backlog_ended_dropping_gives_nothing_more() -> None:
    backlog = Backlog(10)
    backlog.put(Output(b"1"))
    backlog.end(dropping=True)
    backlog.put(Output(b"2"))
    assert taken(backlog) == []
