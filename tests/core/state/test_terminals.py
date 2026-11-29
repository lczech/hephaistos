import sqlite3
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.state import terminals
from hephaistos.core.state.terminals import Changes, TerminalStatus
from hephaistos.core.terminals.keeper import Ending, Keeper, Session
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import MAX_OFFSET_MS, Timestamp, new_id, wall_ms
from hephaistos.core.utils.paths import Paths
from support import stored

BOOT = "boot-1"
STARTED = datetime(2026, 11, 6, 9, 0, tzinfo=UTC)
#: Marks a row lost, as if its server had died, by its ID.
LOSE = (
    "UPDATE state_terminals SET status = 'lost', noticed_at = 0, gone_because = 'server',"
    " pid = NULL, tpgid = NULL WHERE id = ?"
)


def session(name: str, terminal_id: uuid.UUID | None = None, **changed: object) -> Session:
    """A session as the Keeper lists it."""
    made = Session(
        key=f"${abs(hash(name)) % 1000}",
        terminal_id=terminal_id,
        id_text="" if terminal_id is None else str(terminal_id),
        name=name,
        directory=Path("/home/u/proj"),
        current_directory=Path("/home/u/proj/src"),
        program="bash",
        pid=4242,
        attached=0,
        created_at=STARTED,
        active_at=STARTED,
        panes=1,
    )
    return replace(made, **changed)


def clock(paths: Paths) -> Timestamp:
    """The clock now, as an observation reads it before asking the Keeper."""
    with read_session(paths) as read:
        return read.clock_value


def update(
    paths: Paths,
    *found: Session,
    running: bool = True,
    boot: str = BOOT,
    started: Timestamp | None = None,
) -> Changes:
    """Stores `found`, as asked when `started`; by default, just now."""
    started = clock(paths) if started is None else started
    with write_session(paths) as written:
        return terminals.update(written, found, running=running, boot_id=boot, started=started)


def statuses(paths: Paths) -> dict[str, TerminalStatus]:
    return {name: state.status for name, state in stored(paths).items()}


def test_found_ones_are_stored(machine: Paths) -> None:
    api = new_id()
    assert update(machine, session("api", api)) == Changes(
        open=1, added=1, ended=0, closed=0, lost=0
    )
    state = stored(machine)["api"]
    assert (state.id, state.status, state.boot_id, state.command) == (api, "open", BOOT, None)
    assert (state.directory, state.current_directory) == (
        Path("/home/u/proj"),
        Path("/home/u/proj/src"),
    )
    assert (state.started_at, state.program, state.attached, state.panes) == (STARTED, "bash", 0, 1)
    with read_session(machine) as read:
        assert state.observed_by == read.machine_id


def test_observing_again_changes_only_what_changed(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    first = stored(machine)["api"]
    later = datetime(2026, 11, 6, 10, 0, tzinfo=UTC)
    assert update(machine, session("api", api, program="vim", attached=1, active_at=later)) == (
        Changes(open=1, added=0, ended=0, closed=0, lost=0)
    )
    second = stored(machine)["api"]
    assert (second.program, second.attached, second.active_at) == ("vim", 1, later)
    assert second.observed_at > first.observed_at
    assert (
        replace(
            second, program="bash", attached=0, active_at=STARTED, observed_at=first.observed_at
        )
        == first
    )


def test_the_directory_stays_where_it_started(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    update(machine, session("api", api, directory=Path("/elsewhere")))
    assert stored(machine)["api"].directory == Path("/home/u/proj")


def test_sessions_without_an_id_wait(machine: Paths) -> None:
    assert update(machine, session("mine")) == Changes(open=0, added=0, ended=0, closed=0, lost=0)
    assert stored(machine) == {}


def test_ended_with_the_server_running(machine: Paths) -> None:
    update(machine, session("api", new_id()), session("web", new_id()))
    assert update(machine, session("web", stored(machine)["web"].id)) == Changes(1, 0, 0, 1, 0)
    assert statuses(machine) == {"web": "open"}


def test_ones_that_cannot_be_read_stay(machine: Paths) -> None:
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web))
    with write_session(machine) as written:
        changes = terminals.update(
            written,
            [session("web", web)],
            running=True,
            boot_id=BOOT,
            started=clock(machine),
            kept={api},
        )
    assert changes.closed == 0
    assert set(stored(machine)) == {"api", "web"}


def test_lost_when_the_server_died(machine: Paths) -> None:
    update(machine, session("api", new_id()))
    assert update(machine, running=False) == Changes(open=0, added=0, ended=0, closed=0, lost=1)
    assert statuses(machine) == {"api": "lost"}
    assert update(machine, running=False) == Changes(0, 0, 0, 0, 0)  # lost stays lost


def test_lost_after_a_reboot(machine: Paths) -> None:
    update(machine, session("api", new_id()))
    assert update(machine, running=True, boot="boot-2").lost == 1  # e.g. a new server since
    assert statuses(machine) == {"api": "lost"}


def test_lost_ones_are_open_again_once_found(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    update(machine, running=False)
    assert update(machine, session("api", api), boot="boot-2") == Changes(1, 0, 0, 0, 0)
    state = stored(machine)["api"]
    assert (state.status, state.boot_id) == ("open", "boot-2")


def test_a_rename_by_hand(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    update(machine, session("web", api))
    assert {name: state.id for name, state in stored(machine).items()} == {"web": api}


def test_a_rename_onto_a_lost_ones_name(machine: Paths) -> None:
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web))
    update(machine, session("web", web), running=False)  # api lost, as if crashed alone
    with write_session(machine) as written:
        written.conn.execute(LOSE, (api,))
    update(machine, session("api", web))
    assert {name: (state.id, state.status) for name, state in stored(machine).items()} == {
        "api": (web, "open"),
        "api-1": (api, "lost"),
    }


def test_names_swapped_by_hand(machine: Paths) -> None:
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web))
    update(machine, session("web", api), session("api", web))
    assert {name: state.id for name, state in stored(machine).items()} == {"web": api, "api": web}


