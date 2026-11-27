"""The Daemon looks at the Terminals that close each second while any does, else not."""

import asyncio
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.registry import machines
from hephaistos.core.state import terminals as state
from hephaistos.core.terminals.keeper import Session
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.scopes import UserManager
from hephaistos.daemon import closing
from hephaistos.daemon.closing import Closing
from support import eventually, executable

#: Looks it would take meanwhile, were it not idle: a check of idleness waits as long.
IDLE_LOOKS = 5


async def reached(check: Callable[[], bool]) -> None:
    """Waits until `check()` comes true, as `eventually` does, without holding the event loop."""
    await asyncio.to_thread(eventually, check)


async def idle() -> None:
    """Waits for as long as `IDLE_LOOKS` looks would take, for a check that none came."""
    await asyncio.sleep(IDLE_LOOKS * closing.INTERVAL)


def test_it_looks_while_any_closes_and_again_once_woken(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As it starts, then each `INTERVAL` while one closes; idle after, until woken, e.g. from
    the thread of a request."""
    monkeypatch.setattr(closing, "INTERVAL", 0.01)
    answers = iter([True, True, False, True, False])
    looked: list[str] = []

    def observed(_: Paths, __: object) -> bool:
        looked.append(threading.current_thread().name)
        return next(answers)

    monkeypatch.setattr(observer, "observe_closing", observed)

    async def run() -> None:
        watch = Closing(paths)
        task = asyncio.create_task(watch.run())
        await reached(lambda: len(looked) == 3)
        await idle()
        assert len(looked) == 3  # idle once none closes
        await asyncio.to_thread(watch.wake)
        await reached(lambda: len(looked) == 5)
        await idle()
        assert len(looked) == 5
        task.cancel()

    asyncio.run(run())
    assert threading.main_thread().name not in looked  # never in the event loop


def test_a_failure_is_looked_at_again_and_logged_once(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed look says nothing of what closes: so it looks again each `INTERVAL`, without
    waiting to be woken, logging the failure once for as long as it lasts."""
    monkeypatch.setattr(closing, "INTERVAL", 0.01)
    looked = 0

    def failing(_: Paths, __: object) -> bool:
        nonlocal looked
        looked += 1
        raise HephaistosError("the database is busy")

    monkeypatch.setattr(observer, "observe_closing", failing)

    async def run() -> None:
        task = asyncio.create_task(Closing(paths).run())
        await reached(lambda: looked > 3)
        task.cancel()

    caplog.set_level(logging.INFO)
    asyncio.run(run())
    assert [r.getMessage() for r in caplog.records if r.name == closing.log.name] == [
        "cannot look at the terminals that close: the database is busy"
    ]


def test_it_looks_until_a_look_succeeds_and_none_closes(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A temporary failure, then success: it goes on while one closes, and stops once none does.
    Each kind of failure in a row is logged once, and the recovery."""
    monkeypatch.setattr(closing, "INTERVAL", 0.01)
    answers: list[bool | Exception] = [
        HephaistosError("the database is busy"),
        HephaistosError("the database is busy"),
        RuntimeError("a bug"),
        True,
        False,
    ]
    looked = 0

    def observed(_: Paths, __: object) -> bool:
        nonlocal looked
        answer = answers[looked]
        looked += 1
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(observer, "observe_closing", observed)

    async def run() -> None:
        task = asyncio.create_task(Closing(paths).run())
        await reached(lambda: looked == len(answers))
        await idle()
        task.cancel()

    caplog.set_level(logging.INFO)
    asyncio.run(run())
    assert looked == len(answers)  # idle once a look found none closing
    assert [r.getMessage() for r in caplog.records if r.name == closing.log.name] == [
        "cannot look at the terminals that close: the database is busy",
        "looking at the terminals that close failed",
        "looking at the terminals that close again",
    ]


def closing_in_a_scope(paths: Paths) -> None:
    """A Terminal that ran in a scope, closing, as processes of it were left."""
    machines.set_up(paths, "laptop")
    terminal_id = new_id()
    now = datetime.now(UTC)
    found = Session(
        key="$1",
        terminal_id=terminal_id,
        id_text=str(terminal_id),
        name="stub",
        directory=Path("/home/u/proj"),
        current_directory=None,
        program="python3",
        pid=4242,
        attached=0,
        created_at=now,
        active_at=now,
        panes=1,
        scoped=True,
    )
    boot = observer.boot_id()
    for sessions, leftovers in [([found], {}), ([], {terminal_id: ["python3"]})]:
        if not sessions:
            with write_session(paths) as written:
                stored = state.by_id(written, terminal_id)
                assert stored is not None
                state.close_asked(written, stored, now)
        with read_session(paths) as read:
            started = read.clock_value
        with write_session(paths) as written:
            state.update(
                written,
                sessions,
                running=True,
                boot_id=boot,
                started=started,
                closing=state.Closing(leftovers, timedelta(seconds=5)),
            )
    with read_session(paths) as read:
        assert [t.status for t in state.on_this_machine(read)] == [state.TerminalStatus.CLOSING]


def test_a_keeper_whose_systemd_did_not_answer_is_made_anew(
    paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """systemd did not answer the first Keeper, e.g. in time under load: what is left of a
    Terminal in a scope is unknown then. A new Keeper asks again, so the Terminal closes once
    its scope is gone, without being woken, e.g. by a pass of the Watcher."""
    monkeypatch.setattr(closing, "INTERVAL", 0.01)
    closing_in_a_scope(paths)
    systemctl = tmp_path / "systemctl"  # shows no cgroup: the scope is gone
    executable(systemctl, "#!/bin/sh\nexit 0\n")
    answers: list[UserManager | None] = [None, UserManager("systemd-run", {}, str(systemctl))]
    asked = 0

    def made(paths: Paths) -> TmuxKeeper:
        def detect() -> UserManager | None:
            nonlocal asked
            asked += 1
            return answers[min(asked, len(answers)) - 1]

        return TmuxKeeper(
            binary="tmux",
            socket="unused",
            config_file=tmp_path / "unused",
            history=0,
            detect_user_manager=detect,
            daemon_status=paths.daemon_status,
        )

    monkeypatch.setattr(TmuxKeeper, "from_settings", made)

    def closed() -> bool:
        with read_session(paths) as read:
            return not state.on_this_machine(read)

    async def run() -> None:
        task = asyncio.create_task(Closing(paths).run())
        await reached(closed)
        task.cancel()

    asyncio.run(run())
    assert asked == len(answers)
