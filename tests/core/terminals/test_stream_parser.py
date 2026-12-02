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
    Discarded,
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
    Notification,
    OutputBlock,
    OutputQueue,
    PaneOutput,
    PaneState,
    Parser,
    Pending,
    ending,
    layout_size,
    plain,
    rows_of,
    unescape,
    wrapped,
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


def test_output_blocks_are_ours_only_and_in_order() -> None:
    parsed = Parser().feed(
        b"%begin 1700000000 10 0\n%end 1700000000 10 0\n"  # tmux's own, e.g. to the attach
        b"%begin 1700000000 11 1\none\ntwo\n%end 1700000000 11 1\n"
        b"%begin 1700000000 12 1\nno such pane\n%error 1700000000 12 1\n"
    )
    assert parsed == [
        OutputBlock(ok=True, lines=[b"one", b"two"]),
        OutputBlock(ok=False, lines=[b"no such pane"]),
    ]


def test_a_block_ends_only_with_its_own_end() -> None:
    """A program can print a line like `%end …`, which a capture of its screen then holds."""
    parsed = Parser().feed(
        b"%begin 1700000000 11 1\n%end 1700000000 99 1\n%error 1 11 1\n%output %1 x\n"
        b"%end 1700000000 11 1\n"
    )
    assert parsed == [
        OutputBlock(ok=True, lines=[b"%end 1700000000 99 1", b"%error 1 11 1", b"%output %1 x"])
    ]


def test_other_lines_are_notifications() -> None:
    parsed = Parser().feed(b"%session-changed $1 a\n%exit\n")
    assert parsed == [Notification(b"%session-changed $1 a"), Notification(b"%exit")]


#: A line of an output block: any bytes but the newline.
LINE = st.binary(max_size=40).filter(lambda line: b"\n" not in line)
OUTPUT_STARTS = {"output": b"%%output %s ", "extended": b"%%extended-output %s 12 : "}
NOTIFICATIONS = [b"%window-add @1", b"%session-changed $1 x", b"%exit", b"%layout-change @1 x"]
Parsed = OutputBlock | PaneOutput | Notification


@st.composite
def control_mode_output(draw: st.DrawFn) -> tuple[bytes, list[Parsed]]:
    """What control mode writes, of output blocks (ours and those of tmux), output and
    notifications, with what the parser gives of it."""
    lines: list[bytes] = []
    made: list[Parsed] = []
    for number in range(draw(st.integers(0, 12))):
        kind = draw(st.sampled_from(["ours", "of tmux", "output", "extended", "notification"]))
        if kind in ("ours", "of tmux"):
            stamp = b"1795653521 %d" % number
            flag = b" 1" if kind == "ours" else b" 0"
            body = [
                line
                for line in draw(st.lists(LINE, max_size=4))
                if not line.startswith((b"%end " + stamp, b"%error " + stamp))
            ]
            if draw(st.booleans()):  # the end of another block, as a capture of a screen holds
                body.append(b"%%end 1795653521 %d 1" % (number + 1000))
            end = b"%end " if draw(st.booleans()) else b"%error "
            lines += [b"%begin " + stamp + flag, *body, end + stamp + flag]
            if kind == "ours":
                made.append(OutputBlock(ok=end == b"%end ", lines=body))
        elif kind in ("output", "extended"):
            raw = draw(st.binary(max_size=60))
            pane = b"%%%d" % draw(st.integers(0, 9))
            lines.append(OUTPUT_STARTS[kind] % pane + escaped(raw))
            made.append(PaneOutput(pane, raw))
        else:
            notification = draw(st.sampled_from(NOTIFICATIONS))
            lines.append(notification)
            made.append(Notification(notification))
    return b"".join(line + b"\n" for line in lines), made


@settings(deadline=None)  # the escaping here is slow, more so beside the tests with tmux
@given(control_mode_output(), st.lists(st.integers(0, 10_000), max_size=10))
def test_control_mode_output_cut_anywhere_parses_as_a_whole(
    output: tuple[bytes, list[Parsed]], cuts: list[int]
) -> None:
    """Also cut into empty chunks, or through a line, an escape or a UTF-8 character."""
    data, made = output
    parser = Parser()
    bounds = [0, *sorted(min(cut, len(data)) for cut in cuts), len(data)]
    parsed = [item for a, b in itertools.pairwise(bounds) for item in parser.feed(data[a:b])]
    assert parsed == made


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
    assert ending("1", "1", "3", "", stamp) == Ending(exit_status=3, exit_signal=None, ended_at=at)
    assert ending("1", "1", "", "15", stamp) == Ending(
        exit_status=None, exit_signal=15, ended_at=at
    )
    # tmux 3.2a says neither.
    assert ending("1", "1", "", "", "") == Ending(exit_status=None, exit_signal=None, ended_at=None)


