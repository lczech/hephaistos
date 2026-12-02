import asyncio
import itertools
import logging
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from multiprocessing.connection import Connection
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
from hephaistos.core.utils import logs, processes
from hephaistos.core.utils.errors import DatabaseBusyError, HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status
from hephaistos.daemon.status import Status
from hephaistos.daemon.watcher import worker
from hephaistos.daemon.watcher.worker import Done, PassFailed, Worker, WorkerDiedError
from support import (
    Reaped,
    SlowGit,
    Spawn,
    eventually,
    git,
    process_state,
    shell_script,
    signal_own,
)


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
                    ["ionice", "-p", str(pid)], check=True, capture_output=True, encoding="utf-8"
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
        state = process_state(pid)
        if state == "" or (state == "Z" and not _alive(pid)):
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
            return int(started.read_text(encoding="utf-8"))
        finally:
            running.stop()
            task.cancel()  # as the Watcher does when stopping
            await asyncio.gather(task, return_exceptions=True)

    assert _gone(asyncio.run(stopped_in_a_pass()))


async def _in_a_pass(
    paths: Paths, slow_git: SlowGit
) -> tuple[Worker, asyncio.Future[Done | PassFailed]]:
    """A worker, and a pass of it that waits for a SlowGit, once that sleeps."""
    running = await Worker.started(paths)
    slow_git.hang.touch()
    task = asyncio.ensure_future(running.run_pass())
    while not slow_git.started.exists():
        assert not task.done(), task.result()
        await asyncio.sleep(0.01)
    return running, task


async def _ended(task: asyncio.Future[Done | PassFailed]) -> None:
    task.cancel()  # as the Watcher does when stopping
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.usefixtures("repo")
def test_stopping_ends_a_git_that_ignores_sigterm_with_what_it_started(
    paths: Paths, slow_git: SlowGit
) -> None:
    """Killed by the worker once the grace ended, in a pass. That the worker then ends by
    itself, rather than killed by the Daemon, `test_a_worker_between_passes_ends_by_itself...`
    checks with a short grace, which a worker started so cannot be given."""
    slow_git.stubborn.touch()

    async def stopped_in_a_pass() -> float:
        running, task = await _in_a_pass(paths, slow_git)
        started = time.monotonic()
        try:
            running.stop()
        finally:
            await _ended(task)
        return time.monotonic() - started

    assert asyncio.run(stopped_in_a_pass()) >= processes.STOP_GRACE
    assert _gone(int(slow_git.started.read_text(encoding="utf-8")))
    assert _gone(int(slow_git.child.read_text(encoding="utf-8")))


@pytest.mark.usefixtures("repo")
def test_a_worker_sent_sigterm_ends_its_gits_then_itself(paths: Paths, slow_git: SlowGit) -> None:
    """As the Daemon, systemd or a user may send it."""

    async def stopped_in_a_pass() -> int | None:
        running, task = await _in_a_pass(paths, slow_git)
        try:
            assert running.pid is not None
            signal_own(running.pid, signal.SIGTERM)
            with pytest.raises(WorkerDiedError, match=r"killed by signal 15 \(SIGTERM\)"):
                await task
        finally:
            running.stop()
            await _ended(task)
        return running._process.exitcode  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    assert asyncio.run(stopped_in_a_pass()) == -signal.SIGTERM
    assert _gone(int(slow_git.started.read_text(encoding="utf-8")))


@pytest.mark.usefixtures("repo")
def test_sigint_ends_a_stopping_worker_in_a_pass_at_once(paths: Paths, slow_git: SlowGit) -> None:
    """Killing its gits without waiting out their grace, as the Daemon at a second signal; a
    second SIGTERM before it, as from systemd, changes nothing."""
    slow_git.stubborn.touch()

    async def stopped_in_a_pass() -> float:
        running, task = await _in_a_pass(paths, slow_git)
        try:
            assert running.pid is not None
            signal_own(running.pid, signal.SIGTERM)
            while not slow_git.termed.exists():  # the first handled: the gits asked to stop
                assert not task.done(), task.result()
                await asyncio.sleep(0.01)
            signal_own(running.pid, signal.SIGTERM)
            started = time.monotonic()
            signal_own(running.pid, signal.SIGINT)
            with pytest.raises(WorkerDiedError, match=r"killed by signal 2 \(SIGINT\)"):
                await task
            return time.monotonic() - started
        finally:
            running.stop()
            await _ended(task)

    assert asyncio.run(stopped_in_a_pass()) < processes.STOP_GRACE
    assert _gone(
        int(slow_git.started.read_text(encoding="utf-8"))
    )  # killed by the worker, not left
    assert _gone(int(slow_git.child.read_text(encoding="utf-8")))


