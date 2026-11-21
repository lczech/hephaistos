"""The Terminals through the Server: the actions, and the stream of a Terminal View."""

import asyncio
import json
import logging
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from hephaistos.core.observers import terminals as observer
from hephaistos.core.registry import machines
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon.server import streams, token
from hephaistos.daemon.server.app import create_app
from hephaistos.daemon.server.guard import Counts
from support import FakeWatcher, eventually

pytestmark = pytest.mark.tmux

ORIGIN = "http://127.0.0.1:8264"


@pytest.fixture(autouse=True)
def laptop(paths: Paths, keeper: TmuxKeeper) -> None:
    """This Machine, its Keeper that of this test, its server ended afterwards."""
    del keeper
    machines.set_up(paths, "laptop")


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


def tmux(keeper: TmuxKeeper, *args: str) -> str:
    command = [keeper.binary, "-L", keeper.socket, *args]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout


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


@pytest.mark.parametrize("how", ["close", "kill"])
def test_close_or_kill_a_terminal(client: TestClient, tmp_path: Path, how: str) -> None:
    terminal = created(client, tmp_path, command=["sleep", "600"])
    path = f"/api/terminals/{terminal['id']}"
    assert client.post(f"{path}/{how}").status_code == 204
    assert client.get(path).status_code == 404
    assert client.post(f"{path}/{how}").status_code == 404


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
    assert "its last screen is gone" in answer.json()["error"]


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
        assert json.loads(received(socket)) == {"screen": {"columns": 100, "rows": 30}}
        assert isinstance(received(socket), bytes)
        socket.send_bytes(b"echo h''ello\r")
        until(socket, b"hello")
        socket.send_json({"resize": {"columns": 90, "rows": 20}})
        assert '{"resized": {"columns": 90, "rows": 20}}' in until(socket, "resized")
    eventually(lambda: keeper.session("sh").attached == 0)  # closing it detached


def test_a_stream_is_refused_without_the_token_or_a_size(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path, command=["sleep", "600"])
    for first in ({"token": "wrong", "columns": 80, "rows": 24}, {"token": token.token(paths)}):
        with connect(client, terminal["id"]) as socket:
            socket.send_json(first)
            with pytest.raises(WebSocketDisconnect) as refused:
                received(socket)
            assert refused.value.code == streams.REFUSED


def test_a_stream_says_why_nothing_shows(
    client: TestClient, paths: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    lost = created(client, tmp_path, name="lost")
    tmux(keeper, "kill-server")
    observer.observe(paths, keeper)
    for terminal_id, why in ((str(uuid.uuid4()), "closed"), (lost["id"], "lost")):
        with connect(client, terminal_id) as socket:
            opened(socket, paths)
            assert json.loads(received(socket)) == {"gone": why}
            with pytest.raises(WebSocketDisconnect) as closed:
                received(socket)
            assert closed.value.code == 1000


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
        assert ended["ended"]["status"] == 3
        assert client.post(f"/api/terminals/{terminal['id']}/close").status_code == 204
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed"}


def test_a_stream_ends_once_its_shell_exits(
    client: TestClient, paths: Paths, tmp_path: Path
) -> None:
    terminal = created(client, tmp_path)
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        socket.send_bytes(b"exit\r")
        assert json.loads(until(socket, "gone")[-1]) == {"gone": "closed"}


def test_a_stream_closes_once_the_token_is_renewed(
    client: TestClient, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(streams, "TOKEN_CHECK", 0.05)
    terminal = created(client, tmp_path, command=["sleep", "600"])
    with connect(client, terminal["id"]) as socket:
        opened(socket, paths)
        until(socket, "screen")
        token.renew(paths)
        with pytest.raises(WebSocketDisconnect) as closed:
            until(socket, "never")
        assert closed.value.code == streams.REFUSED


def test_a_stream_passes_over_messages_it_cannot_read(
    client: TestClient, paths: Paths, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    terminal = created(client, tmp_path, name="sh")
    with connect(client, terminal["id"]) as socket, caplog.at_level(logging.INFO):
        opened(socket, paths)
        until(socket, "screen")
        for message in ("not json", "[1]", '{"ack": -1}', '{"resize": {"columns": 1}}', "{}"):
            socket.send_text(message)
        socket.send_json({"colours": {"foreground": "red", "background": "#000000"}})
        socket.send_bytes(b"echo st''ill\r")
        until(socket, b"still")
    passed = [r for r in caplog.messages if r.startswith("passed over a message")]
    assert len(passed) == 6


# Flow control.


class FakeStream:
    """A stream that counts the Screens asked of it."""

    def __init__(self) -> None:
        self.repaints = 0

    def events(self) -> Any:  # noqa: ANN401
        raise NotImplementedError

    def keys(self, data: bytes) -> None:
        raise NotImplementedError

    def resize(self, columns: int, rows: int) -> None:
        raise NotImplementedError

    def colours(self, foreground: str, background: str) -> None:
        raise NotImplementedError

    def repaint(self) -> None:
        self.repaints += 1

    async def close(self) -> None:
        raise NotImplementedError


def test_the_server_takes_no_events_while_too_much_is_not_acknowledged() -> None:
    async def scenario() -> list[bool]:
        flow = streams.Flow(FakeStream())
        flow.sent(streams.HIGH + 1)
        waiting = asyncio.create_task(flow.room())
        await asyncio.sleep(0)
        blocked = not waiting.done()
        flow.acknowledged(streams.HIGH + 1 - streams.LOW - 1)  # above LOW still
        await asyncio.sleep(0)
        still = not waiting.done()
        flow.acknowledged(1)
        await asyncio.wait_for(waiting, 1)
        return [blocked, still]

    assert asyncio.run(scenario()) == [True, True]


def test_a_screen_is_asked_for_once_the_client_caught_up_after_a_drop() -> None:
    stream = FakeStream()
    flow = streams.Flow(stream)
    flow.sent(1000)
    flow.dropped()
    assert stream.repaints == 0
    flow.acknowledged(999)
    assert stream.repaints == 0
    flow.acknowledged(5)  # more than sent: as caught up
    assert (stream.repaints, flow.pending) == (1, 0)
    flow.dropped()  # caught up already
    assert stream.repaints == 2