def test_rows_start_with_the_colours_carried_from_the_row_before() -> None:
    rows = rows_of([b"\x1b[1m\x1b[42mgreen", b"still", b"\x1b[22m\x1b[49mplain", b"end"])
    assert rows == [
        b"\x1b[1m\x1b[42mgreen\x1b[0m\x0f",
        b"\x1b[0;1;42mstill\x1b[0m\x0f",
        b"\x1b[0;1;42m\x1b[22m\x1b[49mplain\x1b[0m\x0f",
        b"end\x1b[0m\x0f",
    ]


@pytest.mark.parametrize(
    ("codes", "carried"),
    [
        (b"\x1b[38;5;123;48;2;1;2;3m", b"38;5;123;48;2;1;2;3"),
        (b"\x1b[38:2::1:2:3m\x1b[58:5:9m", b"38:2::1:2:3;58:5:9"),
        (b"\x1b[31;1;2m\x1b[22;39m", b""),
        (b"\x1b[4:3m\x1b[7;53m\x1b[27;55m", b"4:3"),
        (b"\x1b[4m\x1b[4:0m\x1b[9m", b"9"),
        (b"\x1b[1;91;104m\x1b[m", b""),
        (b"\x1b[21m", b"4:2"),
    ],
)
def test_the_colours_carried_are_those_the_codes_leave(codes: bytes, carried: bytes) -> None:
    second = rows_of([codes, b"x"])[1]
    assert second == (b"\x1b[0;" + carried + b"mx\x1b[0m\x0f" if carried else b"x\x1b[0m\x0f")


@pytest.mark.parametrize(
    ("joined", "rows", "wraps"),
    [
        (["abcdefgh", "next"], ["abcd", "efgh", "next"], [True, False, False]),
        (["ab  cd", "x"], ["ab  ", "cd  ", "x   "], [True, False, False]),  # spaces at its end
        (["abc日d"], ["abc ", "日d "], [True, False]),  # a wide character finds too little room
        (["ab", "cd"], ["ab  ", "cd  "], [False, False]),
        (["abcd ", "x"], ["abcd", "    ", "x   "], [True, False, False]),  # a space wrapped
        (["", "abcdef", ""], ["    ", "abcd", "ef  ", "    "], [False, True, False, False]),
    ],
)
def test_rows_wrap_where_the_joined_lines_go_on(
    joined: list[str], rows: list[str], wraps: list[bool]
) -> None:
    assert wrapped(joined, rows)[0] == wraps


def test_lines_padded_go_on_only_with_more_than_spaces() -> None:
    joined, rows = ["ab      ", "cd      ", "abcd    x  "], ["ab  ", "cd  ", "abcd", "    ", "x   "]
    assert wrapped(joined, rows, padded=True) == (
        [False, False, True, True, False],  # its row of spaces goes on with "x"
        [None, None, 4, 4, None],
    )


def test_the_text_of_a_row_ends_before_the_cells_cleared() -> None:
    wraps, kept = wrapped(["abcdefg日", "ab", "x  "], ["abcd", "efg ", "日  ", "ab  ", "x   "])
    assert wraps == [True, True, False, False, False]
    assert kept == [4, 3, 1, 2, 3]  # the cell a wide character left is cleared, spaces written not


def test_a_row_ends_after_its_text_cleared_on_in_its_background() -> None:
    lines = [b"ab  ", b"\x1b[44mcd  ", b"ef  ", b"\x1b[0m\x1b[7mgh  ", b"\x1b[0mij\x1b[42m  "]
    assert rows_of(lines, [2, 2, 4, 2, 2]) == [
        b"ab\x1b[0m\x0f",
        b"\x1b[44mcd\x1b[2X\x1b[2C\x1b[0m\x0f",
        b"\x1b[0;44mef  \x1b[0m\x0f",
        b"\x1b[0;44m\x1b[0m\x1b[7mgh\x1b[0m\x0f",  # cells cleared take no reverse
        b"\x1b[0;7m\x1b[0mij\x1b[42m\x1b[2X\x1b[2C\x1b[0m\x0f",
    ]


