"""The Daemon looks at the Terminals that close each second while any does, else not."""

import asyncio
import threading

import pytest

from hephaistos.core.observers import terminals as observer
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import closing
from hephaistos.daemon.closing import Closing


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
        for _ in range(50):
            await asyncio.sleep(0.01)
        assert len(looked) == 3  # idle once none closes
        await asyncio.to_thread(watch.wake)
        for _ in range(50):
            await asyncio.sleep(0.01)
        assert len(looked) == 5
        task.cancel()

    asyncio.run(run())
    assert threading.main_thread().name not in looked  # never in the event loop


def test_a_failure_ends_the_looking_until_woken(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failing(_: Paths, __: object) -> bool:
        raise HephaistosError("the database is busy")

    monkeypatch.setattr(observer, "observe_closing", failing)

    async def run() -> None:
        task = asyncio.create_task(Closing(paths).run())
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(run())
    assert [record.getMessage() for record in caplog.records] == [
        "cannot look at the terminals that close: the database is busy"
    ]
