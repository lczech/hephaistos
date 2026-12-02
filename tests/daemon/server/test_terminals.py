"""The Terminals through the Server: the actions, and the stream of a Terminal View."""

import asyncio
import dataclasses
import functools
import json
import logging
import socket as sockets
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast, override

import pytest
import uvicorn
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.client import ClientProtocol
from websockets.frames import Frame, Opcode
from websockets.http11 import Response
from websockets.uri import parse_uri

import support
from hephaistos.core import config
from hephaistos.core.db.sessions import write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.terminals import actions as terminal_actions
from hephaistos.core.terminals import tmux_stream
from hephaistos.core.terminals.keeper import (
    Ended,
    Ending,
    Event,
    KeeperError,
    NameTakenError,
    NoSuchSessionError,
    Output,
    Screen,
    Session,
)
from hephaistos.core.terminals.tmux import ID_OPTION, MissingError, TmuxKeeper
from hephaistos.core.terminals.tmux_stream import TmuxStream
from hephaistos.core.utils import redaction
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon.server import errors, streams, token
from hephaistos.daemon.server import server as daemon_server
from hephaistos.daemon.server.app import create_app
from hephaistos.daemon.server.guard import Counts, Guard
from support import (
    FakeWatcher,
    Reaped,
    eventually,
    executable,
    kill_nothing,
    running,
    silent_client,
)

pytestmark = [pytest.mark.tmux, pytest.mark.usefixtures("keeper", "machine")]

ORIGIN = "http://127.0.0.1:8264"


@pytest.fixture(autouse=True)
def rarely_beating(monkeypatch: pytest.MonkeyPatch) -> None:
    """Streams beat less often than a test runs, so that it sees the messages it waits for."""
    monkeypatch.setattr(streams, "HEARTBEAT", 60.0)


@pytest.fixture
def client(paths: Paths) -> Iterator[TestClient]:
    app = create_app(paths, Counts(), "0.1.0", FakeWatcher().observe, None)
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    with TestClient(app, base_url=ORIGIN, headers=headers) as client:
        yield client
        assert client.portal is not None
        client.portal.call(app.state.streams.stop)  # as the Server does as it stops


def created(client: TestClient, tmp_path: Path, **body: Any) -> dict[str, Any]:  # noqa: ANN401
    answer = client.post("/api/terminals", json={"directory": str(tmp_path), **body})
    assert answer.status_code == 201, answer.text
    return answer.json()


#: tmux on the socket of a Keeper, with the config of tmux.
tmux = functools.partial(support.tmux, config=None)


# The actions.


def test_create_a_terminal(client: TestClient, tmp_path: Path) -> None:
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    assert (terminal["name"], terminal["status"], terminal["command"]) == (
        "api",
        "open",
        ["sleep", "600"],
    )
    assert terminal["directory"] == str(tmp_path)
    assert client.get(f"/api/terminals/{terminal['id']}").json()["name"] == "api"


def test_a_new_terminal_starts_at_home_by_default(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    answer = client.post("/api/terminals", json={"command": ["sleep", "600"]})
    assert answer.status_code == 201, answer.text
    assert answer.json()["directory"] == str(tmp_path)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"directory": "relative"}, "directory relative is not absolute"),
        ({"command": []}, "command is empty"),
        ({"name": "no spaces"}, "name"),
        ({"columns": 1, "rows": 24}, "columns"),
    ],
)
def test_create_refuses_what_does_not_fit(
    client: TestClient, tmp_path: Path, body: dict[str, Any], error: str
) -> None:
    answer = client.post("/api/terminals", json={"directory": str(tmp_path), **body})
    assert answer.status_code == 400, answer.text
    assert error in answer.json()["error"]


def test_rename_a_terminal(client: TestClient, tmp_path: Path) -> None:
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    created(client, tmp_path, name="web", command=["sleep", "600"])
    path = f"/api/terminals/{terminal['id']}"
    assert client.patch(path, json={"name": "backend"}).json()["name"] == "backend"
    taken = client.patch(path, json={"name": "web"})
    assert taken.status_code == 400
    assert "web" in taken.json()["error"]
    gone = client.patch(f"/api/terminals/{uuid.uuid4()}", json={"name": "x"})
    assert gone.status_code == 404


def with_tmux(path: str) -> None:
    """Activates the defaults but for `terminals.tmux.path`."""
    tmux_settings = dataclasses.replace(config.DEFAULTS.terminals.tmux, path=path)
    terminals = dataclasses.replace(config.DEFAULTS.terminals, tmux=tmux_settings)
    config.activate(dataclasses.replace(config.DEFAULTS, terminals=terminals))


def test_without_tmux_the_server_cannot_answer(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    with_tmux(str(tmp_path / "no-tmux"))
    path = f"/api/terminals/{terminal['id']}"
    # Through observing, with a Terminal stored, and through tmux itself, with none.
    answers = [
        client.patch(path, json={"name": "web"}),
        client.post(f"{path}/close"),
        client.post(f"{path}/kill"),
        client.post(f"{path}/restore"),
    ]
    with write_session(paths) as session:
        session.conn.execute("DELETE FROM state_terminals")
    answers.append(client.post("/api/terminals", json={"directory": str(tmp_path)}))
    for answer in answers:
        assert answer.status_code == 503, answer.text
        assert "tmux is not installed" in answer.json()["error"]


def test_a_tmux_that_does_not_answer_is_503(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging = tmp_path / "tmux"
    executable(hanging, "#!/bin/sh\nexec sleep 10\n")
    with_tmux(str(hanging))
    from_settings = TmuxKeeper.from_settings

    def impatient(paths: Paths) -> TmuxKeeper:
        found = from_settings(paths)
        found.timeout = 0.3
        return found

    monkeypatch.setattr(TmuxKeeper, "from_settings", staticmethod(impatient))
    answer = client.post("/api/terminals", json={"directory": str(tmp_path)})
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"] == "tmux timed out after 0.3 s"


def test_a_command_longer_than_the_kernel_takes_is_refused(
    client: TestClient, tmp_path: Path
) -> None:
    command = ["echo", "x" * 200_000]  # over MAX_ARG_STRLEN of Linux, 128 KiB for one argument
    answer = client.post("/api/terminals", json={"directory": str(tmp_path), "command": command})
    assert answer.status_code == 400, answer.text
    assert "too long (Argument list too long)" in answer.json()["error"]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (HephaistosError("refused"), 400),
        (terminal_actions.StillRunningError("api", ["make"]), 400),
        (NameTakenError("taken"), 400),
        (NoSuchSessionError("missing"), 400),
        (KeeperError("failed"), 503),
        (MissingError("tmux"), 503),
    ],
)
def test_errors_of_the_keeper_are_faults_of_this_machine_but_taken_or_missing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, error: HephaistosError, status: int
) -> None:
    def rename(*_: object) -> None:
        raise error

    monkeypatch.setattr(terminal_actions, "rename", rename)
    answer = client.patch(f"/api/terminals/{uuid.uuid4()}", json={"name": "web"})
    assert (answer.status_code, answer.json()["error"]) == (status, str(error))


