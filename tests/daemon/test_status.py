import fcntl
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hephaistos.core import serialize
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status
from hephaistos.daemon.errors import NotStartedError
from hephaistos.daemon.status import Check, Checked, PassStatus, ServerStatus, Status

STARTED = datetime(2026, 10, 10, 6, 0, tzinfo=UTC)
LATER = STARTED + timedelta(minutes=2)
WRITTEN = Status(
    41233,
    "0.1.0",
    STARTED,
    parts=("watcher", "server"),
    watcher=PassStatus(STARTED, 0.4, None, "api", ("terminals not observed: tmux is gone",)),
    server=ServerStatus("127.0.0.1:8264", listening=True, requests=3, last_request_at=LATER),
    checks=Checked(
        STARTED,
        (Check("git", "ok", "2.43.0, /usr/bin/git"), Check("ionice", "note", "missing", "install")),
    ),
    paths=serialize.hephaistos_paths_json(Paths(Path("/c"), Path("/d"), Path("/s"))),
)


def test_written_and_read(tmp_path: Path) -> None:
    status.write(tmp_path, WRITTEN)
    assert status.read(tmp_path) == WRITTEN
    assert WRITTEN.last_seen_at == LATER
    assert [path.name for path in tmp_path.iterdir()] == [status.STATUS_NAME]


def test_read_from_a_daemon_before_paths(tmp_path: Path) -> None:
    status.write(tmp_path, WRITTEN)
    path = tmp_path / status.STATUS_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["paths"]
    path.write_text(json.dumps(data), encoding="utf-8")
    found = status.read(tmp_path)
    assert found is not None
    assert found.paths is None


@pytest.mark.parametrize("text", [None, "", "[]", '{"pid": 1}', "not json"])
def test_unreadable_is_none(tmp_path: Path, text: str | None) -> None:
    if text is not None:
        (tmp_path / status.STATUS_NAME).write_text(text, encoding="utf-8")
    assert status.read(tmp_path) is None


@pytest.mark.parametrize(
    ("part", "field", "value"),
    [
        (None, "pid", True),
        (None, "parts", "watcher"),
        ("watcher", "trigger", "timer"),
        ("watcher", "duration", "0.4"),
        ("server", "listening", "false"),
        ("server", "requests", 3.0),
        ("paths", "data", {"path": "/d", "exists": "no", "size": None}),
        ("paths", "code", {"path": "/c", "exists": True, "size": None}),  # not saying `checkout`
    ],
)
def test_values_of_another_type_are_unreadable(
    tmp_path: Path, part: str | None, field: str, value: object
) -> None:
    status.write(tmp_path, WRITTEN)
    path = tmp_path / status.STATUS_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    (data if part is None else data[part])[field] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    assert status.read(tmp_path) is None


@pytest.mark.parametrize(("field", "value"), [("outcome", "fine"), ("fix", 1), ("name", None)])
def test_checks_of_another_type_are_unreadable(tmp_path: Path, field: str, value: object) -> None:
    status.write(tmp_path, WRITTEN)
    path = tmp_path / status.STATUS_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    data["checks"]["checks"][0][field] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    assert status.read(tmp_path) is None


def test_lock_held_once(tmp_path: Path) -> None:
    status.write(tmp_path, Status(41233, "0.1.0", datetime.now(UTC)))
    message = r"already running on this machine \(pid 41233\)"
    with status.held_lock(tmp_path), pytest.raises(NotStartedError, match=message):  # noqa: SIM117
        with status.held_lock(tmp_path):
            pass
    with status.held_lock(tmp_path):  # released
        pass


def test_a_starting_daemon_waits_while_the_lock_is_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looking = os.open(tmp_path / status.LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(looking, fcntl.LOCK_SH)  # as `is_running` takes it, for a moment
    waited: list[float] = []

    def done_looking(seconds: float) -> None:
        waited.append(seconds)
        os.close(looking)

    monkeypatch.setattr(status.time, "sleep", done_looking)
    with status.held_lock(tmp_path):
        pass
    assert waited == [status.LOCK_RETRY]