#: Names that collide when some are given and others moved to the next free number.
NAMES_TO_SHUFFLE = ["a", "a-1", "a-2", "a-1-1", "b", "b-1", "c"]


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(data=st.data())
def test_renames_by_hand_in_one_pass(machine: Paths, data: st.DataObject) -> None:
    """Each found one has the name of its session; the others keep their rows, lost as they were."""
    with write_session(machine) as written:
        written.conn.execute("DELETE FROM state_terminals")
    some_names = st.lists(st.sampled_from(NAMES_TO_SHUFFLE), min_size=2, max_size=6, unique=True)
    before = {new_id(): name for name in data.draw(some_names)}
    update(machine, *(session(name, i) for i, name in before.items()))
    lost = data.draw(st.sets(st.sampled_from(list(before)), max_size=len(before) - 1))
    with write_session(machine) as written:
        for terminal_id in lost:
            written.conn.execute(LOSE, (terminal_id,))
    found = data.draw(st.permutations([i for i in before if i not in lost]))
    names = st.lists(
        st.sampled_from(NAMES_TO_SHUFFLE), min_size=len(found), max_size=len(found), unique=True
    )
    after = dict(zip(found, data.draw(names), strict=True))
    update(machine, *(session(name, i) for i, name in after.items()))
    rows = {state.id: state for state in stored(machine).values()}
    assert rows.keys() == before.keys()
    assert {i: rows[i].name for i in after} == after
    assert {i for i, row in rows.items() if row.status is TerminalStatus.LOST} == lost


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Which Terminal, by its place in `before`, has which name, in the order tmux lists them.
        (["a-1", "b", "b-1", "a"], [(0, "a"), (1, "a-2"), (2, "a-1"), (3, "b")]),  # was a KeyError
        (["a-1", "b", "a"], [(0, "a"), (2, "a-1"), (1, "a-2")]),  # left one as `a-3`
    ],
)
def test_names_rotated_by_hand(
    machine: Paths, before: list[str], after: list[tuple[int, str]]
) -> None:
    ids = [new_id() for _ in before]
    update(machine, *(session(name, i) for name, i in zip(before, ids, strict=True)))
    update(machine, *(session(name, ids[index]) for index, name in after))
    assert {state.id: name for name, state in stored(machine).items()} == {
        ids[index]: name for index, name in after
    }


def test_names_alike_once_stored_keep_their_rows(machine: Paths) -> None:
    # The database holds bytes that are not UTF-8 as U+FFFD, so these two names store alike.
    first, second = new_id(), new_id()
    update(machine, session("x\udcff", first))
    update(machine, session("x\udcff", first), session("x\udcfe", second))
    assert {state.id for state in stored(machine).values()} == {first}


def test_a_lost_one_renamed_onto_a_taken_name(machine: Paths) -> None:
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web), running=True)
    update(machine, session("web", web), boot="boot-2")  # api lost by a reboot
    with read_session(machine) as read:
        lost = terminals.by_name(read, "api")
    with (
        pytest.raises(HephaistosError, match="a terminal named web exists"),
        write_session(machine) as written,
    ):
        terminals.rename_lost(written, lost, "web")
    assert set(stored(machine)) == {"api", "web"}


@pytest.mark.parametrize("name", ["x y", "ünï-😀", "-lead", "tab\tname"])
def test_names_made_by_hand_are_kept(machine: Paths, name: str) -> None:
    update(machine, session(name, new_id()))
    assert list(stored(machine)) == [name]


def test_an_older_snapshot_leaves_newer_rows(machine: Paths) -> None:
    api = new_id()
    started = clock(machine)  # sessions listed: none yet
    update(machine, session("api", api))  # created and observed meanwhile, by another process
    assert update(machine, started=started) == Changes(open=0, added=0, ended=0, closed=0, lost=0)
    assert statuses(machine) == {"api": "open"}
    assert update(machine, running=False, started=started).lost == 0
    assert update(machine).closed == 1  # a snapshot taken since has it gone


def test_a_creator_tells_what_a_row_stored_first_runs(machine: Paths) -> None:
    api = new_id()
    started = clock(machine)  # the creator lists its new session
    update(machine, session("api", api))  # another process stores it first, without a command
    with write_session(machine) as written:
        terminals.update(
            written,
            [session("api", api)],
            running=True,
            boot_id=BOOT,
            started=started,
            command={api: ("make", "test")},
        )
    assert stored(machine)["api"].command == ("make", "test")


def test_newer_readings_with_the_clock_ahead(machine: Paths) -> None:
    """After the clock of a Peer, ahead of ours, the clock runs ahead of the wall: what counts as
    newer still follows the order of the writes."""
    with write_session(machine) as written:
        written.clock.receive(Timestamp.of(wall_ms() + MAX_OFFSET_MS - 60_000))
    api, web = new_id(), new_id()
    update(machine, session("api", api))
    started = clock(machine)
    update(machine, session("api", api), session("web", web))  # web created meanwhile
    assert update(machine, session("api", api), started=started).closed == 0
    assert update(machine).closed == 2