@pytest.mark.parametrize("how", ["close", "kill"])
def test_close_or_kill_a_terminal(client: TestClient, tmp_path: Path, how: str) -> None:
    terminal = created(client, tmp_path, command=["sleep", "600"])
    path = f"/api/terminals/{terminal['id']}"
    answer = client.post(f"{path}/{how}")
    if how == "close":
        assert (answer.status_code, answer.json()) == (200, {"became": "closed"})
    else:
        assert answer.status_code == 204
    assert client.get(path).status_code == 404
    assert client.post(f"{path}/{how}").status_code == 404


def test_kill_a_lost_terminal_keeps_it_lost(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, name="api")
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    path = f"/api/terminals/{terminal['id']}"
    assert client.post(f"{path}/kill").status_code == 204
    assert client.get(path).json()["status"] == "lost"  # to be restored
    assert client.post(f"{path}/close").json() == {"became": "closed"}
    assert client.get(path).status_code == 404


def test_a_terminal_whose_program_ignores_sighup_is_closing(
    paths: Paths, tmp_path: Path, reaped: Reaped
) -> None:
    """Until killed; the Daemon is told to look at it each second."""
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    woken: list[bool] = []
    app = create_app(
        paths, Counts(), "0.1.0", FakeWatcher().observe, None, closing=lambda: woken.append(True)
    )
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    with TestClient(app, base_url=ORIGIN, headers=headers) as client:
        terminal = created(client, tmp_path, name="api", command=["python3", "-c", stubborn])

        def pid() -> int | None:
            observer.observe(paths)
            return client.get(f"/api/terminals/{terminal['id']}").json()["tpgid"]

        found = eventually(pid)
        assert found is not None
        reaped.append(found)
        answer = client.post(f"/api/terminals/{terminal['id']}/close")
        assert (answer.status_code, answer.json()) == (200, {"became": "closing"})
        closing = client.get(f"/api/terminals/{terminal['id']}").json()
        assert (closing["status"], closing["still_running"]) == ("closing", [])
        assert closing["closed_at"] is not None
        assert woken == [True]
        with connect(client, terminal["id"]) as socket:  # no screen to show, until gone
            opened(socket, paths)
            assert json.loads(received(socket)) == {"gone": "closing", "gone_because": None}
        with pytest.MonkeyPatch.context() as unkillable:  # e.g. a process of root
            unkillable.setattr(TmuxKeeper, "kill_leftovers", kill_nothing)
            refused = client.post(f"/api/terminals/{terminal['id']}/kill")
        assert refused.status_code == 400
        assert refused.json()["error"] == (
            "terminal api is closing, and 'python3' is still running in it,"
            " which could not be killed"
        )
        assert woken == [True, True]  # still closing
        assert client.post(f"/api/terminals/{terminal['id']}/kill").status_code == 204
        assert client.get(f"/api/terminals/{terminal['id']}").status_code == 404
        assert woken == [True, True]  # nothing left to look at
        with connect(client, terminal["id"]) as socket:
            opened(socket, paths)
            assert json.loads(received(socket)) == {"gone": "closed", "gone_because": None}


