import asyncio
import concurrent.futures
import contextlib
import functools
import logging
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args, override

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from hephaistos.core.db.sessions import ReadSession, write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.registry import machines
from hephaistos.core.utils import logs
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import closing, status
from hephaistos.daemon.closing import Closing
from hephaistos.daemon.errors import PartError
from hephaistos.daemon.server import api, guard, live, streams, token
from hephaistos.daemon.server.app import create_app
from hephaistos.daemon.server.guard import Counts
from hephaistos.daemon.server.server import Server
from hephaistos.daemon.status import PassStatus, ServerStatus, Status
from support import FakeWatcher, eventually, openapi

ORIGIN = "http://127.0.0.1:8264"
LIVE = "ws://127.0.0.1:8264/api/live"  # in full: the test client's sockets ignore its base URL


@pytest.fixture(autouse=True)
def laptop(paths: Paths) -> None:
    machines.set_up(paths, "laptop")


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Looks often, but beats rarely, so that a test sees the messages it waits for."""
    monkeypatch.setattr(live, "INTERVAL", 0.02)
    monkeypatch.setattr(live, "HEARTBEAT", 60.0)


@pytest.fixture
def looked(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Set once the live loop has looked, after which it hints at any write."""
    event = threading.Event()
    changes = live.Looker.changes

    def changes_and_tell(self: live.Looker, *, check: bool = False) -> list[live.Hint]:
        hints = changes(self, check=check)
        event.set()
        return hints

    monkeypatch.setattr(live.Looker, "changes", changes_and_tell)
    return event


@pytest.fixture
def counts() -> Counts:
    return Counts()


@pytest.fixture
def client(paths: Paths, counts: Counts) -> Iterator[TestClient]:
    """A client of the Server, kept open so that its event loop lasts between messages."""
    app = create_app(paths, counts, "0.1.0", FakeWatcher().observe, None)
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    with TestClient(app, base_url=ORIGIN, headers=headers) as client:
        yield client


def _connect(client: TestClient, **headers: str) -> WebSocketTestSession:
    return client.websocket_connect(LIVE, headers={"Origin": ORIGIN, **headers})


def _admitted(socket: WebSocketTestSession, paths: Paths, looked: threading.Event) -> None:
    """Sends the token, then waits for the live loop's first look: writes before it do not count."""
    socket.send_json({"token": token.token(paths)})
    assert looked.wait(10), "the live loop did not look"


def _write(paths: Paths) -> None:
    """Commits a write session, as any command that changes data does."""
    with write_session(paths) as session:
        session.tick()


def _status(*, requests: int = 0, finished: datetime | None = None) -> Status:
    started = datetime(2026, 10, 15, 9, tzinfo=UTC)
    done = None if finished is None else PassStatus(finished, 0.2)
    server = ServerStatus("127.0.0.1:8264", listening=True, requests=requests)
    return Status(1, "0.1.0", started, parts=("watcher", "server"), watcher=done, server=server)


def _hints_until(socket: WebSocketTestSession, wanted: str) -> list[Any]:
    """The messages received until one hints `wanted`."""
    received: list[Any] = []
    while not received or wanted not in received[-1].get("hints", []):
        received.append(socket.receive_json())
    return received


# What changes are found


def test_hints_at_writes_to_the_database(paths: Paths) -> None:
    looker = live.Looker(paths)
    assert looker.changes() == []  # the first look only looks
    assert looker.changes() == []
    _write(paths)
    assert looker.changes() == ["data"]
    assert looker.changes(check=True) == []
    looker.close()


def test_opens_a_replaced_database_again(paths: Paths) -> None:
    looker = live.Looker(paths)
    looker.changes()
    copy = paths.database.with_name("copy")
    shutil.copy(paths.database, copy)
    copy.replace(paths.database)
    assert looker.changes() == ["data"]
    _write(paths)
    assert looker.changes() == ["data"]
    looker.close()


