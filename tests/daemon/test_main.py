import asyncio
import dataclasses
import functools
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from hephaistos.core import config
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.events import events
from hephaistos.core.registry import machines
from hephaistos.core.state import terminals as terminal_state
from hephaistos.core.terminals import actions as terminal_actions
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import processes
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import main, status
from hephaistos.daemon.checks import check_json
from hephaistos.daemon.errors import EX_CONFIG
from hephaistos.daemon.server import token
from hephaistos.daemon.status import Checked, PassStatus, ServerStatus, Status
from hephaistos.daemon.watcher.watcher import STOPPING, Watcher
from hephaistos.daemon.watcher.worker import Done, PassFailed, Worker, WorkerDiedError
from support import SlowGit, Spawn, eventually, git, kill_server, logged, process_state

WAIT = 20.0  # seconds a test waits for the Daemon at most


class Crashing:
    """A part that crashes twice, then runs until cancelled."""

    name = "crashing"

    def __init__(self) -> None:
        self.runs = 0
        self.steady = asyncio.Event()

    async def run(self) -> None:
        self.runs += 1
        if self.runs <= 2:
            raise RuntimeError(self.runs)
        self.steady.set()
        await asyncio.Event().wait()

    def kill(self) -> None:
        pass


def test_crashed_parts_restart_ever_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(main, "FIRST_RESTART_DELAY", 0.01)
    part = Crashing()

    async def restarted() -> None:
        task = asyncio.create_task(main.keep_running(part))
        await asyncio.wait_for(part.steady.wait(), WAIT)
        task.cancel()

    caplog.set_level(logging.INFO)
    asyncio.run(restarted())
    assert part.runs == 3
    assert [record.getMessage() for record in caplog.records] == [
        "crashing crashed",
        "restarting crashing in 0.01 s",
        "crashing crashed",
        "restarting crashing in 0.02 s",
    ]
    assert caplog.records[0].exc_info is not None