def test_an_older_snapshot_leaves_a_newer_name(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    started = clock(machine)  # lists `api`
    update(machine, session("web", api))  # renamed and observed meanwhile
    update(machine, session("api", api), started=started)
    assert {name: state.id for name, state in stored(machine).items()} == {"web": api}
    other = new_id()  # listed by the old snapshot, named as a newer row is
    assert update(machine, session("web", other), started=started).added == 0
    assert {name: state.id for name, state in stored(machine).items()} == {"web": api}


def test_another_machines_names_are_its_own(machine: Paths) -> None:
    update(machine, session("api", new_id()))
    with write_session(machine) as written:
        other = new_id()  # as Sync will bring it
        written.conn.execute(
            "INSERT INTO registry_machines (id, name, hostname, modified_at, modified_by)"
            " VALUES (?, 'gaia', 'gaia', ?, ?)",
            (other, written.tick(), other),
        )
        copied = ", ".join("?" if c == "observed_by" else c for c in terminals.COLUMNS[1:])
        written.conn.execute(
            f"INSERT INTO state_terminals ({', '.join(terminals.COLUMNS)})"  # noqa: S608
            f" SELECT ?, {copied} FROM state_terminals",
            (new_id(), other),
        )
    assert update(machine, session("api", stored(machine)["api"].id)).closed == 0
    with read_session(machine) as read:
        rows = read.conn.execute("SELECT count(*) FROM state_terminals").fetchone()[0]
    assert rows == 2


def test_commands_are_kept(machine: Paths) -> None:
    api = new_id()
    with write_session(machine) as written:
        terminals.update(
            written,
            [session("api", api)],
            running=True,
            boot_id=BOOT,
            started=written.clock_value,
            command={api: ("make", "test")},
        )
    update(machine, session("api", api))
    assert stored(machine)["api"].command == ("make", "test")


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("name", ""),
        ("status", "ended"),
        ("boot_id", ""),
        ("command", '"make"'),
        ("command", "not json"),
        ("attached", -1),
        ("panes", 0),
        ("pid", 0),
        ("tpgid", -1),
        ("in_foreground", 2),
        ("id", b"short"),
    ],
)
def test_the_schema_refuses(machine: Paths, column: str, value: object) -> None:
    update(machine, session("api", new_id()))
    with pytest.raises(sqlite3.IntegrityError), write_session(machine) as written:
        written.conn.execute(f"UPDATE state_terminals SET {column} = ?", (value,))  # noqa: S608


def test_one_name_per_machine(machine: Paths) -> None:
    update(machine, session("api", new_id()))
    with pytest.raises(sqlite3.IntegrityError), write_session(machine) as written:
        written.conn.execute(
            f"INSERT INTO state_terminals ({', '.join(terminals.COLUMNS)})"  # noqa: S608
            f" SELECT ?, {', '.join(terminals.COLUMNS[1:])} FROM state_terminals",
            (new_id(),),
        )


def test_default_names(machine: Paths) -> None:
    with read_session(machine) as read:
        assert terminals.default_name(read, Path("/home/u/My Thesis")) == "My-Thesis-1"
        assert terminals.default_name(read, Path("/home/u/.config")) == "config-1"
        assert terminals.default_name(read, Path("/")) == "terminal-1"
        assert terminals.default_name(read, Path("/x/" + "a" * 80)) == "a" * 62 + "-1"
    update(machine, session("proj-1", new_id()), session("proj-3", new_id()))
    update(machine, running=False)  # lost ones keep their names
    with read_session(machine) as read:
        assert terminals.default_name(read, Path("/home/u/proj")) == "proj-2"


@pytest.mark.parametrize("name", ["api", "api-2", "_x", "A_b-9", "x" * 64])
def test_valid_names(name: str) -> None:
    terminals.NAMES.check(name)


@pytest.mark.parametrize("name", ["", "-x", "a.b", "a:b", "a b", "café", "x" * 65])
def test_invalid_names(name: str) -> None:
    with pytest.raises(HephaistosError, match="is not a terminal name"):
        terminals.NAMES.check(name)


def test_many_terminals(machine: Paths) -> None:
    found = [session(f"t{n}", new_id(), key=f"${n}") for n in range(200)]
    assert update(machine, *found).added == 200
    assert update(machine, *found).open == 200


def test_names_sort_numbers_as_numbers() -> None:
    names = ["proj-10", "proj-2", "proj-1", "api", "proj-100", "proj-9b"]
    assert sorted(["x²", "x1", "x٣"], key=terminals.name_order) == ["x1", "x²", "x٣"]  # by hand
    assert sorted(names, key=terminals.name_order) == [
        "api",
        "proj-1",
        "proj-2",
        "proj-9b",
        "proj-10",
        "proj-100",
    ]


# Ended ones: their program ended, their session stays until killed; and sessions gone.

ENDED_AT = datetime(2026, 11, 6, 9, 30, tzinfo=UTC)
END = Ending(exit_status=1, exit_signal=None, ended_at=ENDED_AT)


def ended(
    name: str,
    terminal_id: uuid.UUID,
    *,
    status: int | None = 1,
    signal: int | None = None,
    at: datetime | None = ENDED_AT,
) -> Session:
    """A session whose program ended: by default, exited with status 1 at ENDED_AT."""
    return session(
        name, terminal_id, ending=Ending(exit_status=status, exit_signal=signal, ended_at=at)
    )


def test_at_its_prompt_while_its_own_process_is_in_the_foreground(machine: Paths) -> None:
    api, job = new_id(), new_id()
    shell = {"tpgid": 4242, "in_foreground": True}
    update(machine, session("api", api, **shell), session("job", job, **shell))
    with write_session(machine) as written:
        terminals.update(
            written,
            [session("api", api, **shell), session("job", job, **shell)],
            running=True,
            boot_id=BOOT,
            started=written.clock_value,
            command={job: ("bash", "build.sh")},
        )
    found = stored(machine)
    assert (found["api"].pid, found["api"].tpgid, found["api"].at_prompt) == (
        4242,
        4242,
        True,
    )
    assert not found["job"].at_prompt  # a command, never at a prompt
    update(machine, session("api", api, program="vim", tpgid=4250), session("job", job))
    assert not stored(machine)["api"].at_prompt
    update(machine, session("api", api, tpgid=None), ended("job", job))  # the OS says none
    found = stored(machine)
    assert not found["api"].at_prompt
    assert (found["job"].pid, found["job"].tpgid) == (None, None)
    update(machine, running=False)
    lost = stored(machine)["api"]
    assert (lost.status, lost.pid, lost.tpgid, lost.at_prompt) == ("lost", None, None, False)