def test_close_only_at_its_prompt(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    shell = created(client, tmp_path, name="api")
    path = f"/api/terminals/{shell['id']}"
    assert (shell["at_prompt"], shell["tpgid"]) == (True, keeper.session("api").pid)
    tmux(keeper, "send-keys", "-t", "=api:", "sleep 600", "Enter")

    def running() -> dict[str, Any] | None:
        observer.observe(paths, keeper)
        found = client.get(path).json()
        return found if found["program"] == "sleep" else None

    found = eventually(running)
    assert found is not None
    assert found["at_prompt"] is False
    assert found["tpgid"] not in {None, keeper.session("api").pid}
    answer = client.post(f"{path}/close", json={"only_at_prompt": True})
    assert (answer.status_code, answer.json()) == (
        409,
        {"error": "'sleep' is running in api", "checkout": None},
    )
    assert client.post(f"{path}/close", json={"only_at_prompt": False}).json() == {
        "became": "closed"
    }
    assert client.get(path).status_code == 404


def test_close_only_at_its_prompt_closes_a_shell_there(client: TestClient, tmp_path: Path) -> None:
    shell = created(client, tmp_path)
    path = f"/api/terminals/{shell['id']}"
    assert client.post(f"{path}/close", json={"only_at_prompt": True}).json() == {
        "became": "closed"
    }
    assert client.get(path).status_code == 404


def test_actions_go_by_id_also_once_renamed_by_hand(
    client: TestClient, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    first = created(client, tmp_path, name="a", command=["sleep", "600"])
    created(client, tmp_path, name="b", command=["sleep", "600"])
    tmux(keeper, "rename-session", "-t", "=a", "x")
    tmux(keeper, "rename-session", "-t", "=b", "a")  # the name the first had
    assert client.post(f"/api/terminals/{first['id']}/kill").status_code == 204
    assert [session.name for session in keeper.sessions()] == ["a"]
    assert keeper.session("a").terminal_id != uuid.UUID(first["id"])


def test_create_refuses_nul(client: TestClient, tmp_path: Path) -> None:
    for body in ({"directory": f"{tmp_path}/\0x"}, {"command": ["echo", "a\0b"]}):
        answer = client.post("/api/terminals", json={"directory": str(tmp_path), **body})
        assert answer.status_code == 400, answer.text
        assert "null byte" in answer.json()["error"]


def test_restore_a_lost_terminal(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, name="api")
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    path = f"/api/terminals/{terminal['id']}"
    assert client.get(path).json()["status"] == "lost"
    restored = client.post(f"{path}/restore", json={"columns": 100, "rows": 30})
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "open"
    assert keeper.session("api").terminal_id == uuid.UUID(terminal["id"])


def test_restore_refuses_one_ended_whose_screen_went(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, name="build", command=["sh", "-c", "exit 3"])
    eventually(lambda: keeper.session("build").ending)
    observer.observe(paths, keeper)
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    answer = client.post(f"/api/terminals/{terminal['id']}/restore")
    assert answer.status_code == 400
    assert "its last screen was lost" in answer.json()["error"]


def test_a_daemon_without_the_systemd_user_manager_refuses_one_in_a_scope(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """E.g. a Daemon run by hand in a shell without one, as here, where a Terminal of this boot
    ran in a scope: what is left of it cannot be told, so it is refused as a fault of this
    Machine, before anything is done, saying the fact, as where to do it instead depends."""
    terminal = created(client, tmp_path, name="api")
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    with write_session(paths) as session:
        session.conn.execute("UPDATE state_terminals SET scoped = 1")
    path = f"/api/terminals/{terminal['id']}"
    for action in ("close", "kill", "restore"):
        answer = client.post(f"{path}/{action}")
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"] == (
            "terminal api ran in a systemd scope,"
            " and systemctl --user cannot connect to the user manager"
        )
    assert client.get(path).json()["status"] == "lost"


# The stream.


def connect(client: TestClient, terminal_id: str) -> WebSocketTestSession:
    url = f"ws://127.0.0.1:8264/api/terminals/{terminal_id}/stream"
    return client.websocket_connect(url, headers={"Origin": ORIGIN})


def opened(socket: WebSocketTestSession, paths: Paths, columns: int = 80, rows: int = 24) -> None:
    socket.send_json({"token": token.token(paths), "columns": columns, "rows": rows})


def received(socket: WebSocketTestSession) -> str | bytes:
    message = socket.receive()
    if message["type"] == "websocket.close":
        raise WebSocketDisconnect(message.get("code", 1000), message.get("reason"))
    return message["bytes"] if message.get("bytes") is not None else message["text"]


def until(socket: WebSocketTestSession, found: bytes | str) -> list[str | bytes]:
    """The messages up to the first holding `found`, acknowledging output as a client does."""
    messages: list[str | bytes] = []
    while True:
        message = received(socket)
        messages.append(message)
        if isinstance(message, bytes):
            socket.send_json({"ack": len(message)})
        if (isinstance(found, bytes) and isinstance(message, bytes) and found in message) or (
            isinstance(found, str) and isinstance(message, str) and found in message
        ):
            return messages


def test_a_stream_shows_the_terminal_and_takes_keys(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, name="sh", columns=100, rows=30)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths, 100, 30)
        screen = json.loads(received(socket))
        assert screen["screen"] == {
            "columns": 100,
            "rows": 30,
            "history_limit": config.settings().terminals.history_limit,
        }
        assert len(cast("bytes", received(socket))) == screen["length"]
        socket.send_bytes(b"echo h''ello\r")
        until(socket, b"hello")
        socket.send_json({"resize": {"columns": 90, "rows": 20}})
        assert '{"resized": {"columns": 90, "rows": 20}}' in until(socket, "resized")
    eventually(lambda: keeper.session("sh").attached == 0)  # closing it detached


def test_a_stream_of_a_terminal_tmux_lists_starts_without_observing(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observation takes as long as all Terminals do; a listing of tmux is bounded."""
    terminal = created(client, tmp_path, command=["sleep", "600"])
    observed: list[Paths] = []

    def observe(paths: Paths, keeper: TmuxKeeper) -> None:
        del keeper
        observed.append(paths)

    monkeypatch.setattr(observer, "observe", observe)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
    assert observed == []


def test_a_stream_shows_the_terminal_whose_id_a_session_by_hand_copied(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """The copy, named to be listed first, is not shown: observing gives it an ID of its own."""
    terminal = created(client, tmp_path, name="web", command=["sleep", "600"])
    tmux(keeper, "new-session", "-d", "-s", "a-copy", "-c", str(tmp_path), "sleep", "600")
    tmux(keeper, "set-option", "-t", "=a-copy:", ID_OPTION, terminal["id"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        assert (keeper.session("web").attached, keeper.session("a-copy").attached) == (1, 0)
    assert keeper.session("a-copy").terminal_id not in (None, uuid.UUID(terminal["id"]))


# Other spellings of an ID that `uuid.UUID` reads too.
SPELLINGS: list[Callable[[str], str]] = [
    str.upper,
    lambda text: uuid.UUID(text).hex,
    lambda text: f"{{{text}}}",
]


@pytest.mark.parametrize("spelling", SPELLINGS, ids=["upper", "hex", "braced"])
def test_a_stream_shows_no_session_whose_id_is_spelled_otherwise(
    client: TestClient,
    paths: Paths,
    keeper: TmuxKeeper,
    tmp_path: Path,
    spelling: Callable[[str], str],
) -> None:
    """E.g. set by hand: an ID is one only as we write it, so observing gives the session another.

    The Terminal has no session then, with its programs left: it ended.
    """
    terminal = created(client, tmp_path, name="web", command=["sleep", "600"])
    tmux(keeper, "set-option", "-t", "=web:", ID_OPTION, spelling(terminal["id"]))
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "ended", "gone_because": "closed"}
    assert keeper.session("web").terminal_id not in (None, uuid.UUID(terminal["id"]))


def test_a_stream_is_refused_without_the_token_or_a_size(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, command=["sleep", "600"])
    refusals = (
        ({"token": "wrong", "columns": 80, "rows": 24}, streams.REFUSED),
        ({"token": token.token(paths)}, streams.POLICY),
        ({"token": 5, "columns": 80, "rows": 24}, streams.REFUSED),
        ({"token": "wrong", "columns": 1001, "rows": 24}, streams.REFUSED),
        ({"token": token.token(paths)}, streams.POLICY),
        ({"token": token.token(paths), "columns": 1001, "rows": 24}, streams.POLICY),
        ({"token": token.token(paths), "columns": True, "rows": 24}, streams.POLICY),
        ({"token": token.token(paths), "columns": 80.0, "rows": 24}, streams.POLICY),
    )
    for first, code in refusals:
        with connect(client, terminal["id"]) as socket:
            socket.send_json(first)
            with pytest.raises(WebSocketDisconnect) as refused:
                received(socket)
            assert refused.value.code == code


def test_a_stream_says_why_nothing_shows(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    lost = created(client, tmp_path, name="lost")
    ended = created(client, tmp_path, name="ended", command=["sh", "-c", "exit 3"])
    eventually(lambda: keeper.session("ended").ending)
    observer.observe(paths, keeper)  # ended, then its server gone: its last screen with it
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    gone = (
        (str(uuid.uuid4()), {"gone": "closed", "gone_because": None}),
        (lost["id"], {"gone": "lost", "gone_because": "server"}),
        (ended["id"], {"gone": "ended", "gone_because": "server"}),  # its last screen gone too
    )
    for terminal_id, why in gone:
        with connect(client, terminal_id) as socket:
            opened(socket, paths)
            assert json.loads(received(socket)) == why
            with pytest.raises(WebSocketDisconnect) as closed:
                received(socket)
            assert closed.value.code == 1000


def test_a_stream_of_one_that_closed_by_itself_says_it_ended(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped
) -> None:
    """Its session killed by hand while a program of it ignores SIGHUP: ended, not closed, as
    its row stays while what is left of it runs, which the Terminals name."""
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    terminal = created(client, tmp_path, command=["python3", "-c", stubborn])

    def pid() -> int | None:
        found = client.get("/api/terminals").json()
        return next(t["tpgid"] for t in found if t["id"] == terminal["id"])

    found = eventually(pid)
    assert found is not None
    reaped.append(found)
    tmux(keeper, "kill-session", "-t", f"={terminal['name']}")
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        assert json.loads(received(socket)) == {"gone": "ended", "gone_because": "closed"}
    listed = client.get("/api/terminals").json()
    assert [(t["status"], t["gone_because"], t["still_running"]) for t in listed] == [
        ("ended", "closed", ["python3"])
    ]
    assert listed[0]["ending_known"] is False  # nothing says how it ended, as the Core knows


def test_a_stream_says_when_the_program_ends_and_when_the_terminal_closes(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    script = "read line; exit 3"
    terminal = created(client, tmp_path, command=["sh", "-c", script])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        socket.send_bytes(b"\r")
        ended = json.loads(until(socket, "ended")[-1])
        assert ended["ended"]["exit_status"] == 3
        assert (ended["ended"]["exit_signal"], ended["ended"]["exit_signal_name"]) == (None, None)
        assert client.post(f"/api/terminals/{terminal['id']}/close").json() == {"became": "closed"}
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed", "gone_because": None}


def test_a_stream_closes_an_ended_terminal_on_ctrl_d_then_says_it_is_closed(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, command=["sh", "-c", "exit 3"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "ended")
        socket.send_bytes(b"\x04")
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed", "gone_because": None}
    assert client.get(f"/api/terminals/{terminal['id']}").status_code == 404


def test_a_close_over_the_stream_closes_a_shell_at_its_prompt(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        socket.send_json({"close": {"only_at_prompt": True}})
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed", "gone_because": None}
        with pytest.raises(WebSocketDisconnect) as closed:
            received(socket)
        assert closed.value.code == 1000
    assert client.get(f"/api/terminals/{terminal['id']}").status_code == 404


def test_a_close_over_the_stream_refused_shows_the_terminal_again(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """As a program runs: the stream starts again, in the size and colours the client gave last;
    then a close without `only_at_prompt` closes it."""
    terminal = created(client, tmp_path, name="api")
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        socket.send_json({"colours": {"foreground": "#102030", "background": "#405060"}})
        socket.send_json({"resize": {"columns": 90, "rows": 20}})
        socket.send_bytes(b"sleep 600\r")
        eventually(lambda: keeper.listing().sessions[0].running == "sleep")
        socket.send_json({"close": {"only_at_prompt": True}})
        messages = until(socket, "screen")
        assert json.loads(messages[-2]) == {
            "refused": {"message": "'sleep' is running in api", "running": True}
        }
        screen = json.loads(messages[-1])["screen"]
        assert (screen["columns"], screen["rows"]) == (90, 20)
        assert keeper.session("api").attached == 1
        if keeper.version is not None and keeper.version < tmux_stream.REPORTS:
            styled = ["show-options", "-p", "-t", "=api:", "window-style"]
            assert eventually(lambda: "#102030" in tmux(keeper, *styled) or None)
        socket.send_json({"close": {"only_at_prompt": False}})
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed", "gone_because": None}
    assert client.get(f"/api/terminals/{terminal['id']}").status_code == 404


def test_a_close_over_the_stream_only_detaches_while_another_client_shows_it(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Another GUI, by a stream of its own, or `terminal attach`: the Terminal stays for it, also
    with a program running; the last to close closes it."""
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    with connect(client, terminal["id"]) as first, connect(client, terminal["id"]) as second:
        opened(first, paths)
        until(first, "screen")
        opened(second, paths)
        until(second, "screen")
        first.send_json({"close": {"only_at_prompt": True}})
        assert json.loads(until(first, "detached")[-1]) == {"detached": True}
        with pytest.raises(WebSocketDisconnect) as closed:
            received(first)
        assert closed.value.code == 1000
        assert keeper.session("api").attached == 1
        second.send_json({"close": {"only_at_prompt": True}})
        refused = json.loads(until(second, "refused")[-1])
        assert refused == {"refused": {"message": "'sleep' is running in api", "running": True}}
        second.send_json({"close": {"only_at_prompt": False}})
        assert json.loads(until(second, "gone")[-1]) == {"gone": "closed", "gone_because": None}
    assert client.get(f"/api/terminals/{terminal['id']}").status_code == 404


def test_a_close_only_while_detached_leaves_one_a_client_shows(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """As a Terminal View that is not connected closes its Panel: left to the client that shows
    it, before what runs counts; closed as asked once none does."""
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    path = f"/api/terminals/{terminal['id']}"
    asked = {"only_at_prompt": True, "only_detached": True}
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        answer = client.post(f"{path}/close", json=asked)
        assert (answer.status_code, answer.json()) == (200, {"became": "attached"})
        assert keeper.session("api").attached == 1
    eventually(lambda: keeper.session("api").attached == 0 or None)
    answer = client.post(f"{path}/close", json=asked)
    assert (answer.status_code, answer.json()["error"]) == (409, "'sleep' is running in api")
    answer = client.post(f"{path}/close", json={"only_detached": True})
    assert (answer.status_code, answer.json()) == (200, {"became": "closed"})
    assert client.get(path).status_code == 404


def test_a_stream_ends_once_its_shell_exits(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        socket.send_bytes(b"exit\r")
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed", "gone_because": None}


def test_a_stream_closes_once_the_token_is_renewed(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(streams, "INTERVAL", 0.05)
    terminal = created(client, tmp_path, command=["sleep", "600"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        token.renew(paths)
        with pytest.raises(WebSocketDisconnect) as closed:
            until(socket, "never")
        assert closed.value.code == streams.REFUSED


def test_a_stream_closes_without_output_once_the_token_is_renewed_as_it_finds_its_terminal(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding the Terminal may take an observation, unbounded; nothing of it comes after."""
    entered, release = threading.Event(), threading.Event()
    real = streams._find  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def held(*args: Any) -> Any:  # noqa: ANN401 - as `_find`
        entered.set()
        assert release.wait(20), "never released"  # a bound for a failed test
        return real(*args)

    monkeypatch.setattr(streams, "_find", held)
    monkeypatch.setattr(streams, "INTERVAL", 0.05)  # how soon it looks: no evidence of what it saw
    terminal = created(client, tmp_path, command=["sleep", "600"])
    try:
        with connect(client, terminal["id"]) as socket:
            opened(socket, paths)
            assert entered.wait(20)
            token.renew(paths)
            # Closed, as the first thing it receives, while the lookup is still held.
            with pytest.raises(WebSocketDisconnect) as closed:
                received(socket)
            assert closed.value.code == streams.REFUSED
            assert not release.is_set()
    finally:
        release.set()


@pytest.fixture
def silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Streams whose client never answers, e.g. as their tmux server is stopped; the file that
    names the process of the last, once it runs."""
    real, pid_file = TmuxKeeper.stream, tmp_path / "pid"

    def stream(keeper: TmuxKeeper, session: Session, size: tuple[int, int]) -> TmuxStream:
        found = real(keeper, session, size)
        found.command = silent_client(pid_file)
        return found

    monkeypatch.setattr(TmuxKeeper, "stream", stream)
    monkeypatch.setattr(tmux_stream, "CLOSE_TIMEOUT", 0.3)
    return pid_file


def test_a_stream_whose_first_screen_never_comes_fails(
    client: TestClient, paths: Paths, tmp_path: Path, silent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Within the deadline of its first Screen, its client ended."""
    monkeypatch.setattr(tmux_stream, "FIRST_TIMEOUT", 0.5)
    monkeypatch.setattr(tmux_stream, "FIRST_PER_LINE", 0)
    terminal = created(client, tmp_path, name="api", command=["sleep", "600"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        start = time.monotonic()
        with pytest.raises(WebSocketDisconnect) as closed:
            received(socket)
        took = time.monotonic() - start
    assert closed.value.code == streams.FAILED
    assert closed.value.reason == "tmux did not show terminal api within 0.5 s"
    assert took < 0.5 + 0.3 + 2.0
    assert not running(silent)


def test_a_client_that_leaves_before_the_first_screen_leaves_nothing(
    paths: Paths, tmp_path: Path, silent: Path
) -> None:
    """Its stream ends as it leaves, long before `tmux_stream.FIRST_TIMEOUT`, its client ended.

    Served as uvicorn serves it: a client that leaves is a message, and its handler is not
    cancelled, as the test client would cancel it.
    """
    terminal = terminal_actions.create(paths, tmp_path, name="api", command=["sleep", "600"])
    scope = {
        "type": "websocket",
        "path": f"/api/terminals/{terminal.id}/stream",
        "headers": [(b"host", b"127.0.0.1:8264"), (b"origin", ORIGIN.encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8264),
        "scheme": "ws",
        "query_string": b"",
        "root_path": "",
        "subprotocols": [],
    }

    async def scenario() -> float:
        shown = streams.Streams(paths, Guard(paths, Counts()))
        received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        first = {"token": token.token(paths), "columns": 80, "rows": 24}
        received.put_nowait({"type": "websocket.connect"})
        received.put_nowait({"type": "websocket.receive", "text": json.dumps(first)})
        colours = {"colours": {"foreground": "#d0d0d0", "background": "#1e2024"}}
        received.put_nowait({"type": "websocket.receive", "text": json.dumps(colours)})

        async def send(_: object) -> None:
            pass

        socket = WebSocket(scope, received.get, send)
        serving = asyncio.create_task(shown.serve(socket, terminal.id))
        await asyncio.to_thread(eventually, silent.exists)
        start = asyncio.get_running_loop().time()
        received.put_nowait({"type": "websocket.disconnect", "code": 1001})
        await asyncio.wait_for(serving, tmux_stream.FIRST_TIMEOUT)
        took = asyncio.get_running_loop().time() - start
        assert not running(silent)  # ended before the handler returned
        await shown.stop()
        return took

    # The client ignores the end of its input, so it ends by SIGTERM, after `CLOSE_TIMEOUT`.
    assert asyncio.run(scenario()) < 0.3 + 2.0


def test_a_stream_closes_once_the_token_is_renewed_before_its_first_screen(
    client: TestClient, paths: Paths, tmp_path: Path, silent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(streams, "INTERVAL", 0.05)
    terminal = created(client, tmp_path, command=["sleep", "600"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        eventually(silent.exists)
        token.renew(paths)
        with pytest.raises(WebSocketDisconnect) as closed:
            received(socket)
        assert closed.value.code == streams.REFUSED
    eventually(lambda: not running(silent))


def test_what_a_client_sends_before_the_first_screen_reaches_the_terminal(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held while its stream starts, then passed on in order."""
    monkeypatch.setattr(streams, "EARLY", 2)  # the third waits for the stream
    terminal = created(client, tmp_path, name="sh")
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        for part in (b"echo ", b"ear", b"l''y", b"\r"):
            socket.send_bytes(part)
        until(socket, b"early")


def test_a_stream_passes_over_messages_it_cannot_read(
    client: TestClient, paths: Paths, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    terminal = created(client, tmp_path, name="sh")
    with connect(client, terminal["id"]) as socket, caplog.at_level(logging.INFO):
        opened(socket, paths)
        until(socket, "screen")
        for message in (
            "not json",
            "[1]",
            '{"ack": -1}',
            '{"ack": true}',
            '{"resize": {"columns": 1}}',
            "{}",
            '{"colours": 5}',
            '{"colours": {"foreground": 1, "background": 2}}',
            "[" * 100000,
        ):
            socket.send_text(message)
        socket.send_json({"colours": {"foreground": "red", "background": "#000000"}})
        socket.send_bytes(b"echo st''ill\r")
        until(socket, b"still")
    passed = [r for r in caplog.messages if r.startswith("passed over a message")]
    assert len(passed) == 10


# Heartbeats, and clients that stall.


def test_a_stream_beats_while_it_sends_nothing_else(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(streams, "HEARTBEAT", 0.2)
    terminal = created(client, tmp_path, name="idle", command=["sleep", "600"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        assert isinstance(received(socket), bytes)
        shown = time.monotonic()
        for _ in range(2):
            beat = json.loads(received(socket))
            assert datetime.fromisoformat(beat["heartbeat"]) <= datetime.now(UTC)
        assert time.monotonic() - shown >= 2 * streams.HEARTBEAT


def test_a_stream_beats_while_the_server_finds_its_terminal(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding it asks tmux first, which may take long, e.g. under load."""
    monkeypatch.setattr(streams, "HEARTBEAT", 0.2)
    terminal = created(client, tmp_path, name="slow", command=["sleep", "600"])
    real = TmuxKeeper.session_of

    def slowly(self: TmuxKeeper, terminal_id: uuid.UUID) -> Session | None:
        time.sleep(3 * streams.HEARTBEAT)
        return real(self, terminal_id)

    monkeypatch.setattr(TmuxKeeper, "session_of", slowly)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        assert "heartbeat" in json.loads(received(socket))
        until(socket, "screen")


class FakeSocket:
    """Stands in for the WebSocket of a client: notes what is sent, and when; sending the first
    message takes `slow` seconds, as to a client whose connection holds what was sent before."""

    def __init__(self, slow: float = 0.0) -> None:
        self.sent: list[tuple[float, str | bytes]] = []
        self._slow = slow

    async def _sending(self) -> None:
        slow, self._slow = self._slow, 0.0
        await asyncio.sleep(slow)

    async def send_text(self, data: str) -> None:
        await self._sending()
        self.sent.append((time.monotonic(), data))

    async def send_bytes(self, data: bytes) -> None:
        await self._sending()
        self.sent.append((time.monotonic(), data))


SIZE = streams.ScreenJson(columns=80, rows=24, history_limit=1)


def test_a_stream_beats_not_while_it_sends_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only once nothing else went for HEARTBEAT."""
    monkeypatch.setattr(streams, "HEARTBEAT", 0.5)
    fake = FakeSocket()

    async def scenario() -> None:
        sender = streams.Sender(cast("WebSocket", fake))
        async with sender.beating():
            await sender.screen(SIZE, b"screen")
            for _ in range(50):  # for 1 s, twice HEARTBEAT
                await asyncio.sleep(0.02)
                await sender.binary(b"output")
            await asyncio.sleep(streams.HEARTBEAT * 1.5)

    asyncio.run(scenario())
    texts = [data for _, data in fake.sent if isinstance(data, str)]
    assert [json.loads(text).keys() for text in texts] == [{"screen", "length"}, {"heartbeat"}]
    assert fake.sent[1][1] == b"screen"
    beat_at = next(at for at, data in fake.sent if isinstance(data, str) and "heartbeat" in data)
    assert beat_at - fake.sent[-2][0] >= streams.HEARTBEAT  # after the last output


def test_a_stream_beats_not_between_a_screen_and_its_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also when a heartbeat is due while the Screen waits to be sent to a slow client."""
    monkeypatch.setattr(streams, "HEARTBEAT", 0.1)
    fake = FakeSocket(slow=3 * streams.HEARTBEAT)

    async def scenario() -> None:
        sender = streams.Sender(cast("WebSocket", fake))
        async with sender.beating():
            await sender.screen(SIZE, b"screen")
            await asyncio.sleep(streams.HEARTBEAT * 1.5)

    asyncio.run(scenario())
    screen = json.dumps({"screen": SIZE, "length": 6})
    assert [data for _, data in fake.sent][:2] == [screen, b"screen"]
    assert "heartbeat" in json.loads(fake.sent[2][1])


@pytest.mark.parametrize(
    ("data", "parts"),
    [(b"0123456789", [b"0123", b"4567", b"89"]), (b"01234567", [b"0123", b"4567"]), (b"", [])],
)
def test_a_screen_goes_in_parts(
    monkeypatch: pytest.MonkeyPatch, data: bytes, parts: list[bytes]
) -> None:
    """Of at most SCREEN_PART bytes each, after its JSON, which says how many there are."""
    monkeypatch.setattr(streams, "SCREEN_PART", 4)
    fake = FakeSocket()
    asyncio.run(streams.Sender(cast("WebSocket", fake)).screen(SIZE, data))
    sent = [data for _, data in fake.sent]
    assert sent == [json.dumps({"screen": SIZE, "length": len(data)}), *parts]


def test_a_stream_sends_a_large_screen_in_parts(
    client: TestClient,
    paths: Paths,
    keeper: TmuxKeeper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So that a slow link brings a message often enough; acknowledged as binary bytes."""
    monkeypatch.setattr(streams, "SCREEN_PART", 1024)
    script = "seq 1 3000; sleep 600"
    terminal = created(client, tmp_path, name="seq", command=["sh", "-c", script])
    eventually(lambda: "3000" in tmux(keeper, "capture-pane", "-p", "-t", "seq"))
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        screen = json.loads(until(socket, "screen")[-1])
        parts: list[bytes] = []
        while sum(map(len, parts)) < screen["length"]:
            parts.append(cast("bytes", received(socket)))
        assert sum(map(len, parts)) == screen["length"]
        assert len(parts) > 1
        assert all(len(part) <= streams.SCREEN_PART for part in parts)
        assert b"3000" in b"".join(parts)
        socket.send_json({"ack": screen["length"]})
        socket.send_bytes(b"x")  # echoed by the terminal, as sleep reads nothing
        until(socket, b"x")


def test_a_view_that_lags_still_hears_heartbeats(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its output held by flow control, it is not taken for a connection that stalled."""
    monkeypatch.setattr(streams, "HIGH", 16 * 1024)
    monkeypatch.setattr(streams, "LOW", 4 * 1024)
    monkeypatch.setattr(streams, "HEARTBEAT", 0.2)
    terminal = created(
        client, tmp_path, name="seq", command=["sh", "-c", "seq 1 200000; sleep 600"]
    )
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        sent = 0
        while sent <= streams.HIGH:  # acknowledging nothing
            if isinstance(message := received(socket), bytes):
                sent += len(message)
        while isinstance(message := received(socket), bytes) or "heartbeat" not in message:
            pass


def _stalled(port: int, terminal_id: str, paths: Paths) -> sockets.socket:
    """A client of a stream that, once shown its Screen, reads nothing more, so answers no ping:
    as one half open after a suspend, its connection never closing."""
    url = f"ws://127.0.0.1:{port}/api/terminals/{terminal_id}/stream"
    protocol = ClientProtocol(parse_uri(url))
    connection = sockets.create_connection(("127.0.0.1", port), timeout=10)

    def until_received(wanted: Callable[[object], bool]) -> None:
        """Reads until an event is `wanted`, answering pings meanwhile."""
        while not any(wanted(event) for event in protocol.events_received()):
            data = connection.recv(65536)
            assert data, "the Server closed the connection"
            protocol.receive_data(data)
            connection.sendall(b"".join(protocol.data_to_send()))

    protocol.send_request(protocol.connect())
    connection.sendall(b"".join(protocol.data_to_send()))
    until_received(lambda event: isinstance(event, Response))
    first = {"token": token.token(paths), "columns": 80, "rows": 24}
    protocol.send_text(json.dumps(first).encode())
    connection.sendall(b"".join(protocol.data_to_send()))
    until_received(lambda event: isinstance(event, Frame) and event.opcode is Opcode.BINARY)
    return connection


def test_uvicorn_pings_as_we_say(paths: Paths) -> None:
    app = create_app(paths, Counts(), "0.1.0", FakeWatcher().observe, None)
    config = daemon_server.uvicorn_config(app)
    assert (config.ws_ping_interval, config.ws_ping_timeout) == (
        daemon_server.PING_INTERVAL,
        daemon_server.PING_TIMEOUT,
    )


def test_a_client_that_stalls_is_closed_by_the_pings_of_uvicorn(
    paths: Paths, keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its stream ends, so its tmux client detaches, without the connection ever closing."""
    monkeypatch.setattr(daemon_server, "PING_INTERVAL", 0.2)
    monkeypatch.setattr(daemon_server, "PING_TIMEOUT", 0.2)
    terminal = terminal_actions.create(paths, tmp_path, name="api", command=["sleep", "600"])
    app = create_app(paths, Counts(), "0.1.0", FakeWatcher().observe, None)
    server = uvicorn.Server(daemon_server.uvicorn_config(app))
    listening = sockets.create_server(("127.0.0.1", 0))
    serving = threading.Thread(target=server.run, kwargs={"sockets": [listening]})
    serving.start()
    try:
        eventually(lambda: server.started)
        stalled = _stalled(listening.getsockname()[1], str(terminal.id), paths)
        with stalled:
            assert keeper.session("api").attached == 1
            eventually(lambda: keeper.session("api").attached == 0)
    finally:
        server.should_exit = True
        serving.join(10)
        listening.close()
    assert not serving.is_alive()


# Flow control.


def test_a_view_that_lags_is_told_of_output_discarded_then_gets_a_screen(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The Server takes no events past HIGH bytes not acknowledged, so the stream discards."""
    monkeypatch.setattr(streams, "HIGH", 16 * 1024)
    monkeypatch.setattr(streams, "LOW", 4 * 1024)
    monkeypatch.setattr(tmux_stream, "QUEUE_LIMIT", 64 * 1024)
    go = tmp_path / "go"
    script = f"while [ ! -e {go} ]; do sleep 0.05; done; seq 1 200000; exec sleep 600"
    terminal = created(client, tmp_path, name="seq", command=["sh", "-c", script])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        sent = 0
        go.touch()
        while sent <= streams.HIGH:  # it sends no more until acknowledged
            if isinstance(message := received(socket), bytes):
                sent += len(message)
        eventually(lambda: "200000" in tmux(keeper, "capture-pane", "-p", "-t", "=seq:"))
        socket.send_json({"ack": sent})  # caught up, all shown
        messages = until(socket, "screen")
        assert '{"discarded": true}' in messages
        assert json.loads(messages[-1])["screen"] == {
            "columns": 80,
            "rows": 24,
            "history_limit": config.settings().terminals.history_limit,
        }
        until(socket, b"200000")  # the output after the Screen, to its end


class FakeStream:
    """A stream that counts the Screens asked of it, and records sizes and colours given."""

    def __init__(self) -> None:
        self.repaints = 0
        self.given: list[tuple[str, int | str, int | str]] = []

    def events(self) -> Any:  # noqa: ANN401
        raise NotImplementedError

    async def keys(self, data: bytes) -> None:
        raise NotImplementedError

    @property
    def detached(self) -> bool:
        return False

    def resize(self, columns: int, rows: int) -> None:
        self.given.append(("resize", columns, rows))

    def colours(self, foreground: str, background: str) -> None:
        self.given.append(("colours", foreground, background))

    def repaint(self) -> None:
        self.repaints += 1

    async def close(self) -> None:
        raise NotImplementedError


def test_the_server_takes_no_events_while_too_much_is_not_acknowledged() -> None:
    async def scenario() -> list[bool]:
        flow = streams.FlowControl(FakeStream())
        flow.sent(streams.HIGH + 1)
        waiting = asyncio.create_task(flow.drain())
        await asyncio.sleep(0)
        blocked = not waiting.done()
        flow.acknowledged(streams.HIGH + 1 - streams.LOW - 1)  # above LOW still
        await asyncio.sleep(0)
        still = not waiting.done()
        flow.acknowledged(1)
        await asyncio.wait_for(waiting, 1)
        return [blocked, still]

    assert asyncio.run(scenario()) == [True, True]


def test_a_screen_is_asked_for_once_the_client_caught_up_after_output_discarded() -> None:
    stream = FakeStream()
    flow = streams.FlowControl(stream)
    flow.sent(streams.HIGH)
    flow.discarded()
    assert stream.repaints == 0
    flow.acknowledged(streams.HIGH - streams.LOW - 1)
    assert stream.repaints == 0
    flow.acknowledged(1)  # down to LOW: caught up
    assert stream.repaints == 1
    flow.acknowledged(streams.HIGH)  # more than sent: as all
    assert (stream.repaints, flow.watermark) == (1, 0)
    flow.discarded()  # caught up already
    assert stream.repaints == 2


#: Steps of flow control, at the bounds of HIGH and LOW.
FLOW_STEPS = st.one_of(
    st.tuples(
        st.just("sent"),
        st.sampled_from([0, 1, streams.LOW, streams.LOW + 1, streams.HIGH, streams.HIGH + 1]),
    ),
    st.tuples(
        st.just("ack"), st.sampled_from([0, 1, streams.LOW, streams.HIGH, 10 * streams.HIGH])
    ),
    st.just(("discarded", 0)),
)


@given(st.lists(FLOW_STEPS, max_size=60))
def test_flow_control_counts_its_watermark_and_asks_a_screen_once_caught_up(
    steps: list[tuple[str, int]],
) -> None:
    """As a model: it stops draining past HIGH and drains again at LOW; output discarded asks one
    Screen, at LOW."""
    stream = FakeStream()
    flow = streams.FlowControl(stream)
    watermark, drained, due, repaints = 0, True, False, 0
    for step, count in steps:
        if step == "sent":
            flow.sent(count)
            watermark += count
            drained &= watermark <= streams.HIGH
        elif step == "ack":
            flow.acknowledged(count)
            watermark = max(0, watermark - count)
            drained |= watermark <= streams.LOW
        else:
            flow.discarded()
            due = True
        if due and watermark <= streams.LOW:
            due, repaints = False, repaints + 1
        assert (flow.watermark, stream.repaints) == (watermark, repaints)
        assert flow._drained.is_set() == drained  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


class AckingSocket(FakeSocket):
    """A client that acknowledges each binary message as it arrives, while the Server still
    sends: as a slow connection gives the parts of a Screen one by one."""

    def __init__(self, flow: streams.FlowControl) -> None:
        super().__init__()
        self.flow = flow

    @override
    async def send_bytes(self, data: bytes) -> None:
        await super().send_bytes(data)
        self.flow.acknowledged(len(data))


class EventsStream(FakeStream):
    """A stream that gives the events listed, then ends."""

    def __init__(self, *given: Event) -> None:
        super().__init__()
        self._given = given

    @override
    def events(self) -> AsyncIterator[Event]:
        async def given() -> AsyncIterator[Event]:
            for event in self._given:
                yield event

        return given()


def test_bytes_acknowledged_while_they_are_sent_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Screen larger than HIGH, acknowledged part by part before its send returns, leaves
    a watermark of 0: the output after it goes."""
    monkeypatch.setattr(streams, "SCREEN_PART", streams.LOW)
    stream = EventsStream(
        Screen(data=b"s" * (streams.HIGH + 1), columns=80, rows=24, history_limit=1),
        Output(data=b"o" * streams.HIGH),
        Output(data=b"after"),
    )
    fake = AckingSocket(streams.FlowControl(stream))
    sender = streams.Sender(cast("WebSocket", fake))

    async def scenario() -> None:
        await asyncio.wait_for(streams._send_events(sender, stream, fake.flow), 1)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    asyncio.run(scenario())
    assert (fake.sent[-1][1], fake.flow.watermark) == (b"after", 0)


ENDED_AT = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("ending", "sent"),
    [
        (
            Ending(3, None, ENDED_AT),
            {"exit_status": 3, "exit_signal": None, "exit_signal_name": None},
        ),
        (
            Ending(None, 15, ENDED_AT),
            {"exit_status": None, "exit_signal": 15, "exit_signal_name": "SIGTERM"},
        ),
        (
            Ending(None, 99, None),
            {"exit_status": None, "exit_signal": 99, "exit_signal_name": None},
        ),
    ],
)
def test_an_ended_program_is_sent_in_the_words_of_terminal_json(
    ending: Ending, sent: dict[str, Any]
) -> None:
    """With the name this Machine gives the signal, if any, and when it ended, if known."""
    stream = EventsStream(Ended(ending))
    fake = FakeSocket()
    sender = streams.Sender(cast("WebSocket", fake))

    async def scenario() -> None:
        flow = streams.FlowControl(stream)
        await asyncio.wait_for(streams._send_events(sender, stream, flow), 1)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    asyncio.run(scenario())
    ended_at = None if ending.ended_at is None else ending.ended_at.isoformat()
    assert [json.loads(text) for _, text in fake.sent] == [
        {"ended": {**sent, "ended_at": ended_at}}
    ]


def test_a_close_reason_is_cut_between_characters() -> None:
    assert errors.close_reason("tmux failed") == "tmux failed"
    assert errors.close_reason("a" + "€" * 50) == "a" + "€" * 40  # 121 bytes, not 123
    assert len(errors.close_reason("é" * 100).encode()) == 122
    assert errors.close_reason("\udcff") == "?"  # e.g. a path that is not UTF-8


@pytest.mark.parametrize(
    "text",
    [
        '{"ack": true}',
        '{"ack": 1.0}',
        '{"ack": "1"}',
        '{"ack": -1}',
        '{"resize": {"columns": true, "rows": 24}}',
        '{"resize": {"columns": 80, "rows": 1001}}',
        '{"resize": {"columns": 1, "rows": 24}}',
        '{"resize": {"columns": 80}}',
        '{"colours": {"foreground": "#d0d0d0 ", "background": "#000000"}}',
        '{"colours": {"foreground": "red", "background": "#000000"}}',
        '{"close": {"only_at_prompt": 1}}',
        '{"close": {}}',
        '{"unknown": 1}',
        "{}",
        "[1]",
        "not json",
    ],
)
def test_a_message_of_the_client_that_is_wrong_is_passed_over(
    text: str, caplog: pytest.LogCaptureFixture
) -> None:
    stream = FakeStream()
    flow = streams.FlowControl(stream)
    flow.sent(10)
    with caplog.at_level(logging.INFO):
        assert streams._read(text) is None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert (flow.watermark, stream.given) == (10, [])
    assert caplog.messages[0].startswith("passed over a message")


def test_a_message_passed_over_is_logged_without_a_part_of_the_token(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redacted before its excerpt is cut, which would cut the token across, unknown then."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "k" * 43  # as long as the tokens hephaistos makes
    redaction.hide(known)
    with caplog.at_level(logging.INFO):
        assert streams._read("x" * 158 + known) is None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    [message] = caplog.messages
    assert message.endswith(f"{'x' * 158}…'")
    assert "k" * 20 not in message


def test_a_message_of_the_client_acts_by_its_first_key_and_ignores_others() -> None:
    stream = FakeStream()
    flow = streams.FlowControl(stream)
    flow.sent(10)
    for text in (
        '{"ack": 3, "resize": {"columns": 80, "rows": 24}, "extra": 1}',
        '{"resize": {"columns": 2, "rows": 1000, "extra": 1}}',
        '{"colours": {"foreground": "#D0d0d0", "background": "#000000"}}',
    ):
        read = streams._read(text)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        assert read is not None
        assert "close" not in read
        streams._take(read, stream, flow)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert flow.watermark == 7
    assert stream.given == [("resize", 2, 1000), ("colours", "#D0d0d0", "#000000")]