#: The worker in a pass, as it observes the Clones: a thread of the pass, once the thread that
#: runs the pass waits for its result, raises the signal `argv[1]`, to itself and not to the main
#: thread, then waits until the standard input closes.
SIGNALLED_WHILE_OBSERVING = """
import multiprocessing, signal, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from hephaistos.core import config
from hephaistos.daemon.watcher import worker


def waiting(thread):  # for a result, in `Condition.wait` of `Future.result`
    frame = sys._current_frames()[thread]
    return frame.f_code.co_name == "wait" and frame.f_back.f_code.co_name == "result"


def held(running):
    while not waiting(running):
        time.sleep(0)  # lets it run
    signal.raise_signal(int(sys.argv[1]))
    sys.stdin.read()


def observed(_):
    with ThreadPoolExecutor(1) as pool:
        pool.submit(int).result()  # the thread started, which `start` waits for too
        pool.submit(held, threading.get_ident()).result()


worker.observed = observed
ours, theirs = multiprocessing.Pipe()
ours.send("observe")
worker._serve(theirs, None, config.DEFAULTS, None)
"""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_that_a_thread_of_a_pass_catches_ends_the_worker_before_the_pass(
    spawned: Spawn, number: signal.Signals
) -> None:
    """Linux gives a signal sent to the worker to any of its threads; Python runs the handler in
    the main thread, which waits for no pass, and so runs it at once."""
    process = spawned(
        [sys.executable, "-c", SIGNALLED_WHILE_OBSERVING, str(int(number))],
        stdin=subprocess.PIPE,
        encoding="utf-8",
    )
    assert process.stdin is not None
    try:
        assert process.wait(10) == -number  # the pass still waiting
    finally:
        process.stdin.close()


@pytest.mark.usefixtures("repo")
def test_a_worker_killed_in_a_pass_is_reported_and_leaves_its_gits(
    paths: Paths, slow_git: SlowGit, reaped: Reaped
) -> None:
    """SIGKILL leaves it no time to stop its gits, each in a group of its own: under systemd
    the cgroup ends them as the Daemon stops; here, the test does."""
    slow_git.stubborn.touch()

    async def killed_in_a_pass() -> list[int]:
        running, task = await _in_a_pass(paths, slow_git)
        gits = [
            int(slow_git.started.read_text(encoding="utf-8")),
            int(slow_git.child.read_text(encoding="utf-8")),
        ]
        reaped.extend(gits)
        try:
            assert running.pid is not None
            signal_own(running.pid, signal.SIGKILL)
            with pytest.raises(WorkerDiedError, match=r"killed by signal 9 \(SIGKILL\)"):
                await task
        finally:
            running.stop()
            await _ended(task)
        return gits

    gits = asyncio.run(killed_in_a_pass())
    assert all(process_state(pid) not in {"", "Z"} for pid in gits)  # left running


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
            with pytest.raises(WorkerDiedError, match=r"killed by signal 9 \(SIGKILL\)"):
                await started.run_pass()
        finally:
            started.stop()

    asyncio.run(killed())


@pytest.mark.usefixtures("repo")
def test_a_worker_killed_by_a_signal_with_no_name_is_reported(paths: Paths) -> None:
    unnamed = signal.SIGRTMIN + 1  # realtime: Python names only the first and the last

    async def killed() -> None:
        started = await Worker.started(paths)
        assert started.pid is not None
        signal_own(started.pid, unnamed)
        try:
            with pytest.raises(WorkerDiedError, match=rf"^killed by signal {unnamed}$"):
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
    assert problem.startswith("clones not observed: the database is locked")