def test_a_dead_pane_keeps_no_process(machine: Paths) -> None:
    """Before tmux 3.8, a dead pane keeps the ID of its process, which another may have by now."""
    api = new_id()
    update(machine, session("api", api, alive=False, in_foreground=True))
    found = stored(machine)["api"]
    assert (found.status, found.pid, found.tpgid, found.at_prompt) == (
        "open",
        None,
        None,
        False,
    )


def test_an_ended_one_keeps_how(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    assert update(machine, ended("api", api)) == Changes(open=0, added=0, ended=1, closed=0, lost=0)
    state = stored(machine)["api"]
    assert (state.status, state.exit_status, state.exit_signal) == ("ended", 1, None)
    assert (state.ended_at, state.noticed_at, state.session_gone) == (ENDED_AT, None, False)
    assert terminals.ending_text(state) == "exited with status 1"
    assert update(machine, ended("api", api)).ended == 0  # already


def test_one_ended_at_once_is_added_as_ended(machine: Paths) -> None:
    changes = update(machine, ended("build", new_id(), status=127))
    assert (changes.added, changes.ended, changes.open) == (1, 1, 0)
    assert stored(machine)["build"].exit_status == 127


@pytest.mark.parametrize(
    ("status", "signal", "text", "brief"),
    [
        (0, None, "finished", "finished"),
        (3, None, "exited with status 3", "status 3"),
        (None, 9, "was killed by signal 9 (SIGKILL)", "signal 9, SIGKILL"),
        (None, 15, "was killed by signal 15 (SIGTERM)", "signal 15, SIGTERM"),
        (None, 99, "was killed by signal 99", "signal 99"),
        (None, None, "was killed by a signal", "signal"),  # tmux before 3.3
    ],
)
def test_how_they_ended(
    machine: Paths, status: int | None, signal: int | None, text: str, brief: str
) -> None:
    """In the words of the line tmux shows in an ended Terminal."""
    update(machine, ended("api", new_id(), status=status, signal=signal))
    state = stored(machine)["api"]
    assert (state.exit_status, state.exit_signal) == (status, signal)
    assert (terminals.ending_text(state), terminals.ending_brief(state)) == (text, brief)


def test_when_it_ended_unless_the_keeper_says(machine: Paths) -> None:
    """tmux before 3.3 does not say: the first observation that sees it ended stamps it."""
    api = new_id()
    update(machine, session("api", api))
    before = datetime.now(UTC)
    update(machine, ended("api", api, at=None))
    first = stored(machine)["api"].ended_at
    assert first is not None
    assert before.timestamp() - 1 < first.timestamp() < datetime.now(UTC).timestamp() + 1
    update(machine, ended("api", api, at=None))
    assert stored(machine)["api"].ended_at == first


def test_one_that_runs_again_is_open(machine: Paths) -> None:
    """E.g. respawned by hand: how it ended before goes."""
    api = new_id()
    update(machine, ended("api", api))
    update(machine, session("api", api))
    state = stored(machine)["api"]
    assert (state.status, state.exit_status, state.ended_at) == ("open", None, None)


def test_an_ended_one_killed_by_hand_goes(machine: Paths) -> None:
    update(machine, ended("api", new_id()), session("web", new_id()))
    assert update(machine, session("web", stored(machine)["web"].id)).closed == 1
    assert statuses(machine) == {"web": "open"}


@pytest.mark.parametrize(
    ("running", "boot", "because"), [(False, BOOT, "server"), (True, "boot-2", "reboot")]
)
def test_an_ended_one_whose_session_went_stays_ended(
    machine: Paths,
    running: bool,  # noqa: FBT001
    boot: str,
    because: str,
) -> None:
    """With how it ended, and when and why its last screen went."""
    api = new_id()
    update(machine, ended("api", api, status=2), session("web", new_id(), attached=1))
    before = datetime.now(UTC)
    changes = update(machine, running=running, boot=boot)
    assert (changes.lost, changes.closed) == (2, 0)
    api_state, web_state = stored(machine)["api"], stored(machine)["web"]
    assert (api_state.status, api_state.exit_status, api_state.ended_at) == ("ended", 2, ENDED_AT)
    assert (web_state.status, web_state.attached) == ("lost", 0)
    for state in (api_state, web_state):
        assert state.session_gone
        assert state.gone_because == because
        assert state.noticed_at is not None
        assert state.noticed_at.timestamp() > before.timestamp() - 1
    assert update(machine, running=running, boot=boot) == Changes(0, 0, 0, 0, 0)  # they stay


def test_one_whose_session_went_is_found_again(machine: Paths) -> None:
    """E.g. adopted by a session made by hand: open, without what it was."""
    api = new_id()
    update(machine, ended("api", api))
    update(machine, running=False)
    update(machine, session("api", api), boot="boot-2")
    state = stored(machine)["api"]
    assert (state.status, state.noticed_at, state.gone_because, state.exit_status) == (
        "open",
        None,
        None,
        None,
    )


def test_only_running_ones_count_as_open(machine: Paths) -> None:
    found = [session("a", new_id()), ended("b", new_id()), ended("c", new_id(), status=0)]
    assert update(machine, *found).open == 1


def test_a_signal_is_named_as_this_machine_names_it() -> None:
    assert [terminals.signal_name(number) for number in (15, 9, None, 99)] == [
        "SIGTERM",
        "SIGKILL",
        None,
        None,
    ]


@pytest.mark.parametrize(
    "assignments",
    [
        "status = 'ended'",  # when it ended, missing
        "exit_status = 1",  # while open
        "exit_signal = 9",
        "status = 'ended', ended_at = 1, exit_status = 1, exit_signal = 9",  # both
        "status = 'ended', ended_at = 1, exit_signal = 0",
        "status = 'lost'",  # when, missing
        "noticed_at = 1",  # why, missing
        "gone_because = 'server'",
        "noticed_at = 1, gone_because = 'server'",  # while open
        "status = 'lost', noticed_at = 1, gone_because = 'moon'",
        "status = 'gone'",
        "status = 'ended', ended_at = 1, exit_status = 1",  # its processes kept
        "status = 'ended', ended_at = 1, exit_status = 1, pid = NULL, in_foreground = 1",
        "pid = NULL, tpgid = NULL, status = 'closing'",  # when it closed, missing
        "status = 'lost', noticed_at = 1, gone_because = 'server', closed_at = 1",  # gone
        "status = 'lost', noticed_at = 1, gone_because = 'closed'",  # closed by itself: ended
        "scoped = 2",
        "still_running = '[\"python3\"]'",  # while open
        (
            "pid = NULL, tpgid = NULL, status = 'closing', closed_at = 1,"
            " still_running = '\"python3\"'"
        ),
        (
            "pid = NULL, tpgid = NULL, status = 'closing', closed_at = 1, noticed_at = 1,"
            " gone_because = 'server'"
        ),
    ],
)
def test_the_schema_refuses_endings_that_cannot_be(machine: Paths, assignments: str) -> None:
    update(machine, session("api", new_id()))
    with pytest.raises(sqlite3.IntegrityError), write_session(machine) as written:
        written.conn.execute(f"UPDATE state_terminals SET {assignments}")  # noqa: S608


#: How a session may end, as a Keeper says it: an exit status, or a signal, maybe which; when.
ENDINGS = st.builds(
    Ending,
    exit_status=st.none(),
    exit_signal=st.sampled_from([None, 9, 15]),
    ended_at=st.sampled_from([None, ENDED_AT]),
) | st.builds(
    Ending,
    exit_status=st.sampled_from([0, 1, 127]),
    exit_signal=st.none(),
    ended_at=st.sampled_from([None, ENDED_AT]),
)
#: What one observation finds of a Terminal: nothing, a session running, or one ended.
FINDINGS = st.one_of(st.just("absent"), st.just("running"), ENDINGS)
STEPS = st.lists(
    st.tuples(
        st.lists(FINDINGS, min_size=4, max_size=4),  # one each
        st.booleans(),  # whether the server runs
        st.sampled_from([BOOT, "boot-2", "boot-3"]),
    ),
    min_size=1,
    max_size=8,
)


@settings(
    max_examples=80, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(steps=STEPS)
def test_observations_follow_what_the_keeper_shows(
    machine: Paths, steps: list[tuple[list[object], bool, str]]
) -> None:
    """Over any series of observations, each Terminal is as its session shows, or as it was when
    its session went: closed with the server running in the same boot, else gone, its row kept."""
    with write_session(machine) as written:
        written.conn.execute("DELETE FROM state_terminals")
    ids = [new_id() for _ in range(4)]
    names = {terminal_id: f"t{n}" for n, terminal_id in enumerate(ids)}
    update(machine, *(session(names[i], i, key=f"${n}") for n, i in enumerate(ids)))
    for findings, server, boot in steps:
        before = {state.id: state for state in stored(machine).values()}
        found = {
            i: session(names[i], i, key=f"${n}", ending=None if f == "running" else f)
            for n, (i, f) in enumerate(zip(ids, findings, strict=True))
            if f != "absent"
        }
        running = server or bool(found)  # a server that lists sessions runs
        update(machine, *found.values(), running=running, boot=boot)
        after = {state.id: state for state in stored(machine).values()}
        for terminal_id in ids:
            old, new = before.get(terminal_id), after.get(terminal_id)
            if (item := found.get(terminal_id)) is not None:
                assert new is not None
                ending = item.ending
                assert new.status == ("open" if ending is None else "ended")
                assert (new.noticed_at, new.gone_because, new.boot_id) == (None, None, boot)
                if ending is None:
                    assert (new.exit_status, new.exit_signal, new.ended_at) == (None, None, None)
                    continue
                assert (new.exit_status, new.exit_signal) == (
                    ending.exit_status,
                    ending.exit_signal,
                )
                if ending.ended_at is not None:
                    assert new.ended_at == ending.ended_at
                elif old is not None and old.status is TerminalStatus.ENDED:
                    assert new.ended_at == old.ended_at
                else:
                    assert new.ended_at is not None
            elif old is None:
                assert new is None
            elif old.session_gone:
                assert new == old
            elif running and old.boot_id == boot:
                assert new is None  # closed
            else:
                assert new is not None
                expected = "lost" if old.status is TerminalStatus.OPEN else "ended"
                because = "server" if old.boot_id == boot else "reboot"
                assert (new.status, new.gone_because, new.attached) == (expected, because, 0)
                assert (new.exit_status, new.exit_signal, new.ended_at) == (
                    old.exit_status,
                    old.exit_signal,
                    old.ended_at,
                )
                assert new.noticed_at is not None


def test_an_ended_one_keeps_the_program_it_last_ran(machine: Paths) -> None:
    """The Keeper gives what a dead pane started, e.g. the shell, not what ran last."""
    api = new_id()
    update(machine, session("api", api, program="make", current_directory=Path("/home/u/proj/b")))
    update(machine, session("api", api, program="bash", ending=END))
    state = stored(machine)["api"]
    assert (state.program, state.current_directory) == ("make", Path("/home/u/proj/b"))


def first_seen(paths: Paths, item: Session, command: tuple[str, ...] | None) -> None:
    """Stores what an observation finds right after `item` was created, running `command`."""
    assert item.terminal_id is not None
    with write_session(paths) as written:
        terminals.update(
            written,
            [item],
            running=True,
            boot_id=BOOT,
            started=written.clock_value,
            command=None if command is None else {item.terminal_id: command},
        )


def test_one_ended_at_once_has_the_program_of_its_command(machine: Paths) -> None:
    build = new_id()
    first_seen(machine, session("build", build, program="", ending=END), ("/usr/bin/mkae", "test"))
    assert stored(machine)["build"].program == "mkae"


def test_one_seen_starting_has_the_program_of_its_command_once_ended(machine: Paths) -> None:
    """Seen first while a wrapper starts it, the Keeper giving no program, then ended."""
    build = new_id()
    first_seen(machine, session("build", build, program=""), ("/usr/bin/make", "test"))
    assert stored(machine)["build"].program == ""
    update(machine, session("build", build, program="", ending=END))
    assert stored(machine)["build"].program == "make"


def test_a_shell_seen_only_starting_has_the_program_it_started(machine: Paths) -> None:
    """E.g. killed by a signal at once: the Keeper gives the shell it started."""
    shell = new_id()
    first_seen(machine, session("sh", shell, program="bash"), None)
    update(machine, session("sh", shell, program="bash", ending=Ending(None, 9, ENDED_AT)))
    assert stored(machine)["sh"].program == "bash"


def test_a_shell_whose_program_is_not_known_has_none(machine: Paths) -> None:
    """Where the Keeper knows neither, e.g. for a session started by hand."""
    shell = new_id()
    first_seen(machine, session("sh", shell, program=""), None)
    update(machine, session("sh", shell, program="", ending=Ending(None, 9, ENDED_AT)))
    assert stored(machine)["sh"].program == ""


def close_asked(paths: Paths, terminal_id: uuid.UUID, at: datetime | None = None) -> None:
    """Records that hephaistos closes a Terminal, at `at`, by default now, as `close` does."""
    with write_session(paths) as written:
        found = terminals.by_id(written, terminal_id)
        assert found is not None
        terminals.close_asked(written, found, at or datetime.now(UTC))


def update_closing(
    paths: Paths,
    *found: Session,
    leftovers: dict[uuid.UUID, list[str]],
    kill_after: timedelta = timedelta(seconds=5),
    running: bool = True,
    boot: str = BOOT,
) -> Changes:
    """Stores `found`, with `leftovers` the programs left of those whose session went."""
    closing = terminals.Closing(leftovers, kill_after)
    started = clock(paths)
    with write_session(paths) as written:
        return terminals.update(
            written, found, running=running, boot_id=boot, started=started, closing=closing
        )


def test_one_closed_with_programs_left_is_closing(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api, tpgid=4242, in_foreground=True))
    asked = datetime.now(UTC) - timedelta(seconds=1)
    close_asked(machine, api, asked)
    assert update_closing(machine, leftovers={api: ["python3"]}).closed == 0
    closing = stored(machine)["api"]
    assert (closing.status, closing.still_running) == (TerminalStatus.CLOSING, ())  # not yet
    assert closing.closed_at is not None
    assert abs(closing.closed_at - asked) < timedelta(milliseconds=1)  # as asked, to the ms
    assert (closing.pid, closing.tpgid, closing.in_foreground, closing.attached) == (
        None,
        None,
        False,
        0,
    )
    assert closing.program == "bash"  # as last seen
    update_closing(machine, leftovers={api: ["python3", "sleep"]}, kill_after=timedelta(0))
    assert stored(machine)["api"].still_running == ("python3", "sleep")
    assert update_closing(machine, leftovers={api: []}).closed == 1
    assert stored(machine) == {}


def test_one_closed_with_nothing_left_goes(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    update_closing(machine, leftovers={})
    assert stored(machine) == {}


def test_one_that_closed_by_itself_with_programs_left_is_ended(machine: Paths) -> None:
    """E.g. a shell that exited while a job it started with nohup runs on, or a session killed
    by hand: not closing, as hephaistos closed nothing; its programs show at once, as nothing
    ends them, until none is left, and then its row goes, as that of one closed."""
    api = new_id()
    update(machine, session("api", api))
    assert update_closing(machine, leftovers={api: ["make"]}) == Changes(
        open=0, added=0, ended=0, closed=0, lost=1
    )
    ended = stored(machine)["api"]
    assert (ended.status, ended.gone_because, ended.still_running) == ("ended", "closed", ("make",))
    assert (ended.exit_status, ended.exit_signal, ended.closed_at) == (None, None, None)
    assert ended.noticed_at is not None
    assert ended.ended_at == ended.noticed_at  # as first seen so
    assert not ended.ending_known
    assert (terminals.ending_text(ended), terminals.ending_brief(ended)) == ("ended", "")
    assert terminals.looked_at(ended)
    with unwritten(machine):
        assert observe_closing(machine, LeftoversKeeper({api: ["make"]}))
    assert not observe_closing(machine, LeftoversKeeper({}))
    assert stored(machine) == {}


def test_an_ended_one_that_closed_by_itself_keeps_how_it_ended(machine: Paths) -> None:
    """E.g. by Ctrl+D attached from the CLI, while a job its command left runs on."""
    api = new_id()
    update(machine, session("api", api, ending=Ending(2, None, ENDED_AT), alive=False))
    update_closing(machine, leftovers={api: ["sleep"]})
    ended = stored(machine)["api"]
    assert (ended.status, ended.exit_status, ended.ended_at) == ("ended", 2, ENDED_AT)
    assert (ended.gone_because, ended.still_running) == ("closed", ("sleep",))
    assert terminals.ending_text(ended) == "exited with status 2"
    assert update_closing(machine, leftovers={api: []}).closed == 1  # as the Watcher finds it
    assert stored(machine) == {}


def test_a_close_asked_for_outlasts_an_observation_finding_its_session(machine: Paths) -> None:
    """E.g. by the Watcher, between the record and the end of the session: once gone, it is
    closing, since the close was asked for."""
    api = new_id()
    update(machine, session("api", api))
    asked = datetime.now(UTC) - timedelta(seconds=1)
    close_asked(machine, api, asked)
    update(machine, session("api", api))
    found = stored(machine)["api"]
    assert found.status is TerminalStatus.OPEN
    assert found.closed_at is not None
    assert abs(found.closed_at - asked) < timedelta(milliseconds=1)  # as asked, to the ms
    update_closing(machine, leftovers={api: ["python3"]})
    closing = stored(machine)["api"]
    assert (closing.status, closing.closed_at) == ("closing", found.closed_at)


def test_a_close_not_done_is_forgotten(machine: Paths) -> None:
    """E.g. refused, as a program runs: once its session goes otherwise, it closed by itself."""
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    with write_session(machine) as written:
        terminals.close_unasked(written, stored(machine)["api"])
    assert stored(machine)["api"].closed_at is None
    update_closing(machine, leftovers={api: ["python3"]})
    ended = stored(machine)["api"]
    assert (ended.status, ended.gone_because) == ("ended", "closed")


def test_a_close_that_ended_nothing_in_time_is_forgotten(machine: Paths) -> None:
    """E.g. as the process closing died before it ended the session: once `CLOSE_TAKES` passed
    with the session found still, the record goes, so that the end of its server makes it lost,
    not closed. Within that time, it stays, as the close may end the session still."""
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web))
    now = datetime.now(UTC)
    close_asked(machine, api, now - terminals.CLOSE_TAKES - timedelta(seconds=1))
    close_asked(machine, web, now - terminals.CLOSE_TAKES + timedelta(seconds=10))
    update(machine, session("api", api), session("web", web))
    assert stored(machine)["api"].closed_at is None
    assert stored(machine)["web"].closed_at is not None
    update_closing(machine, leftovers={}, running=False)
    assert statuses(machine) == {"api": "lost"}