def test_restart_delays_stop_growing_and_start_again_once_steady(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(main, "FIRST_RESTART_DELAY", 0.01)
    monkeypatch.setattr(main, "MAX_RESTART_DELAY", 0.04)
    now = [0.0]  # what the Daemon takes for time.monotonic(); the event loop keeps the real one
    monkeypatch.setattr(main, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    runs = 0
    steady = asyncio.Event()

    class Part:
        name = "crashing"

        async def run(self) -> None:
            nonlocal runs
            runs += 1
            if runs == 6:
                now[0] += main.STEADY_TIME  # ran steadily, then crashed
            if runs <= 6:
                raise RuntimeError(runs)
            steady.set()
            await asyncio.Event().wait()

        def kill(self) -> None:
            pass

    async def restarted() -> None:
        task = asyncio.create_task(main.keep_running(Part()))
        await asyncio.wait_for(steady.wait(), WAIT)
        task.cancel()

    caplog.set_level(logging.INFO)
    asyncio.run(restarted())
    messages = [record.getMessage() for record in caplog.records]
    delays = [message for message in messages if message.startswith("restarting")]
    assert delays == [
        f"restarting crashing in {delay} s" for delay in (0.01, 0.02, 0.04, 0.04, 0.04, 0.01)
    ]


@pytest.mark.usefixtures("repo")
def test_watcher_replaces_a_dead_worker(paths: Paths) -> None:
    config.activate(dataclasses.replace(config.DEFAULTS, watcher=config.Watcher(interval=1.0)))
    reported: list[PassStatus] = []

    async def watched() -> None:
        watcher = Watcher(paths, reported.append)
        task = asyncio.create_task(watcher.run())
        while len(reported) < 3:
            if len(reported) == 1:
                watcher.kill()
            await asyncio.sleep(0.05)
        task.cancel()
        await watcher.stop()

    asyncio.run(asyncio.wait_for(watched(), WAIT))
    assert [done.error for done in reported[:3]] == [
        None,
        "the worker died: killed by signal 2 (SIGINT)",
        None,
    ]


def test_a_worker_dying_at_start_fails_the_pass(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dying(_: Paths) -> Worker:
        raise WorkerDiedError("exit code 1")  # as with code that fails to import

    monkeypatch.setattr(Worker, "started", dying)
    reported: list[PassStatus] = []
    outcome = asyncio.run(Watcher(paths, reported.append).observe("api"))
    assert outcome == PassFailed("the worker died: exit code 1")
    assert [done.error for done in reported] == ["the worker died: exit code 1"]


DONE = Done(events=0, observed=1, worktrees=0, updated=0, skipped=0)


class Passes:
    """Stands in for the worker: each pass waits until released, and is counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = 0
        self.release = asyncio.Event()
        monkeypatch.setattr(Watcher, "_worker_pass", self._method())

    def _method(self) -> Callable[[Watcher], Awaitable[Done | PassFailed]]:
        """`_pass` as a method of the Watcher."""

        def method(_: Watcher) -> Awaitable[Done | PassFailed]:
            return self._pass()

        return method

    async def _pass(self) -> Done | PassFailed:
        self.started += 1
        await self.release.wait()
        return DONE


def test_a_passes_problems_last_until_a_pass_without(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = [
        dataclasses.replace(DONE, problems=("terminals not observed: tmux is gone",)),
        PassFailed("disk full"),
        DONE,
    ]

    async def next_outcome(_: Watcher) -> Done | PassFailed:
        return outcomes.pop(0)

    monkeypatch.setattr(Watcher, "_worker_pass", next_outcome)
    reported: list[PassStatus] = []

    async def requested() -> None:
        watcher = Watcher(paths, reported.append)
        for _ in range(3):
            await watcher.observe("api")
        await watcher.stop()

    asyncio.run(asyncio.wait_for(requested(), WAIT))
    assert [(done.error, done.problems) for done in reported] == [
        (None, ("terminals not observed: tmux is gone",)),
        ("disk full", ()),
        (None, ()),
    ]


def test_requests_share_the_pass_after_the_running_one(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, "hephaistos.daemon.watcher")
    passes = Passes(monkeypatch)
    reported: list[PassStatus] = []

    async def requested() -> None:
        watcher = Watcher(paths, reported.append)
        first = asyncio.create_task(watcher.observe("api"))
        await asyncio.sleep(0.01)
        assert passes.started == 1
        later = [asyncio.create_task(watcher.observe("api")) for _ in range(3)]
        await asyncio.sleep(0.01)
        assert passes.started == 1  # they wait for the running pass to end
        passes.release.set()
        assert await first is DONE
        assert [await task for task in later] == [DONE] * 3
        assert passes.started == 2  # one more, for all three
        await watcher.stop()

    asyncio.run(asyncio.wait_for(requested(), WAIT))
    assert [done.trigger for done in reported] == ["api", "api"]
    assert [getattr(record, "trigger", None) for record in caplog.records] == ["api", "api"]


def test_passes_are_logged_by_what_they_did(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outcomes = [
        DONE,
        dataclasses.replace(DONE, events=2),
        PassFailed("boom", "Traceback (most recent call last): ..."),
    ]

    async def next_outcome(_: Watcher) -> Done | PassFailed:
        return outcomes.pop(0)

    monkeypatch.setattr(Watcher, "_worker_pass", next_outcome)
    caplog.set_level(logging.DEBUG, "hephaistos.daemon.watcher")

    async def observed() -> None:
        watcher = Watcher(paths, lambda _: None)
        for _ in range(3):
            await watcher.observe("api")

    asyncio.run(observed())
    logged_passes = [
        (record.levelno, record.getMessage(), getattr(record, "error", None))
        for record in caplog.records
    ]
    assert logged_passes == [
        (logging.DEBUG, "pass: 0 events", None),
        (logging.INFO, "pass: 2 events", None),
        (logging.ERROR, "pass failed: boom", "Traceback (most recent call last): ..."),
    ]


def test_the_timer_counts_from_any_pass(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    config.activate(dataclasses.replace(config.DEFAULTS, watcher=config.Watcher(interval=1.0)))
    passes = Passes(monkeypatch)
    passes.release.set()
    ended: list[tuple[float, str]] = []
    third = asyncio.Event()

    def report(done: PassStatus) -> None:
        ended.append((time.monotonic(), done.trigger))
        if len(ended) == 3:
            third.set()

    async def watched() -> None:
        watcher = Watcher(paths, report)
        timer = asyncio.create_task(watcher.run())
        await asyncio.sleep(0.5)
        await watcher.observe("api")
        await third.wait()
        timer.cancel()
        await watcher.stop()

    asyncio.run(asyncio.wait_for(watched(), WAIT))
    assert [trigger for _, trigger in ended[:3]] == ["watcher", "api", "watcher"]
    assert ended[2][0] - ended[1][0] >= 1.0  # not 0.5 s, as from the timer's own pass


def test_a_pass_cut_short_by_stopping(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    passes = Passes(monkeypatch)

    async def stopped() -> None:
        watcher = Watcher(paths, lambda _: None)
        request = asyncio.create_task(watcher.observe("api"))
        left = asyncio.create_task(watcher.observe("api"))
        await asyncio.sleep(0.01)
        left.cancel()  # the request itself, not the pass
        with pytest.raises(asyncio.CancelledError):
            await left
        await watcher.stop()
        assert await request is STOPPING
        assert await watcher.observe("api") is STOPPING  # none after stopping

    asyncio.run(asyncio.wait_for(stopped(), WAIT))
    assert passes.started == 1


def _daemon(
    spawned: Spawn, *args: str, port: int | None = None, interval: int = 1
) -> subprocess.Popen[str]:
    """`hephaistos daemon run` in a new process, passing every `interval` seconds; with a
    Server on `port`, else none."""
    server = (
        {"HEPHAISTOS_SERVER_ENABLED": "false"}
        if port is None
        else {"HEPHAISTOS_SERVER_PORT": str(port)}
    )
    return spawned(
        [
            sys.executable,
            "-c",
            "from hephaistos.cli.main import run; run()",
            "daemon",
            "run",
            *args,
        ],
        # As the tests' stub of systemd answers: no real `hostnamectl` in the Daemon either.
        env=os.environ
        | {"HEPHAISTOS_WATCHER_INTERVAL": str(interval), "HEPHAISTOS_MACHINE_CHASSIS": "laptop"}
        | server,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )


type Daemons = Callable[..., subprocess.Popen[str]]


@pytest.fixture
def daemons(spawned: Spawn) -> Daemons:
    """Starts Daemons as `_daemon` does; after the test, `spawned` kills any still running, e.g.
    one stuck while stopping."""
    return functools.partial(_daemon, spawned)


def _running(paths: Paths, daemon: subprocess.Popen[str]) -> Status | None:
    """The Daemon's status, once its Watcher has reported its first pass."""
    found = status.read(paths.state_dir)
    if found is None or found.pid != daemon.pid or found.watcher is None:
        return None
    return found


def _messages(paths: Paths) -> list[object]:
    """The Daemon's log records, by their message."""
    return [record["message"] for record in logged(paths) if record["process"] == "daemon"]


def test_observes_until_stopped(paths: Paths, repo: Path, daemons: Daemons) -> None:
    daemon = daemons()
    try:
        assert eventually(lambda: _running(paths, daemon)).stopped_at is None
        git(repo, "commit", "--quiet", "--allow-empty", "--message", "two")

        def committed() -> bool | None:
            with read_session(paths) as session:
                kinds = [event.kind for event in events.recent(session)]
            return True if "clone.committed" in kinds else None

        eventually(committed)

        second = daemons()
        _, err = second.communicate(timeout=WAIT)
        assert second.returncode == EX_CONFIG
        assert err == f"error: a daemon is already running on this machine (pid {daemon.pid})\n"
    finally:
        daemon.send_signal(signal.SIGTERM)
        out, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert (out, err) == ("", "Running: watcher; Ctrl+C stops the daemon\n")
    stopped = status.read(paths.state_dir)
    assert stopped is not None
    assert stopped.stopped_at is not None
    messages = _messages(paths)
    assert messages[0] == "start: hephaistos daemon run"
    assert messages[1] == "running: watcher"
    assert str(messages[2]).startswith("setup: git ok: ")  # its checks, at the start
    assert "pass: 1 events" in messages
    assert messages[-2:] == ["stopped: SIGTERM", "end: ok"]
    with status.held_lock(paths.state_dir):  # released, as the worker ended too
        pass


@pytest.mark.usefixtures("repo")
def test_ctrl_c_stops_it_and_a_crash_is_noticed(paths: Paths, daemons: Daemons) -> None:
    status.write(paths.state_dir, Status(41233, "0.1.0", datetime.now(UTC)))  # never stopped
    daemon = daemons()
    eventually(lambda: _running(paths, daemon))
    daemon.send_signal(signal.SIGINT)
    daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0
    assert "the previous daemon (pid 41233) did not shut down cleanly" in _messages(paths)
    assert "stopped: SIGINT" in _messages(paths)


def _get(port: int, path: str, headers: dict[str, str], method: str = "GET") -> tuple[int, Any]:
    """The status and JSON, if any, with which the Server on `port` answers, without proxies."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{port}{path}"
    request = urllib.request.Request(url, headers=headers, method=method)
    try:
        with opener.open(request, timeout=WAIT) as response:
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def _server(paths: Paths, daemon: subprocess.Popen[str]) -> ServerStatus | None:
    """How the Daemon's Server is doing, once it listens or failed."""
    found = status.read(paths.state_dir)
    if found is None or found.pid != daemon.pid or found.server is None:
        return None
    done = found.server
    return done if done.listening or done.error else None


@pytest.mark.usefixtures("repo")
def test_serves_until_stopped(paths: Paths, daemons: Daemons) -> None:
    daemon = daemons(port=0)  # a free port, as it reports
    try:
        port = eventually(lambda: _server(paths, daemon)).port
        assert port > 0
        value = token.token(paths)
        status_code, info = _get(port, "/api/info", {"Authorization": f"Bearer {value}"})
        assert status_code == 200
        assert info["machine"]["name"] == "laptop"
        refusals = [
            _get(port, "/api/info", {}),
            _get(port, f"/api/info?token={value}", {"Authorization": "Bearer wrong"}),
            _get(port, "/api/info", {"Authorization": f"Bearer {value}", "Host": "evil.example"}),
        ]
        assert [(code, answer["error"].split(";")[0]) for code, answer in refusals] == [
            (401, "no token"),
            (401, "wrong token"),
            (400, "host evil.example not allowed: this server accepts only localhost"),
        ]
        counted = eventually(lambda: _server(paths, daemon) if _requests(paths) else None)
        assert (counted.requests, counted.refused) == (1, 3)
    finally:
        daemon.send_signal(signal.SIGTERM)
        _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert err == "Running: watcher, server; Ctrl+C stops the daemon\n"
    messages = _messages(paths)
    assert f"listening on 127.0.0.1:{port}" in messages
    assert "refused GET /api/info?token=… from 127.0.0.1: wrong token" in str(messages)
    assert value not in str(logged(paths))


def _checked(paths: Paths, after: datetime) -> Checked | None:
    """The checks the Daemon recorded, once recorded after `after`."""
    found = status.read(paths.state_dir)
    checked = None if found is None else found.checks
    return checked if checked is not None and checked.at > after else None


@pytest.mark.usefixtures("repo")
def test_records_its_checks_at_start_and_when_asked(paths: Paths, daemons: Daemons) -> None:
    daemon = daemons(port=0)
    try:
        port = eventually(lambda: _server(paths, daemon)).port
        started = eventually(lambda: _checked(paths, datetime.min.replace(tzinfo=UTC)))
        assert started.checks[0].name == "git"
        headers = {"Authorization": f"Bearer {token.token(paths)}"}
        status_code, answer = _get(port, "/api/status", headers)
        assert status_code == 200
        asked = eventually(lambda: _checked(paths, started.at))
        assert [check_json(check) for check in asked.checks] == answer["checks"]
        assert answer["daemon"]["checks"]["checks"] == answer["checks"]
    finally:
        daemon.send_signal(signal.SIGTERM)
        _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    logged_checks = [m for m in _messages(paths) if str(m).startswith("setup: git ")]
    assert len(logged_checks) == 1  # at the start; asked again, nothing changed


@pytest.mark.usefixtures("repo")
def test_stopping_closes_live_connections_first(paths: Paths, daemons: Daemons) -> None:
    daemon = daemons(port=0)
    stopping = False
    try:
        port = eventually(lambda: _server(paths, daemon)).port
        with connect(f"ws://127.0.0.1:{port}/api/live", proxy=None) as socket_:
            socket_.send(json.dumps({"token": token.token(paths)}))
            eventually(lambda: _server(paths, daemon) if _live(paths) else None)
            daemon.send_signal(signal.SIGTERM)
            stopping = True
            code = _close_code(socket_)
    finally:
        if not stopping:
            daemon.send_signal(signal.SIGTERM)
        _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert code == 1012  # service restart: the GUI tries again
    errors = [record for record in logged(paths) if record["level"] in {"ERROR", "CRITICAL"}]
    assert errors == []


def _close_code(socket_: ClientConnection) -> int | None:
    """The code with which the Server closes the connection; None if it sends none."""
    try:
        while True:
            socket_.recv(timeout=WAIT)
    except ConnectionClosed as closed:
        return None if closed.rcvd is None else closed.rcvd.code


def _live(paths: Paths) -> int:
    found = status.read(paths.state_dir)
    return 0 if found is None or found.server is None else found.server.live


def _requests(paths: Paths) -> int:
    found = status.read(paths.state_dir)
    return 0 if found is None or found.server is None else found.server.requests


@pytest.mark.usefixtures("repo")
def test_a_taken_port_fails_only_the_server(paths: Paths, daemons: Daemons) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        daemon = daemons(port=port)
        try:
            failed = eventually(lambda: _server(paths, daemon))
            eventually(lambda: _running(paths, daemon))
        finally:
            daemon.send_signal(signal.SIGTERM)
            daemon.communicate(timeout=WAIT)
    message = f"port {port} is in use; set server.port for this machine"
    assert (failed.listening, failed.error) == (False, message)
    assert f"server failed: {message}" in _messages(paths)


@pytest.mark.usefixtures("repo")
def test_observes_on_request_only(paths: Paths, daemons: Daemons) -> None:
    daemon = daemons(port=0, interval=0)
    try:
        port = eventually(lambda: _server(paths, daemon)).port
        headers = {"Authorization": f"Bearer {token.token(paths)}"}
        assert _get(port, "/api/observe", headers, method="POST") == (204, None)
        found = status.read(paths.state_dir)
        assert found is not None
        assert found.parts == ("server",)
        assert found.watcher is not None
        assert found.watcher.trigger == "api"
    finally:
        daemon.send_signal(signal.SIGTERM)
        _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert err == "Running: server; Ctrl+C stops the daemon\n"


def _listening(port: int) -> bool | None:
    """True while the Server on `port` accepts connections; None once it stopped listening."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=WAIT):
            return True
    except ConnectionRefusedError:
        return None


def _in_thread(port: int, path: str, headers: dict[str, str], method: str = "GET") -> list[Any]:
    """Sends a request from a thread; the list gets its status and JSON, or what it raised."""
    answered: list[Any] = []

    def send() -> None:
        try:
            answered.append(_get(port, path, headers, method))
        except (OSError, ValueError) as error:  # ValueError: not JSON, e.g. a request cut off
            answered.append(error)

    threading.Thread(target=send, daemon=True).start()
    return answered


@pytest.mark.usefixtures("repo")
def _git_in_the_server(paths: Paths, slow_git: SlowGit, daemon: subprocess.Popen[str]) -> int:
    """Has the Server of `daemon` run a SlowGit for a request, once it sleeps; the port."""
    port = eventually(lambda: _server(paths, daemon)).port
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    _, (clone,) = _get(port, "/api/clones", headers)
    slow_git.hang.touch()
    _in_thread(port, f"/api/changes?clone={clone['id']}", headers)  # git runs in the Server
    eventually(lambda: slow_git.started.exists() or None)
    return port


def _ended(pid_file: Path) -> bool:
    """Whether the process named in `pid_file` ended, within a few seconds."""
    pid = int(pid_file.read_text(encoding="utf-8"))
    return eventually(lambda: process_state(pid) in {"", "Z"})


@pytest.mark.usefixtures("repo")
def test_a_second_signal_exits_at_once(paths: Paths, slow_git: SlowGit, daemons: Daemons) -> None:
    """Killing the gits of the Server, which the first gave time to stop."""
    slow_git.stubborn.touch()
    daemon = daemons(port=0, interval=0)
    port = _git_in_the_server(paths, slow_git, daemon)
    daemon.send_signal(signal.SIGTERM)
    eventually(lambda: None if _listening(port) else True)  # it waits for the request
    daemon.send_signal(signal.SIGTERM)
    daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 128 + signal.SIGTERM
    assert _ended(slow_git.started)
    assert _ended(slow_git.child)


class _Exited(BaseException):
    """Raised by the stand-in for `os._exit`, with the status the Daemon exits with."""


def test_a_second_signal_exits_while_another_thread_holds_the_log(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a log write stalled in another thread holds the lock of its handler meanwhile."""
    killed: list[bool] = []
    exited: list[_Exited] = []

    def exit_(status: int) -> None:
        raise _Exited(status)

    monkeypatch.setattr(processes, "kill_all", lambda: killed.append(True))
    monkeypatch.setattr(os, "_exit", exit_)
    daemon = main.Daemon(paths, [], "0.1.0", [])
    daemon._on_signal(signal.SIGTERM)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def second() -> None:
        try:
            daemon._on_signal(signal.SIGTERM)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        except _Exited as error:
            exited.append(error)

    handler = logging.Handler()
    logging.getLogger(main.__name__).addHandler(handler)
    thread = threading.Thread(target=second)
    handler.acquire()  # held by this thread, as by one writing a log
    try:
        thread.start()
        thread.join(WAIT)
        assert not thread.is_alive(), "the second signal waits for the log"
    finally:
        handler.release()
        logging.getLogger(main.__name__).removeHandler(handler)
        thread.join()
    assert [error.args for error in exited] == [(128 + signal.SIGTERM,)]
    assert killed == [True]


@pytest.mark.usefixtures("repo")
def test_a_second_signal_kills_the_gits_of_the_worker_at_once(
    paths: Paths, slow_git: SlowGit, daemons: Daemons
) -> None:
    """Also where it comes before the Daemon asked its worker to stop, or after systemd sent the
    worker its own SIGTERM: the worker is told by SIGINT, not by how many SIGTERMs it got."""
    slow_git.stubborn.touch()
    daemon = daemons(port=0, interval=0)
    port = eventually(lambda: _server(paths, daemon)).port
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    slow_git.hang.touch()
    _in_thread(port, "/api/observe", headers, method="POST")  # git runs in the worker
    eventually(lambda: slow_git.started.exists() or None)
    daemon.send_signal(signal.SIGTERM)
    eventually(lambda: None if _listening(port) else True)  # the first handled, not merged
    started = time.monotonic()
    daemon.send_signal(signal.SIGTERM)
    daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 128 + signal.SIGTERM
    assert _ended(slow_git.started)
    assert _ended(slow_git.child)
    assert time.monotonic() - started < processes.STOP_GRACE  # without the grace


@pytest.mark.usefixtures("repo")
def test_stopping_ends_the_gits_of_the_server(
    paths: Paths, slow_git: SlowGit, daemons: Daemons
) -> None:
    """Rather than leave them running, in groups of their own, once it exited."""
    daemon = daemons(port=0, interval=0)
    _git_in_the_server(paths, slow_git, daemon)
    started = time.monotonic()
    daemon.send_signal(signal.SIGTERM)
    _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert time.monotonic() - started < processes.STOP_GRACE  # it stopped once asked
    assert _ended(slow_git.started)


@pytest.mark.usefixtures("repo")
def test_stopping_kills_the_gits_of_the_server_that_ignore_sigterm(
    paths: Paths, slow_git: SlowGit, daemons: Daemons
) -> None:
    slow_git.stubborn.touch()
    daemon = daemons(port=0, interval=0)
    _git_in_the_server(paths, slow_git, daemon)
    started = time.monotonic()
    daemon.send_signal(signal.SIGTERM)
    _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert time.monotonic() - started >= processes.STOP_GRACE
    assert _ended(slow_git.started)
    assert _ended(slow_git.child)


@pytest.mark.usefixtures("repo")
def test_open_requests_finish_when_stopping(
    paths: Paths, slow_git: SlowGit, daemons: Daemons
) -> None:
    daemon = daemons(port=0, interval=0)
    port = eventually(lambda: _server(paths, daemon)).port
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    slow_git.hang.touch()
    answered = _in_thread(port, "/api/observe", headers, method="POST")
    eventually(lambda: slow_git.started.exists() or None)  # in the pass it waits for
    daemon.send_signal(signal.SIGTERM)
    _, err = daemon.communicate(timeout=WAIT)
    assert daemon.returncode == 0, err
    assert eventually(lambda: answered or None) == [
        (503, {"error": "the pass failed: the daemon is stopping", "checkout": None})
    ]
    errors = [record for record in logged(paths) if record["level"] in {"ERROR", "CRITICAL"}]
    assert errors == []


@pytest.mark.tmux
def test_terminals_gone_long_ago_are_forgotten_at_the_start(
    paths: Paths, keeper: TmuxKeeper, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    machines.set_up(paths, "laptop")
    for name in ("old", "recent"):
        terminal_actions.create(paths, tmp_path, name=name)
    assert kill_server(keeper)
    terminal_actions.observer.observe(paths, keeper)
    with write_session(paths) as session:
        session.conn.execute("UPDATE state_terminals SET noticed_at = 0 WHERE name = 'old'")
    with caplog.at_level(logging.INFO, logger="hephaistos.daemon.main"):
        main.forget_terminals(paths)
    assert "removed 1 terminal whose tmux session ended over 30 days ago: old" in caplog.messages
    with read_session(paths) as session:
        assert [found.name for found in terminal_state.on_this_machine(session)] == ["recent"]


class Clock:
    """A wall clock giving `times` one by one, then the last again, saying it is past them."""

    def __init__(self, *times: float) -> None:
        self.times = list(times)
        self.now = times[0]
        self.past = asyncio.Event()

    def __call__(self) -> float:
        if len(self.times) > 1:
            self.now = self.times.pop(0)
        else:
            self.past.set()
        return self.now

    async def run(self, paths: Paths) -> None:
        """Runs `forget_daily` by this clock until past its times."""
        task = asyncio.create_task(main.forget_daily(paths, self))
        await asyncio.wait_for(self.past.wait(), WAIT)
        task.cancel()


DAY = main.FORGET_INTERVAL


def test_terminals_gone_long_ago_are_forgotten_each_day_of_the_wall_clock(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(main, "FORGET_CHECK", 0.01)
    # The start, when the Daemon forgot already; an hour later; a second short of a day; a day;
    # an hour later; two days later, as after a suspend, which the clock of asyncio does not see;
    # the clock set back by hand; then no more.
    clock = Clock(0, 3600, DAY - 1, DAY, DAY + 3600, 3 * DAY, 3 * DAY + 3600, DAY, DAY)
    forgotten_at: list[float] = []

    def forget(given: Paths) -> None:
        assert given == paths
        forgotten_at.append(clock.now)
        if len(forgotten_at) == 1:
            raise RuntimeError("once")  # logged; the timer goes on

    monkeypatch.setattr(main, "forget_terminals", forget)
    asyncio.run(clock.run(paths))
    assert forgotten_at == [DAY, 3 * DAY, DAY]
    assert caplog.messages == ["removing old terminals failed"]


@pytest.mark.tmux
def test_a_terminal_lost_long_ago_is_forgotten_a_day_later(
    paths: Paths,
    keeper: TmuxKeeper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(main, "FORGET_CHECK", 0.01)
    machines.set_up(paths, "laptop")
    terminal_actions.create(paths, tmp_path, name="old")
    assert kill_server(keeper)
    terminal_actions.observer.observe(paths, keeper)
    noticed = datetime.now(UTC) - timedelta(days=31)
    with write_session(paths) as session:
        session.conn.execute(
            "UPDATE state_terminals SET noticed_at = ?", (int(noticed.timestamp() * 1000),)
        )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hephaistos.daemon.main"):
        asyncio.run(Clock(0, DAY, DAY).run(paths))
    assert caplog.messages == ["removed 1 terminal whose tmux session ended over 30 days ago: old"]
    with read_session(paths) as session:
        assert terminal_state.on_this_machine(session) == []


def test_the_daemon_forgets_daily_until_stopped(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    forgetting: list[Paths] = []
    cancelled: list[bool] = []

    async def forget_daily(given: Paths) -> None:
        forgetting.append(given)
        signal.raise_signal(signal.SIGTERM)  # to the handler of the Daemon, in this process
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(main, "forget_daily", forget_daily)
    daemon = main.Daemon(paths, [], "0.1.0", [])
    assert daemon.run() == "SIGTERM"
    assert (forgetting, cancelled) == ([paths], [True])