def test_terminals_not_observed_are_a_problem_of_the_pass(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def clones(_: Paths) -> observer.Result:
        return observer.Result([], 2, 0, 3, 1, ("worktree /w skipped: its path is not UTF-8",))

    found = terminals.Result(None, "tmux timed out after 10 s")

    def unanswered(_: Paths) -> terminals.Result:
        return found

    monkeypatch.setattr(observer, "observe", clones)
    monkeypatch.setattr(terminals, "observe", unanswered)
    assert worker.observed(paths).problems == (  # type: ignore[union-attr]
        "worktree /w skipped: its path is not UTF-8",
        "terminals not observed: tmux timed out after 10 s",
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
    with caplog.at_level(logging.WARNING, logger=worker.log.name):
        assert worker.observed(paths) == PassFailed("unexpected KeyError: 'x'", ANY)  # both failed
    assert [r.getMessage() for r in caplog.records if r.name == worker.log.name] == [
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
    with caplog.at_level(logging.WARNING, logger=worker.log.name):
        assert worker.observed(paths) == PassFailed("unexpected KeyError: 'x'", ANY)
    [record] = [r for r in caplog.records if r.name == worker.log.name]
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


#: A process as the worker is between two passes: its signal handlers, a group of a git that
#: ignores SIGTERM, its pid in the file `argv[1]`, and a thread waiting on a pipe, as the main
#: thread waits for signals.
BETWEEN_PASSES = """
import os, signal, sys
from hephaistos.core.utils import processes
from hephaistos.daemon.watcher import worker
processes.STOP_GRACE = float(sys.argv[2])
signal.signal(signal.SIGTERM, worker._on_sigterm)
signal.signal(signal.SIGINT, worker._on_sigint)
stays = "trap '' TERM; echo $$ > " + sys.argv[1] + "; exec sleep 30"
kept = processes.started(["sh", "-c", stays])  # kept: once collected, its group is stopped
kept.__enter__()
waiting, _ = os.pipe()
print("ready", flush=True)
worker._off_the_main_thread(lambda: os.read(waiting, 1))
"""


def _between_passes(
    spawned: Spawn, tmp_path: Path, reaped: Reaped, grace: float
) -> tuple[subprocess.Popen[str], int]:
    """A process as the worker between two passes (BETWEEN_PASSES), and the pid of its git."""
    pid_file = tmp_path / "git.pid"
    process = spawned(
        [sys.executable, "-c", BETWEEN_PASSES, str(pid_file), str(grace)],
        stdout=subprocess.PIPE,
        encoding="utf-8",
    )
    assert process.stdout is not None
    assert process.stdout.readline() == "ready\n"
    git = int(eventually(lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8")))
    reaped.append(git)
    return process, git


def test_a_worker_between_passes_ends_by_itself_once_its_gits_stopped(
    spawned: Spawn, tmp_path: Path, reaped: Reaped
) -> None:
    """The thread that stopped them raises SIGTERM again, whose handler then ends it."""
    process, git_pid = _between_passes(spawned, tmp_path, reaped, grace=0.3)
    signal_own(process.pid, signal.SIGTERM)
    signal_own(process.pid, signal.SIGTERM)  # as systemd and the Daemon both send one
    assert process.wait(10) == -signal.SIGTERM
    assert _gone(git_pid)


#: A worker that gets SIGTERM, and SIGTERM again at the step `step` of what its handler runs, in
#: a process forked for each step in turn: its stopping thread held until the handler returned,
#: so that the process ends by none of its steps but the one signalled, and the handler tells how
#: many steps it took. Steps may differ between processes, e.g. as the thread started waits for
#: its start or not; each takes all its own. Prints how the first step not ended by SIGTERM
#: ended (-9: killed after 10 s), or that the steps ran out. Untraced, the second SIGTERM comes
#: at a given step only by chance.
EVERY_STEP = """
import os, select, signal, sys, threading
from hephaistos.daemon.watcher import worker

stops = worker.processes.stop_all
handled = threading.Event()


def held():
    handled.wait()
    stops()


worker.processes.stop_all = held


def again_at(step):
    counted, told = os.pipe()
    pid = os.fork()
    if pid == 0:
        seen = 0

        def traced(frame, event, arg):
            nonlocal seen
            if event == "line" and (seen := seen + 1) == step:
                signal.raise_signal(signal.SIGTERM)  # runs the handler here, within itself
            return traced

        def first(number, frame):
            signal.signal(number, worker._on_sigterm)
            sys.settrace(traced)
            try:
                worker._on_sigterm(number, frame)
            finally:
                sys.settrace(None)
            os.write(told, str(seen).encode())
            handled.set()

        signal.signal(signal.SIGTERM, first)
        signal.raise_signal(signal.SIGTERM)
        worker._off_the_main_thread(lambda: os.read(os.pipe()[0], 1))  # between passes
        os._exit(1)
    os.close(told)
    with os.fdopen(os.pidfd_open(pid), "rb") as ending:
        if not select.select([ending], [], [], 10)[0]:
            os.kill(pid, signal.SIGKILL)
    ended = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    with os.fdopen(counted, "rb") as reading:
        return int(reading.read() or 0), ended


step = 1
while True:
    steps, ended = again_at(step)
    if ended != -signal.SIGTERM:
        print(f"step {step}: {ended}")
        break
    if steps < step:  # not reached: none after it either
        print("out of steps")
        break
    step += 1
"""


def test_a_worker_ends_by_sigterm_whichever_step_of_its_handler_the_next_one_comes_at(
    spawned: Spawn,
) -> None:
    """Each step of the handler, and of what it calls, may be where the next SIGTERM runs it
    again: one from systemd may follow one from the Daemon at once."""
    process = spawned([sys.executable, "-c", EVERY_STEP], stdout=subprocess.PIPE, encoding="utf-8")
    out, _ = process.communicate(timeout=60)
    assert out == "out of steps\n"


def test_sigint_kills_the_gits_of_a_stopping_worker_at_once(
    spawned: Spawn, tmp_path: Path, reaped: Reaped
) -> None:
    """As the Daemon at its second signal, whether or not the worker was asked to stop."""
    for asked in (False, True):
        (tmp_path / str(asked)).mkdir()
        process, git_pid = _between_passes(spawned, tmp_path / str(asked), reaped, grace=30)
        if asked:
            signal_own(process.pid, signal.SIGTERM)
        started = time.monotonic()
        signal_own(process.pid, signal.SIGINT)
        assert process.wait(10) == -signal.SIGINT
        assert _gone(git_pid)
        assert time.monotonic() - started < 10  # not the grace of 30 s


def test_cancelling_a_starting_worker_keeps_the_event_loop_going(
    paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """Its stop, which waits for what it runs, here an ionice that ignores SIGTERM, runs in a
    thread: the Daemon goes on, e.g. stopping its own gits at the same time."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "ionice.pid"
    shell_script(bin_dir / "ionice", f"trap '' TERM; echo $$ > {pid_file}; exec sleep 30")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    async def cancelled() -> list[float]:
        task = asyncio.ensure_future(Worker.started(paths))
        while not pid_file.exists():
            assert not task.done()
            await asyncio.sleep(0.01)
        reaped.append(int(eventually(lambda: pid_file.read_text(encoding="utf-8"))))
        beats: list[float] = []

        async def beat() -> None:
            while True:
                beats.append(time.monotonic())
                await asyncio.sleep(0.05)

        beating = asyncio.ensure_future(beat())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        beating.cancel()
        return beats

    beats = asyncio.run(cancelled())
    assert len(beats) > 2
    assert max(later - earlier for earlier, later in itertools.pairwise(beats)) < 1


class _Ended:
    """Stands in for the process of a worker that ended."""

    pid = None
    exitcode = 0

    def join(self, timeout: float | None = None) -> None:
        del timeout


def _message(reply: object) -> bytes:
    """The bytes that carry `reply` through a pipe of `multiprocessing`, as the worker sends it."""
    sending, receiving = multiprocessing.Pipe()
    with sending, receiving:
        sending.send(reply)
        chunks: list[bytes] = []
        while receiving.poll():
            chunks.append(os.read(receiving.fileno(), 1 << 20))
    return b"".join(chunks)


class _Watched:
    """Stands in for the pipe of a worker, telling when a read of a reply began and ended."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self.entered = threading.Event()
        self.returned = threading.Event()

    def recv(self) -> object:
        self.entered.set()
        try:
            return self._connection.recv()
        finally:
            self.returned.set()

    def close(self) -> None:
        self._connection.close()


#: How long a step of these tests may take before the test fails; never waited for otherwise.
_BOUND = 10


def test_a_reply_that_comes_in_parts_keeps_the_event_loop_going() -> None:
    """The Daemon reads a reply in a thread: a worker may pause in the middle of one, e.g. a
    traceback larger than a pipe takes at once."""
    reply = PassFailed("unexpected ValueError", "x" * 50_000)
    message = _message(reply)
    ours, theirs = multiprocessing.Pipe()
    watched = _Watched(ours)
    started = Worker(_Ended(), watched)  # pyright: ignore[reportArgumentType]
    heard = threading.Event()  # the event loop ran on while the read waited

    def rest() -> None:
        """Writes the rest once the event loop ran on, or after _BOUND if it is held."""
        watched.entered.wait(_BOUND)
        heard.wait(_BOUND)
        os.write(theirs.fileno(), message[1000:])

    writing = threading.Thread(target=rest)

    async def received() -> tuple[bool, object]:
        os.write(theirs.fileno(), message[:1000])
        writing.start()
        receiving = asyncio.ensure_future(started._received())  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        assert await asyncio.to_thread(watched.entered.wait, _BOUND)
        # A read on the event loop would hold it until the reply was whole.
        whole = watched.returned.is_set()
        heard.set()
        return whole, await receiving

    try:
        assert asyncio.run(received()) == (False, reply)
    finally:
        heard.set()
        if writing.ident is not None:  # started
            writing.join()
        theirs.close()
        started.stop()


def test_stopping_a_worker_ends_the_read_of_a_reply_cut_short() -> None:
    """Before the pipe closes, so that the read cannot reach a file that takes its descriptor."""
    running = set(threading.enumerate())
    ours, theirs = multiprocessing.Pipe()
    watched = _Watched(ours)
    started = Worker(_Ended(), watched)  # pyright: ignore[reportArgumentType]

    async def cancelled() -> None:
        receiving = asyncio.ensure_future(started._received())  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        assert await asyncio.to_thread(watched.entered.wait, _BOUND)
        receiving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await receiving

    asyncio.run(cancelled())
    assert not watched.returned.is_set()  # cancelled within the read
    theirs.close()  # as the worker ends
    started.stop()
    assert watched.returned.is_set()
    assert [found.name for found in threading.enumerate() if found not in running] == []