def test_closing_one_that_closed_by_itself_makes_it_closing(machine: Paths) -> None:
    """As since its session was found gone; nothing of how it ended stays."""
    api = new_id()
    update(machine, session("api", api, ending=Ending(2, None, ENDED_AT), alive=False))
    update_closing(machine, leftovers={api: ["sleep"]})
    ended = stored(machine)["api"]
    with write_session(machine) as written:
        terminals.close_gone(written, ended)
    closing = stored(machine)["api"]
    assert (closing.status, closing.closed_at, closing.gone_because) == (
        "closing",
        ended.noticed_at,
        None,
    )
    assert (closing.exit_status, closing.ended_at, closing.noticed_at) == (None, None, None)


def test_an_ended_one_closed_with_programs_left_is_closing(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api, ending=Ending(1, None, ENDED_AT), alive=False))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["sleep"]})
    closing = stored(machine)["api"]
    assert (closing.status, closing.exit_status, closing.ended_at) == ("closing", None, None)


def test_a_closing_one_goes_with_its_server_once_nothing_is_left(machine: Paths) -> None:
    api, web = new_id(), new_id()
    update(machine, session("api", api), session("web", web))
    close_asked(machine, api)
    update_closing(machine, session("web", web), leftovers={api: ["python3"]})
    update_closing(machine, leftovers={api: ["python3"]}, running=False, boot="boot-2")
    assert statuses(machine) == {"api": "closing", "web": "lost"}  # still left of api
    update_closing(machine, leftovers={api: []}, running=False, boot="boot-2")
    assert statuses(machine) == {"web": "lost"}