def test_an_unreadable_database_is_logged_once(
    paths: Paths, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    def warnings() -> int:
        return sum("cannot read the database" in r.getMessage() for r in caplog.records)

    looker = live.Looker(paths)
    looker.changes()
    kept = paths.database.rename(paths.database.with_name("kept"))
    assert looker.changes() == ["data"]
    assert looker.changes() == []
    assert warnings() == 1
    kept.rename(paths.database)
    assert looker.changes() == ["data"]
    paths.database.rename(kept)
    looker.changes()
    assert warnings() == 2  # again, as it could read it meanwhile
    looker.close()


def test_hints_at_a_change_that_went_unnoticed(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ReadSession, "data_version", property(lambda _: 1))
    looker = live.Looker(paths)
    looker.changes()
    _write(paths)
    assert looker.changes() == []  # missed
    assert looker.changes(check=True) == ["data"]
    assert "a change to the database went unnoticed" in caplog.text
    assert looker.changes(check=True) == []
    looker.close()


def test_hints_at_the_log_growing(paths: Paths) -> None:
    looker = live.Looker(paths)
    looker.changes()
    today = logs.day_file(paths.state_dir, datetime.now(UTC).date())
    today.parent.mkdir(parents=True, exist_ok=True)
    today.write_text("{}\n")
    assert looker.changes() == ["log"]
    with today.open("a") as file:
        file.write("{}\n")
    assert looker.changes() == ["log"]
    assert looker.changes() == []
    looker.close()


def test_hints_at_the_daemon_but_not_at_its_counts(paths: Paths) -> None:
    status.write(paths.state_dir, _status())
    looker = live.Looker(paths)
    looker.changes()
    status.write(paths.state_dir, _status(requests=5))
    assert looker.changes() == []  # a hint would bring another request, and so on
    status.write(paths.state_dir, _status(requests=6, finished=datetime.now(UTC)))
    assert looker.changes() == ["daemon"]
    looker.close()


def test_hints_at_the_watcher_stalling(paths: Paths) -> None:
    finished = datetime.now(UTC) - timedelta(days=1)
    looker = live.Looker(paths)
    looker.changes()
    status.write(paths.state_dir, _status(finished=finished))
    assert looker.changes() == ["daemon"]
    assert looker.changes() == []  # stalled, as it was a moment ago


def test_every_hint_has_a_detector(paths: Paths) -> None:
    assert list(live.Looker(paths).detectors()) == list(get_args(live.Hint))


def test_every_endpoint_says_what_keeps_it_current(paths: Paths) -> None:
    endpoints = {path for path, methods in openapi(paths)["paths"].items() if "get" in methods}
    assert set(api.KEPT_CURRENT) == endpoints


# Live connections


def test_hints_at_changes(
    client: TestClient, paths: Paths, counts: Counts, looked: threading.Event
) -> None:
    with _connect(client) as socket:
        _admitted(socket, paths, looked)
        _write(paths)
        assert _hints_until(socket, "data")[-1] == {"hints": ["data"]}
        assert counts.live == 1
    assert (counts.requests, counts.live) == (1, 0)


def test_beats(client: TestClient, paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "HEARTBEAT", 0.05)
    with _connect(client) as socket:
        socket.send_json({"token": token.token(paths)})
        message = socket.receive_json()
        while "heartbeat" not in message:
            message = socket.receive_json()
        assert datetime.fromisoformat(message["heartbeat"]) <= datetime.now(UTC)


def test_a_pass_asked_for_hints_at_once(
    client: TestClient, paths: Paths, monkeypatch: pytest.MonkeyPatch, looked: threading.Event
) -> None:
    monkeypatch.setattr(live, "INTERVAL", 60.0)
    with _connect(client) as socket:
        _admitted(socket, paths, looked)
        _write(paths)
        assert client.post("/api/observe").status_code == 204
        assert _hints_until(socket, "data")[-1] == {"hints": ["data"]}


#: A write by another process, as `terminal close` writes a Terminal closing.
WRITE = """
from hephaistos.core.db.sessions import write_session
from hephaistos.core.utils.paths import Paths

with write_session(Paths.from_environment()) as session:
    session.tick()
"""


def test_a_write_by_another_process_has_the_daemon_look_at_terminals_that_close(
    paths: Paths, looked: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. a Terminal closed by the CLI, which does not tell the Daemon: while a GUI is
    connected, the Daemon looks at it within about a second, without a pass of the Watcher."""
    monkeypatch.setattr(closing, "INTERVAL", 0.01)
    looks = 0

    def observed(_: Paths, __: object) -> bool:
        nonlocal looks
        looks += 1
        return False

    monkeypatch.setattr(observer, "observe_closing", observed)
    watcher = FakeWatcher()
    watch = Closing(paths)
    app = create_app(paths, Counts(), "0.1.0", watcher.observe, None, closing=watch.wake)
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    with TestClient(app, base_url=ORIGIN, headers=headers) as client:
        assert client.portal is not None
        running = client.portal.start_task_soon(watch.run)  # in the loop of the Server, as there
        try:
            eventually(lambda: looks == 1)  # as it starts
            with _connect(client) as socket:
                _admitted(socket, paths, looked)
                subprocess.run([sys.executable, "-c", WRITE], check=True)
                _hints_until(socket, "data")
                eventually(lambda: looks == 2)
        finally:
            running.cancel()
    assert watcher.triggers == []


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        ({"token": "nope"}, "wrong token; see `hephaistos daemon token`"),
        ({"hello": "there"}, "no token; see `hephaistos daemon token`"),
        ("not JSON", "no token; see `hephaistos daemon token`"),
    ],
)
def test_needs_the_token_first(
    client: TestClient,
    counts: Counts,
    caplog: pytest.LogCaptureFixture,
    first: object,
    reason: str,
) -> None:
    with _connect(client) as socket:
        if isinstance(first, str):
            socket.send_text(first)
        else:
            socket.send_json(first)
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
    assert (closed.value.code, closed.value.reason) == (live.REFUSED, reason)
    assert (counts.refused, counts.requests, counts.live) == (1, 0, 0)
    assert f"refused live connection from testclient: {reason}" in caplog.text


def test_needs_the_token_in_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "TOKEN_TIME", 0.05)
    with _connect(client) as socket, pytest.raises(WebSocketDisconnect) as closed:
        socket.receive_json()
    assert closed.value.code == live.REFUSED


def _stream() -> str:
    return f"ws://127.0.0.1:8264/api/terminals/{uuid.uuid4()}/stream"


def _waiting(client: TestClient, sockets: contextlib.ExitStack) -> list[WebSocketTestSession]:
    """As many WebSockets as may wait for their token at once, live connections and streams."""
    half = guard.MAX_UNAUTHENTICATED // 2
    urls = [LIVE] * half + [_stream()] * (guard.MAX_UNAUTHENTICATED - half)
    return [sockets.enter_context(client.websocket_connect(url)) for url in urls]


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """WebSockets wait for their token for longer than a test runs."""
    monkeypatch.setattr(live, "TOKEN_TIME", 60.0)
    monkeypatch.setattr(streams, "TOKEN_TIME", 60.0)


@pytest.mark.usefixtures("patient")
@pytest.mark.parametrize("url", [LIVE, _stream()])
@pytest.mark.parametrize("freed", ["token", "wrong token", "gone"])
def test_refuses_websockets_past_those_waiting_for_their_token(
    client: TestClient, paths: Paths, counts: Counts, url: str, freed: str
) -> None:
    """Until one of them gives its token, or leaves; those with the token are not limited."""
    with contextlib.ExitStack() as sockets:
        first, *_ = _waiting(client, sockets)
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(url):
            pass
        assert closed.value.code == live.REFUSED
        assert counts.refused == 1
        if freed == "gone":
            first.close()
        else:
            given = token.token(paths) if freed == "token" else "wrong"
            first.send_json({"token": given})
        deadline = time.monotonic() + 10
        while True:  # once the Server took what it sent
            try:
                with client.websocket_connect(url):
                    break
            except WebSocketDisconnect:
                assert time.monotonic() < deadline, "no WebSocket accepted again"
                time.sleep(0.01)
        live_before = counts.live
        for admitted in range(1, 4):  # in the one place left, each, as they give their token
            sockets.enter_context(_connect(client)).send_json({"token": token.token(paths)})
            while counts.live < live_before + admitted:
                assert time.monotonic() < deadline, "the WebSocket with the token was not admitted"
                time.sleep(0.01)


def test_websockets_that_give_no_token_in_time_wait_no_longer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "TOKEN_TIME", 0.2)
    monkeypatch.setattr(streams, "TOKEN_TIME", 0.2)
    with contextlib.ExitStack() as sockets:
        _waiting(client, sockets)
        deadline = time.monotonic() + 10
        while True:
            try:
                with client.websocket_connect(LIVE):
                    break
            except WebSocketDisconnect:
                assert time.monotonic() < deadline, "no WebSocket accepted again"
                time.sleep(0.05)


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({"Origin": "https://evil.example"}, "only this server's own page may connect"),
        ({"Host": "evil.example:8264"}, "answers only to localhost, not to evil.example"),
    ],
)
def test_refuses_other_pages_and_hosts(
    client: TestClient,
    counts: Counts,
    caplog: pytest.LogCaptureFixture,
    headers: dict[str, str],
    reason: str,
) -> None:
    with pytest.raises(WebSocketDisconnect) as closed, _connect(client, **headers):
        pass
    assert closed.value.code == live.REFUSED
    assert counts.refused == 1
    assert reason in caplog.text


def test_clients_without_a_page_may_connect(
    client: TestClient, paths: Paths, looked: threading.Event
) -> None:
    with client.websocket_connect(LIVE) as socket:
        _admitted(socket, paths, looked)
        _write(paths)
        _hints_until(socket, "data")


def _until_closed(socket: WebSocketTestSession) -> WebSocketDisconnect:
    """How the Server closes the connection, after any messages before."""
    while True:
        try:
            socket.receive_json()
        except WebSocketDisconnect as closed:
            return closed


def test_renewing_the_token_closes_connections(
    client: TestClient, paths: Paths, looked: threading.Event
) -> None:
    with _connect(client) as socket:
        _admitted(socket, paths, looked)
        token.renew(paths)
        closed = _until_closed(socket)
    assert closed.code == live.REFUSED
    assert "renewed" in closed.reason


def test_a_failing_live_loop_closes_connections(
    client: TestClient,
    paths: Paths,
    looked: threading.Event,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _connect(client) as socket:
        _admitted(socket, paths, looked)

        def broken(_: live.Looker, *, check: bool = False) -> list[live.Hint]:
            raise RuntimeError(check)

        monkeypatch.setattr(live.Looker, "changes", broken)
        closed = _until_closed(socket)
    assert closed.code == live.FAILED
    assert closed.reason == "live hints failed; see the log"
    assert "live hints failed" in caplog.text


def test_a_client_joining_as_the_loop_ends_gets_a_loop(
    client: TestClient,
    paths: Paths,
    counts: Counts,
    looked: threading.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closing, closed = threading.Event(), threading.Event()
    close = live.Looker.close

    def slow_close(self: live.Looker) -> None:
        closing.set()
        assert closed.wait(10)
        close(self)

    monkeypatch.setattr(live.Looker, "close", slow_close)
    with _connect(client) as socket:
        _admitted(socket, paths, looked)
    assert closing.wait(10), "the loop did not end"
    looked.clear()
    with _connect(client) as socket:
        socket.send_json({"token": token.token(paths)})
        deadline = time.monotonic() + 10
        while counts.live == 0:  # joined while the first loop still closes
            assert time.monotonic() < deadline
            time.sleep(0.01)
        closed.set()
        assert looked.wait(10), "no loop looks for the client that joined"


class _Queued(concurrent.futures.Executor):
    """Runs what is submitted only when asked, else as it shuts down, as a ThreadPoolExecutor runs
    what is queued; never what was cancelled meanwhile. In the thread that asks."""

    def __init__(self) -> None:
        self.queued: list[tuple[concurrent.futures.Future[Any], Callable[[], Any]]] = []
        self.submitted = asyncio.Event()  # set by each submit, from the event loop

    @override
    def submit[**P, T](
        self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> concurrent.futures.Future[T]:
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        self.queued.append((future, functools.partial(fn, *args, **kwargs)))
        self.submitted.set()
        return future

    def run(self) -> None:
        while self.queued:
            future, call = self.queued.pop(0)
            if future.set_running_or_notify_cancel():
                future.set_result(call())

    @override
    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        del wait, cancel_futures
        self.run()


def test_the_loop_closes_the_database_also_when_cancelled_while_closing_it(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. as the event loop ends, which cancels it, again as it closes: the database is closed
    by the loop all the same, in its thread as SQLite requires, not by the garbage collector."""
    closed: list[bool] = []
    close = live.Looker.close

    def recorded(self: live.Looker) -> None:
        close(self)
        closed.append(True)

    monkeypatch.setattr(live.Looker, "close", recorded)

    async def scenario() -> None:
        executor = _Queued()

        def executors(*_: object, **__: object) -> _Queued:
            return executor

        monkeypatch.setattr(live, "ThreadPoolExecutor", executors)
        hints = live.Live(paths, Counts(), guard.Guard(paths, Counts()))
        hints._join("127.0.0.1", token.token(paths))  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        task = hints._loop  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        assert task is not None
        await executor.submitted.wait()
        executor.submitted.clear()
        executor.run()  # the first look, which opens the database
        task.cancel()  # before it took that look
        await executor.submitted.wait()  # closing the database, queued
        task.cancel()  # as it waits for that
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert closed == [True]


def test_closes_a_client_that_falls_behind(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    behind = live.Client("127.0.0.1", "token")
    for _ in range(live.BEHIND + 2):
        behind.send(live.LiveHintsJson(hints=["data"]))
    assert behind.queue.qsize() == live.BEHIND + 1  # and then the close
    assert "closed a live connection from 127.0.0.1" in caplog.text


def test_the_schema_describes_the_messages(paths: Paths) -> None:
    schemas = openapi(paths)["components"]["schemas"]
    assert schemas["LiveHintsJson"]["properties"]["hints"]["items"]["enum"] == [
        "data",
        "daemon",
        "log",
    ]
    assert {"LiveTokenJson", "HeartbeatJson"} <= set(schemas)


def test_shows_live_connections_in_the_status(tmp_path: Path) -> None:
    server = ServerStatus("127.0.0.1:8264", listening=True, live=2)
    status.write(tmp_path, Status(1, "0.1.0", datetime.now(UTC), server=server))
    found = status.read(tmp_path)
    assert found is not None
    assert found.server is not None
    assert found.server.live == 2


def test_the_server_needs_the_websocket_library(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "websockets", None)  # as if not installed
    reported: list[ServerStatus] = []
    server = Server(paths, "0.1.0", reported.append, FakeWatcher().observe, lambda _: None)
    with pytest.raises(PartError, match="the websockets package is missing"):
        asyncio.run(server.run())
    assert reported[-1].error is not None
    assert "websockets" in reported[-1].error


def test_the_server_makes_the_token_private_at_start(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    token.token(paths)
    paths.token.chmod(0o644)
    monkeypatch.setitem(sys.modules, "websockets", None)  # to stop right after
    server = Server(paths, "0.1.0", lambda _: None, FakeWatcher().observe, lambda _: None)
    with pytest.raises(PartError):
        asyncio.run(server.run())
    assert stat.S_IMODE(paths.token.stat().st_mode) == 0o600
    assert f"others could read {paths.token}; now only you can" in caplog.messages