def test_cells_cleared_are_cleared_again_run_by_run_in_their_backgrounds() -> None:
    lines = [b"\x1b[42m \x1b[49m   ", b"ab\x1b[44m  \x1b[42m  "]
    assert rows_of(lines, [0, 2]) == [
        b"\x1b[42m\x1b[1X\x1b[1C\x1b[49m\x1b[0m\x0f",  # those blank at the end are so already
        b"ab\x1b[44m\x1b[2X\x1b[2C\x1b[42m\x1b[2X\x1b[2C\x1b[0m\x0f",
    ]


def test_line_drawing_and_overline_carry_from_row_to_row() -> None:
    rows = rows_of([b"\x0elqq", b"qk\x0f \x1b[5:3mtop", b"line"])
    assert rows == [
        b"\x0elqq\x1b[0m\x0f",
        b"\x0eqk\x0f \x1b[53mtop\x1b[0m\x0f",
        b"\x1b[0;53mline\x1b[0m\x0f",
    ]


def test_without_text_kept_a_row_ends_where_its_spaces_look_as_none() -> None:
    lines = [b"ab  ", b"\x1b[44mcd  ", b"\x1b[0mef  "]
    assert rows_of(lines) == [
        b"ab\x1b[0m\x0f",
        b"\x1b[44mcd  \x1b[0m\x0f",
        b"\x1b[0;44m\x1b[0mef\x1b[0m\x0f",
    ]


def test_the_text_of_a_row_is_without_its_codes() -> None:
    row = b"\x1b[1;31mred\x1b[0m \x0eqq\x0f \x1b]8;;https://x\x1b\\link\x1b]8;;\x07 \xe6\x97\xa5"
    assert plain(row) == "red qq link 日"


def test_a_screen_writes_the_title_without_control_characters() -> None:
    """Which would end its sequence, or start another, in the terminal emulator."""
    state = dict.fromkeys(tmux_stream._STATE, "0")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    state |= {"pane_width": "80", "pane_height": "1", "scroll_region_lower": "0", "wrap_flag": "1"}
    title = "a\x07b\x1b]2;c\x9cd é"
    screen = tmux_stream.screen_of(tmux_stream.Capture(state, [b""], [b""], [], b"", title=title))
    assert screen.data.startswith(b"\x1b]2;ab]2;cd \xc3\xa9\x07")


def known(pane: bytes) -> PaneState:
    """The state as after a first Screen showed `pane` at 80x24, in the window @0."""
    state = PaneState()
    state.pane, state.window, state.size = pane, b"@0", (80, 24)
    return state


def test_a_layout_change_resizes_once() -> None:
    state = known(b"%0")
    line = b"%layout-change @0 a87d,100x30,0,0,0 a87d,100x30,0,0,0 *"
    assert state.notification(line) == [Resized(100, 30)]
    assert state.notification(line) == []
    assert state.notification(b"%layout-change @1 a87d,90x30,0,0,7 x *") == []  # another window
    assert not state.gone


def test_a_layout_without_the_pane_says_it_is_gone() -> None:
    state = known(b"%0")
    layout = b"1d2c,80x24,0,0{40x24,0,0,0,39x24,41,0,1}"
    split = b"%layout-change @0 " + layout + b" " + layout + b" *"
    assert state.notification(split) == [Resized(40, 24)]
    assert not state.gone
    assert state.notification(b"%layout-change @0 a87d,80x24,0,0,1 a87d,80x24,0,0,1 *") == []
    assert state.gone


def test_a_zoomed_pane_takes_the_size_shown_and_another_zoomed_hides_it() -> None:
    state = known(b"%0")
    state.size = (40, 24)  # split beside another
    layout = b"1d2c,80x24,0,0{40x24,0,0,0,39x24,41,0,1}"
    zoomed = b"%layout-change @0 " + layout + b" a87d,80x24,0,0,0 *Z"
    assert state.notification(zoomed) == [Resized(80, 24)]
    other = b"%layout-change @0 " + layout + b" b87d,80x24,0,0,1 *Z"
    assert state.notification(other) == []
    assert not state.gone