def test_a_closing_one_found_again_is_open(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]})
    update(machine, session("api", api))
    found = stored(machine)["api"]
    assert (found.status, found.closed_at, found.still_running) == ("open", None, ())


def test_closing_ones_change_only_when_their_programs_do(machine: Paths) -> None:
    """The Daemon looks each second: each look writes only what changed, so that GUIs hear of
    nothing else."""
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]})
    before = stored(machine)["api"]
    found = terminals.Closing({api: ["python3"]}, timedelta(seconds=5))
    assert not terminals.closing_changes(before, found)
    with write_session(machine) as written:
        assert terminals.update_closing(written, found, clock(machine))  # closing still
    assert stored(machine)["api"] == before
    shown = terminals.Closing({api: ["python3"]}, timedelta(0))
    assert terminals.closing_changes(before, shown)
    with write_session(machine) as written:
        terminals.update_closing(written, shown, clock(machine))
    assert stored(machine)["api"].still_running == ("python3",)
    gone = terminals.Closing({api: []}, timedelta(0))
    assert terminals.closing_changes(stored(machine)["api"], gone)
    with write_session(machine) as written:
        assert not terminals.update_closing(written, gone, clock(machine))
    assert stored(machine) == {}


class LeftoversKeeper:
    """Stands in for a Keeper as the Daemon asks it each second: what is left of each Terminal.

    `meanwhile`, if given, runs as it is asked, as another process may write then.
    """

    def __init__(
        self, leftovers: dict[uuid.UUID, list[str]], meanwhile: Callable[[], None] | None = None
    ) -> None:
        self.found = leftovers
        self.meanwhile = meanwhile
        self.asked: list[tuple[uuid.UUID, bool]] = []

    def leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> list[str]:
        self.asked.append((terminal_id, scoped))
        if self.meanwhile is not None:
            self.meanwhile()
        return self.found.get(terminal_id, [])


