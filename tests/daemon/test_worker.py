import asyncio
import logging
import os
import shutil
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import ANY

import pytest

from hephaistos.core.db.sessions import read_session
from hephaistos.core.observers import clones as observer
from hephaistos.core.observers import terminals
from hephaistos.core.state import terminals as state
from hephaistos.core.state.terminals import Changes
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import TERMINAL_VARIABLE
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import logs
from hephaistos.core.utils.errors import DatabaseBusyError, HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status
from hephaistos.daemon.status import Status
from hephaistos.daemon.watcher import worker
from hephaistos.daemon.watcher.worker import Done, PassFailed, Worker, WorkerDiedError
from support import SlowGit, Spawn, git, signal_own


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_passes_run_at_low_priority_in_its_own_group(paths: Paths, repo: Path) -> None:
    async def passes() -> tuple[int, list[Done | PassFailed]]:
        started = await Worker.started(paths)
        pid = started.pid
        assert pid is not None
        try:
            assert os.getpgid(pid) == pid  # Ctrl+C in a Terminal emulator does not reach it
            assert os.getpriority(os.PRIO_PROCESS, pid) == worker.NICENESS
            if shutil.which("ionice"):
                shown = subprocess.run(  # noqa: ASYNC221 - a test may wait
                    ["ionice", "-p", str(pid)], check=True, capture_output=True, text=True
                )
                assert shown.stdout.strip() == "best-effort: prio 7"
            first = await started.run_pass()
            git(repo, "commit", "--quiet", "--allow-empty", "--message", "two")
            return pid, [first, await started.run_pass()]
        finally:
            started.stop()

    pid, done = asyncio.run(passes())
    assert done == [Done(0, 1, 0, 1, 0), Done(1, 1, 0, 1, 0)]
    assert not _alive(pid)


def _gone(pid: int) -> bool:
    """Whether `pid` ended and was reaped, within a few seconds: init reaps an orphan soon."""
    for _ in range(100):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except FileNotFoundError:
            return True
        if state == "Z" and not _alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.usefixtures("repo")
def test_stopping_ends_the_git_a_pass_runs(paths: Paths, slow_git: SlowGit) -> None:
    hang, started = slow_git.hang, slow_git.started

    async def stopped_in_a_pass() -> int:
        running = await Worker.started(paths)
        hang.touch()
        task = asyncio.ensure_future(running.run_pass())
        try:
            while not started.exists():
                assert not task.done(), task.result()
                await asyncio.sleep(0.01)
            return int(started.read_text())
        finally:
            running.stop()
            task.cancel()  # as the Watcher does when stopping
            await asyncio.gather(task, return_exceptions=True)

    assert _gone(asyncio.run(stopped_in_a_pass()))


@pytest.mark.usefixtures("paths")
def test_a_failed_pass_is_reported(paths: Paths) -> None:
    async def failed() -> Done | PassFailed:
        started = await Worker.started(paths)
        try:
            return await started.run_pass()
        finally:
            started.stop()

    message = "hephaistos is not set up on this machine; run `hephaistos setup`"
    assert asyncio.run(failed()) == PassFailed(message)


@pytest.mark.usefixtures("repo")
def test_a_killed_worker_is_reported(paths: Paths) -> None:
    async def killed() -> None:
        started = await Worker.started(paths)
        assert started.pid is not None
        signal_own(started.pid, signal.SIGKILL)
        try:
            with pytest.raises(WorkerDiedError, match="killed by SIGKILL"):
                await started.run_pass()
        finally:
            started.stop()

    asyncio.run(killed())


def test_a_busy_database_is_retried(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "BUSY_RETRY_DELAYS", (0.0, 0.0, 0.0))
    attempts: list[int] = []

    def busy(_: Paths) -> observer.Result:
        attempts.append(1)
        if len(attempts) < 3:
            raise DatabaseBusyError(5)
        return observer.Result([], 2, 0, 3, 1)

    monkeypatch.setattr(observer, "observe", busy)

    def no_terminals(_: Paths) -> terminals.Result:
        return terminals.Result(None)

    monkeypatch.setattr(terminals, "observe", no_terminals)
    assert worker.observed(paths) == Done(0, 2, 3, 1, 0)
    attempts.clear()

    def always_busy(_: Paths) -> observer.Result:
        attempts.append(1)
        raise DatabaseBusyError(5)

    monkeypatch.setattr(observer, "observe", always_busy)
    done = worker.observed(paths)
    assert len(attempts) == 4
    assert isinstance(done, Done)
    [problem] = done.problems
    assert problem.startswith("clones not observed: the database stayed busy")