def test_output_of_other_panes_and_during_a_capture_is_discarded() -> None:
    state = known(b"%0")
    assert state.output(PaneOutput(b"%0", b"a")) == [Output(b"a")]
    assert state.output(PaneOutput(b"%1", b"b")) == []
    state.capturing = 1
    assert state.output(PaneOutput(b"%0", b"c")) == []


def test_the_end_of_the_pane_once() -> None:
    state = known(b"%0")
    changed = b"%subscription-changed hephaistos-ended $0 @0 0 - : 1:1:3::"
    assert state.notification(changed) == [
        Ended(Ending(exit_status=3, exit_signal=None, ended_at=None))
    ]
    assert state.notification(changed) == []


def test_unknown_notifications_are_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    state = known(b"%0")
    with caplog.at_level(logging.INFO, logger=tmux_stream.log.name):
        state.notification(b"%brand-new-for-this-test 1")
        state.notification(b"%brand-new-for-this-test 2")
        state.notification(b"%session-changed $1 t")
    assert [r.getMessage() for r in caplog.records if r.name == tmux_stream.log.name] == [
        "ignored a notification of tmux: b'%brand-new-for-this-test 1'"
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


def test_output_blocks_go_to_their_command_list_also_after_a_failure() -> None:
    """tmux answers no command of a list after one that failed, and a list it cannot parse once:
    the next list still gets its own blocks."""
    pending = Pending()
    got: list[tuple[str, list[bool]]] = []

    def done(name: str):  # noqa: ANN202
        def handler(blocks: list[OutputBlock]) -> list[Event]:
            got.append((name, [block.ok for block in blocks]))
            return [Screen(name.encode(), 1, 1, history_limit=0)]

        return handler

    pending.expect(3, done("failing at the second"))
    pending.expect(4, done("not parsed"))
    pending.expect(2, done("fine"))
    ok, failed = OutputBlock(ok=True, lines=[]), OutputBlock(ok=False, lines=[b"no such pane"])
    events = [pending.answer(block) for block in (ok, failed, failed, ok, ok)]
    assert got == [
        ("failing at the second", [True, False]),
        ("not parsed", [False]),
        ("fine", [True, True]),
    ]
    assert events == [
        [],
        [Screen(b"failing at the second", 1, 1, history_limit=0)],
        [Screen(b"not parsed", 1, 1, history_limit=0)],
        [],
        [Screen(b"fine", 1, 1, history_limit=0)],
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


async def until_end(queue: OutputQueue) -> list[Event]:
    """What a reader takes from `queue`, up to its end."""
    found: list[Event] = []
    while (event := await queue.take()) is not None:
        found.append(event)
    return found


def taken(queue: OutputQueue) -> list[Event]:
    """What a reader takes from an ended `queue`."""
    return asyncio.run(until_end(queue))


def test_an_output_queue_holds_events_in_order() -> None:
    queue = OutputQueue(10)
    events: list[Event] = [
        Screen(b"s", 80, 24, history_limit=0),
        Output(b"12345"),
        Resized(90, 30),
        Output(b"678"),
    ]
    for event in events:
        queue.put(event)
    queue.end()
    assert taken(queue) == events


def test_past_its_limit_an_output_queue_discards_output_until_resumed() -> None:
    queue = OutputQueue(10)
    for event in (
        Screen(b"s", 80, 24, history_limit=0),
        Output(b"123456"),
        Resized(90, 30),
        Output(b"78901"),
    ):
        queue.put(event)  # the last is past the limit
    ended = Ended(Ending(exit_status=0, exit_signal=None, ended_at=None))
    for event in (Output(b"discarded"), Resized(100, 40), ended):
        queue.put(event)
    queue.resume()
    queue.put(Screen(b"again", 100, 40, history_limit=0))
    queue.put(Output(b"after"))
    queue.end()
    assert taken(queue) == [Screen(b"again", 100, 40, history_limit=0), ended, Output(b"after")]


def test_a_screen_replaces_all_an_output_queue_holds_but_an_end() -> None:
    queue = OutputQueue(10)
    ended = Ended(Ending(exit_status=0, exit_signal=None, ended_at=None))
    for event in (
        Screen(b"s", 80, 24, history_limit=0),
        Output(b"12"),
        Resized(90, 30),
        Discarded(),
        ended,
    ):
        queue.put(event)
    queue.put(Screen(b"again", 90, 30, history_limit=0))
    queue.end()
    assert taken(queue) == [Screen(b"again", 90, 30, history_limit=0), ended]


def test_an_output_queue_holds_at_least_twice_the_last_screen() -> None:
    async def scenario() -> list[list[Event | None]]:
        queue, taken = OutputQueue(10), list[list[Event | None]]()
        queue.put(Screen(b"s" * 20, 80, 24, history_limit=0))
        queue.put(Output(b"x" * 40))  # fits: twice the Screen
        taken.append([await queue.take(), await queue.take()])
        queue.put(Output(b"x" * 41))  # past it
        taken.append([await queue.take()])
        queue.resume()
        queue.put(Screen(b"s", 80, 24, history_limit=0))  # smaller: the least again
        queue.put(Output(b"z" * 11))
        queue.end()
        taken.append([*await until_end(queue)])
        return taken

    assert asyncio.run(scenario()) == [
        [Screen(b"s" * 20, 80, 24, history_limit=0), Output(b"x" * 40)],
        [Discarded()],
        [Screen(b"s", 80, 24, history_limit=0), Discarded()],
    ]


def test_output_taken_frees_room_in_an_output_queue() -> None:
    async def scenario() -> list[Event]:
        queue = OutputQueue(10)
        queue.put(Output(b"123456"))
        first = await queue.take()
        queue.put(Output(b"789012"))  # fits once the first is taken
        queue.end()
        return [first, *await until_end(queue)] if first else []

    assert asyncio.run(scenario()) == [Output(b"123456"), Output(b"789012")]


def test_a_reader_waits_for_the_next_event() -> None:
    async def scenario() -> Event | None:
        queue = OutputQueue(10)
        waiting = asyncio.create_task(queue.take())
        await asyncio.sleep(0.01)
        assert not waiting.done()
        queue.put(Output(b"x"))
        return await waiting

    assert asyncio.run(scenario()) == Output(b"x")


def test_an_output_queue_ended_discarding_gives_nothing_more() -> None:
    queue = OutputQueue(10)
    queue.put(Output(b"1"))
    queue.end(discarding=True)
    queue.put(Output(b"2"))
    assert taken(queue) == []


ENDED = Ended(Ending(exit_status=0, exit_signal=None, ended_at=datetime(2026, 1, 1, tzinfo=UTC)))
#: What an output queue is asked to do: put an event, resume, end (discarding or not), or give one.
QUEUE_STEPS = st.one_of(
    st.integers(0, 2 * 1024 * 1024).map(lambda size: ("put", Output(b"o" * size))),
    st.integers(0, 1024 * 1024).map(
        lambda size: ("put", Screen(b"s" * size, 80, 24, history_limit=0))
    ),
    st.just(("put", Resized(80, 24))),
    st.just(("put", ENDED)),
    st.just(("resume", None)),
    st.just(("end", False)),
    st.just(("end", True)),
    st.just(("take", None)),
)


def held(queue: OutputQueue) -> list[Event]:
    """The events `queue` holds, not taken."""
    return list(queue._events)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


@given(st.lists(QUEUE_STEPS, max_size=40), st.sampled_from([0, 1, 1 << 20]))
def test_an_output_queue_keeps_its_limit_and_its_end_whatever_it_is_asked(
    steps: list[tuple[str, Event | bool | None]], least: int
) -> None:
    """It counts the output it holds, within its limit; holds at most one Discarded, and a Screen
    only first; and loses no Ended put until taken or ended discarding."""

    async def scenario() -> None:
        queue = OutputQueue(least)
        ended = ending_held = False
        for step, argument in steps:
            if step == "put":
                assert isinstance(argument, Event)
                queue.put(argument)
                ending_held |= isinstance(argument, Ended) and not ended
            elif step == "resume":
                queue.resume()
            elif step == "end":
                queue.end(discarding=bool(argument))
                ending_held &= not argument
                ended = True
            elif held(queue) or ended:  # else take would wait
                ending_held &= not isinstance(await queue.take(), Ended)
            events = held(queue)
            output = sum(len(event.data) for event in events if isinstance(event, Output))
            assert queue._bytes == output <= queue.limit  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            assert sum(isinstance(event, Discarded) for event in events) <= 1
            assert not ending_held or any(isinstance(event, Ended) for event in events)
            assert [i for i, event in enumerate(events) if isinstance(event, Screen)] in ([], [0])
        queue.end()
        left = held(queue)
        assert await until_end(queue) == left  # then None, as ended

    asyncio.run(scenario())