def observe_closing(paths: Paths, keeper: LeftoversKeeper) -> bool:
    """Looks at those that close, in the boot of these tests."""
    boot = paths.database.with_name("boot_id")
    boot.write_text(f"{BOOT}\n")
    return observer.observe_closing(paths, cast("Keeper", keeper), boot_file=boot)


@contextmanager
def unwritten(paths: Paths) -> Generator[None]:
    """Asserts that nothing commits to the database meanwhile, by its `PRAGMA data_version`."""
    connection = sqlite3.connect(paths.database)
    try:
        before = connection.execute("PRAGMA data_version").fetchone()[0]
        yield
        assert connection.execute("PRAGMA data_version").fetchone()[0] == before
    finally:
        connection.close()


@pytest.mark.parametrize("ahead", [0, 10_000], ids=["closed now", "closed 10 s ahead"])
def test_looking_at_closing_ones_writes_nothing_unchanged(machine: Paths, ahead: int) -> None:
    """Also where it closed after now by the clock of the Machine, e.g. set back since: its
    programs show only once `terminals.kill_after_seconds` passed since, by that clock."""
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]})
    with write_session(machine) as written:
        written.conn.execute(
            "UPDATE state_terminals SET closed_at = closed_at + ? WHERE id = ?", (ahead, api)
        )
    before = stored(machine)["api"]
    keeper = LeftoversKeeper({api: ["python3"]})
    with unwritten(machine):
        assert observe_closing(machine, keeper)
        assert observe_closing(machine, keeper)
    assert stored(machine)["api"] == before
    assert keeper.asked == [(api, False)] * 2