def test_terminals_not_observed_are_a_problem_of_the_pass(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def clones(_: Paths) -> observer.Result:
        return observer.Result([], 2, 0, 3, 1, ("worktree /w skipped: its path is not UTF-8",))

    found = terminals.Result(None, "tmux did not answer within 10 s")

    def unanswered(_: Paths) -> terminals.Result:
        return found

    monkeypatch.setattr(observer, "observe", clones)
    monkeypatch.setattr(terminals, "observe", unanswered)
    assert worker.observed(paths).problems == (  # type: ignore[union-attr]
        "worktree /w skipped: its path is not UTF-8",
        "terminals not observed: tmux did not answer within 10 s",
    )
    found = terminals.Result(None)  # no Terminals here: no news
    assert worker.observed(paths) == Done(
        0, 2, 3, 1, 0, 0, ("worktree /w skipped: its path is not UTF-8",)
    )


def test_terminals_failing_leave_the_clones_observed(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "BUSY_RETRY_DELAYS", (0.0, 0.0, 0.0))
    passes: list[str] = []

    def clones(_: Paths) -> observer.Result:
        passes.append("clones")
        return observer.Result([], 2, 0, 3, 1)

    def busy(_: Paths) -> terminals.Result:
        passes.append("terminals")
        if passes.count("terminals") < 3:
            raise DatabaseBusyError(5)
        return terminals.Result(None)

    monkeypatch.setattr(observer, "observe", clones)
    monkeypatch.setattr(terminals, "observe", busy)
    assert worker.observed(paths) == Done(0, 2, 3, 1, 0)
    assert passes == ["clones", "terminals", "terminals", "terminals"]  # git once

    def broken(_: Paths) -> terminals.Result:
        raise ValueError("bad")

    monkeypatch.setattr(terminals, "observe", broken)
    done = worker.observed(paths)
    assert isinstance(done, Done)
    assert (done.observed, done.problems) == (
        2,
        ("terminals not observed: unexpected ValueError: bad",),
    )


def test_clones_failing_leave_the_terminals_observed(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    observed: list[str] = []

    def broken(_: Paths) -> observer.Result:
        raise KeyError("x")

    def found(_: Paths) -> terminals.Result:
        observed.append("terminals")
        return terminals.Result(Changes(open=2, added=0, ended=0, closed=0, lost=0))

    monkeypatch.setattr(observer, "observe", broken)
    monkeypatch.setattr(terminals, "observe", found)
    assert worker.observed(paths) == Done(
        0, 0, 0, 0, 0, 2, ("clones not observed: unexpected KeyError: 'x'",)
    )
    assert observed == ["terminals"]

    def failing(_: Paths) -> terminals.Result:
        raise HephaistosError("tmux is gone")

    monkeypatch.setattr(terminals, "observe", failing)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        assert worker.observed(paths) == PassFailed("unexpected KeyError: 'x'", ANY)  # both failed
    assert [record.getMessage() for record in caplog.records] == [
        "terminals not observed: tmux is gone"  # the pass says the failure of the Clones
    ]


def test_both_failing_log_that_of_the_terminals_with_its_traceback(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_: Paths) -> observer.Result:
        raise KeyError("x")

    def unexpected(_: Paths) -> terminals.Result:
        raise ValueError("bad")

    monkeypatch.setattr(observer, "observe", broken)
    monkeypatch.setattr(terminals, "observe", unexpected)
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        assert worker.observed(paths) == PassFailed("unexpected KeyError: 'x'", ANY)
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    said, traceback = record.getMessage().split("\n", 1)
    assert said == "terminals not observed: unexpected ValueError: bad"
    assert "Traceback" in traceback
    assert "ValueError: bad" in traceback


def test_an_unexpected_error_comes_with_its_traceback(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: Paths) -> observer.Result:
        raise KeyError("x")

    monkeypatch.setattr(observer, "observe", broken)
    failed = worker.observed(paths)
    assert isinstance(failed, PassFailed)
    assert failed.message == "unexpected KeyError: 'x'"
    assert failed.details is not None
    assert "Traceback" in failed.details


@pytest.mark.usefixtures("repo")
def test_logs_as_the_daemon_does(paths: Paths, capfd: pytest.CaptureFixture[str]) -> None:
    async def passed() -> int | None:
        started = await Worker.started(paths)
        try:
            await started.run_pass()
        finally:
            started.stop()
        return started.pid

    logs.start(logs.Setup(paths.state_dir, "daemon", logging.DEBUG, shown=True))
    try:
        pid = asyncio.run(passed())
    finally:
        logs.stop()
    assert f"DEBUG daemon[{pid}] git " in capfd.readouterr().err


def test_a_failing_ionice_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lowered: list[tuple[int, int, int]] = []

    def setpriority(which: int, who: int, priority: int) -> None:  # not for this process
        lowered.append((which, who, priority))

    monkeypatch.setattr(os, "setpriority", setpriority)
    monkeypatch.setenv("PATH", str(tmp_path))  # no ionice
    caplog.set_level(logging.WARNING)
    worker._lower_priority()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage] - as the worker starts
    assert lowered == [(os.PRIO_PROCESS, 0, worker.NICENESS)]
    assert "git runs at normal I/O priority: ionice failed: " in caplog.text


@pytest.mark.tmux
def test_a_daemon_started_in_a_terminal_is_left_of_none(
    paths: Paths,
    repo: Path,
    keeper: TmuxKeeper,
    monkeypatch: pytest.MonkeyPatch,
    spawned: Spawn,
) -> None:
    """Its Watcher, a process of its own, started where `HEPHAISTOS_TERMINAL` names a Terminal,
    as the Daemon was, counts neither itself nor the Daemon, which its status file names, nor
    what the Daemon started.

    This process runs the Worker, as the Daemon does, so the status file names it.
    Its children carry the variable, e.g. the resource tracker of `multiprocessing`; `sleep` stands
    for another that the Daemon started, e.g. a tmux client.
    """
    api = actions.create(paths, repo, name="api", keeper=keeper)
    actions.create(paths, repo, name="web", keeper=keeper)  # so that its server runs on
    named = {**os.environ, TERMINAL_VARIABLE: str(api.id)}
    spawned(["sleep", "60"], env=named)
    status.write(paths.state_dir, Status(os.getpid(), "0.1.0", datetime.now(UTC)))
    monkeypatch.setenv(TERMINAL_VARIABLE, str(api.id))
    subprocess.run([keeper.binary, "-L", keeper.socket, "kill-session", "-t", "api"], check=True)

    async def one_pass() -> Done | PassFailed:
        started = await Worker.started(paths)
        try:
            return await started.run_pass()
        finally:
            started.stop()

    assert isinstance(asyncio.run(one_pass()), Done)
    with read_session(paths) as session:
        assert [found.name for found in state.on_this_machine(session)] == ["web"]