def test_closing_goes_by_the_clock_of_the_machine_alone(machine: Paths) -> None:
    """Not by the hybrid clock, which may run ahead of it, e.g. after a Peer ahead: programs show
    no earlier, and a look writes only what changed, not each second."""
    with write_session(machine) as written:
        written.clock.receive(Timestamp.of(wall_ms() + MAX_OFFSET_MS - 60_000))
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]}, kill_after=timedelta(minutes=5))
    assert stored(machine)["api"].still_running == ()  # not yet
    with write_session(machine) as written:  # shown, as by the hybrid clock
        written.conn.execute(
            "UPDATE state_terminals SET still_running = '[\"python3\"]' WHERE id = ?", (api,)
        )
    keeper = LeftoversKeeper({api: ["python3"]})
    assert observe_closing(machine, keeper)
    assert stored(machine)["api"].still_running == ()  # by the clock of the Machine
    with unwritten(machine):
        assert observe_closing(machine, keeper)


def test_one_written_meanwhile_closes_still(machine: Paths) -> None:
    """A look skips a row written after it started, which another look then takes."""
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]})

    def meanwhile() -> None:  # e.g. a pass of the Watcher, once it showed its programs
        if not stored(machine)["api"].still_running:
            update_closing(machine, leftovers={api: ["python3"]}, kill_after=timedelta(0))

    assert observe_closing(machine, LeftoversKeeper({}, meanwhile))  # nothing left, but newer
    assert statuses(machine) == {"api": "closing"}
    assert not observe_closing(machine, LeftoversKeeper({}))
    assert stored(machine) == {}


def test_what_is_left_of_one_gone_with_its_server_shows_until_none_is(machine: Paths) -> None:
    """At once, as nothing ends it; lost or ended alike. The Daemon looks at it each second while
    any is left; after a reboot, none is."""
    api, build = new_id(), new_id()
    update(machine, session("api", api), session("build", build, ending=Ending(0, None, ENDED_AT)))
    update_closing(machine, leftovers={api: ["python3"], build: ["sleep"]}, running=False)
    assert {name: (t.status, t.still_running) for name, t in stored(machine).items()} == {
        "api": ("lost", ("python3",)),
        "build": ("ended", ("sleep",)),
    }
    keeper = LeftoversKeeper({api: ["python3", "sh"]})
    assert observe_closing(machine, keeper)  # build ended meanwhile
    assert stored(machine)["api"].still_running == ("python3", "sh")
    assert stored(machine)["build"].still_running == ()
    update_closing(machine, leftovers={}, running=False, boot="another")
    assert stored(machine)["api"].still_running == ()
    assert statuses(machine) == {"api": "lost", "build": "ended"}
    assert not observe_closing(machine, LeftoversKeeper({}))


def test_closing_one_gone_makes_it_closing_since_it_was_found_gone(machine: Paths) -> None:
    api = new_id()
    update(machine, session("api", api))
    update_closing(machine, leftovers={api: ["python3"]}, running=False)
    lost = stored(machine)["api"]
    with write_session(machine) as written:
        terminals.close_gone(written, lost)
    closing = stored(machine)["api"]
    assert (closing.status, closing.closed_at) == ("closing", lost.noticed_at)
    assert (closing.noticed_at, closing.gone_because, closing.still_running) == (None, None, ())
    update_closing(machine, leftovers={api: ["python3"]}, kill_after=timedelta(0))
    assert stored(machine)["api"].still_running == ("python3",)


def test_forgetting_one_gone_leaves_it_found_again_meanwhile(machine: Paths) -> None:
    """E.g. restored by another process: only a row still gone is deleted."""
    api = new_id()
    update(machine, session("api", api))
    update_closing(machine, leftovers={}, running=False)
    lost = stored(machine)["api"]
    update(machine, session("api", api))
    with write_session(machine) as written:
        terminals.forget(written, lost)
    assert statuses(machine) == {"api": "open"}
    update_closing(machine, leftovers={}, running=False)
    with write_session(machine) as written:
        terminals.forget(written, lost)
    assert stored(machine) == {}


def test_a_closing_one_keeps_its_scope(machine: Paths) -> None:
    """As last seen while it ran: once ended, a pane says none, but what it left runs there."""
    api = new_id()
    update(machine, session("api", api, scoped=True))
    assert stored(machine)["api"].scoped
    update(machine, session("api", api, ending=Ending(1, None, ENDED_AT), alive=False))
    assert stored(machine)["api"].scoped
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["sleep"]})
    assert stored(machine)["api"].scoped
    keeper = LeftoversKeeper({api: ["sleep"]})
    observe_closing(machine, keeper)
    assert keeper.asked == [(api, True)]
    update(machine, session("web", new_id()))
    assert not stored(machine)["web"].scoped


def test_renaming_one_gone_meanwhile_brings_it_not_back(machine: Paths) -> None:
    """E.g. one closing, deleted by the Daemon as its last process ended."""
    api = new_id()
    update(machine, session("api", api))
    close_asked(machine, api)
    update_closing(machine, leftovers={api: ["python3"]})
    closing = stored(machine)["api"]
    update_closing(machine, leftovers={api: []})
    with (
        pytest.raises(terminals.NoSuchTerminalError, match="no terminal named api"),
        write_session(machine) as written,
    ):
        terminals.rename_lost(written, closing, "old")
    assert stored(machine) == {}


def test_still_running_text() -> None:
    assert terminals.still_running_text(["python3"]) == "'python3' is still running"
    assert terminals.still_running_text(["a", "b", "c"]) == "'a', 'b' and 'c' are still running"
    assert terminals.still_running_text([]) == "a program is still running"
