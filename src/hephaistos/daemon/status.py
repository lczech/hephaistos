"""The Daemon's lock, held while it runs, and its status file, saying how its parts are doing.

The kernel releases the lock when the process ends, however it ends, so whoever can take the
lock knows that no Daemon runs. The status file is replaced as a whole, never half written.
"""

import fcntl
import json
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from hephaistos.core.serialize import CodeJson, HephaistosPathsJson, PathJson
from hephaistos.core.utils.paths import DAEMON_STATUS_NAME, private_directory
from hephaistos.daemon.errors import NotStartedError

LOCK_NAME = "daemon.lock"
LOCK_WAIT = 1.0  # seconds a starting Daemon waits for the lock, which `is_running` takes briefly
LOCK_RETRY = 0.05  # seconds between attempts
STATUS_NAME = DAEMON_STATUS_NAME

Trigger = Literal["watcher", "api"]  # what asked for a pass: the timer, or a request

type Outcome = Literal["ok", "problem", "note"]  # of a check (`checks.py`)


@dataclass(frozen=True)
class PassStatus:
    """How the Watcher's last pass went."""

    finished_at: datetime
    duration: float  # seconds
    error: str | None = None
    trigger: Trigger = "watcher"
    problems: tuple[str, ...] = ()  # what it could not observe; the next pass without clears them


@dataclass(frozen=True)
class Check:
    """What a check of the setup found about one thing, e.g. git (`checks.py`)."""

    name: str  # what it checked, e.g. `git`
    outcome: Outcome
    text: str  # what it found
    fix: str | None = None  # what to do, for a problem or a note


@dataclass(frozen=True)
class Checked:
    """The checks the Daemon ran last, and when."""

    at: datetime
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class ServerStatus:
    """How the Server is doing; its counts are since the Daemon started."""

    address: str  # e.g. `127.0.0.1:8264`
    listening: bool
    error: str | None = None  # why it does not listen
    requests: int = 0  # answered, with the token
    last_request_at: datetime | None = None
    refused: int = 0  # for a wrong or missing token, or a foreign host
    live: int = 0  # live connections open, e.g. GUIs

    @property
    def port(self) -> int:
        """The port it listens on, or tries to."""
        return int(self.address.rpartition(":")[2])


@dataclass(frozen=True)
class Status:
    """What a Daemon says about itself; `stopped_at` is None while it runs, or if it crashed."""

    pid: int
    version: str
    started_at: datetime
    stopped_at: datetime | None = None
    parts: tuple[str, ...] = ()  # those running
    watcher: PassStatus | None = None  # its last pass
    server: ServerStatus | None = None
    checks: Checked | None = None  # at its start, and when the GUI asked
    paths: HephaistosPathsJson | None = None  # where it keeps its files, as it started; unsized

    @property
    def last_seen_at(self) -> datetime:
        """When it last showed signs of life."""
        signs = [self.started_at]
        if self.watcher is not None:
            signs.append(self.watcher.finished_at)
        if self.server is not None and self.server.last_request_at is not None:
            signs.append(self.server.last_request_at)
        return max(signs)


def _at(value: datetime | None) -> str | None:
    """A time as JSON."""
    return None if value is None else value.isoformat()


def _of[T](value: object, kind: type[T]) -> T:
    """A JSON value that must be of this type; `True` is not an int here, nor `"false"` a bool."""
    if type(value) is not kind:
        raise TypeError(f"not a {kind.__name__}: {value!r}")
    return cast("T", value)


def _optional[T](value: object, kind: type[T]) -> T | None:
    """A JSON value of this type, or null."""
    return None if value is None else _of(value, kind)


def _from_at(value: object) -> datetime | None:
    """A time from JSON."""
    return None if value is None else datetime.fromisoformat(_of(value, str))


def _trigger(value: object) -> Trigger:
    """What asked for a pass, from JSON."""
    match _of(value, str):
        case "watcher" | "api" as trigger:
            return trigger
        case other:
            raise ValueError(f"not a trigger: {other!r}")


def _texts(value: object) -> tuple[str, ...]:
    """A JSON list of text."""
    return tuple(_of(item, str) for item in cast("list[object]", _of(value, list)))


def _outcome(value: object) -> Outcome:
    """What a check found, from JSON."""
    match _of(value, str):
        case "ok" | "problem" | "note" as outcome:
            return outcome
        case other:
            raise ValueError(f"not an outcome: {other!r}")


def _checked_json(checked: Checked) -> dict[str, object]:
    """The checks of the Daemon as JSON values."""
    return {
        "at": _at(checked.at),
        "checks": [
            {"name": check.name, "outcome": check.outcome, "text": check.text, "fix": check.fix}
            for check in checked.checks
        ],
    }


def _checked_from(data: Any) -> Checked:  # noqa: ANN401 - JSON, checked here
    """The checks of the Daemon from their JSON values; raises if any do not fit."""
    return Checked(
        datetime.fromisoformat(_of(data["at"], str)),
        tuple(
            Check(
                _of(check["name"], str),
                _outcome(check["outcome"]),
                _of(check["text"], str),
                _optional(check["fix"], str),
            )
            for check in cast("list[Any]", _of(data["checks"], list))
        ),
    )


def _path_from(data: Any) -> PathJson:  # noqa: ANN401 - JSON, checked here
    """A directory from JSON."""
    return PathJson(
        path=_of(data["path"], str),
        exists=_of(data["exists"], bool),
        size=_optional(data["size"], int),
    )


def _paths_from(data: Any) -> HephaistosPathsJson | None:  # noqa: ANN401 - JSON, checked here
    """The directories of the Daemon from JSON; None from a Daemon before they were recorded."""
    if data is None:
        return None
    return HephaistosPathsJson(
        code=CodeJson(**_path_from(data["code"]), checkout=_of(data["code"]["checkout"], bool)),
        config=_path_from(data["config"]),
        data=_path_from(data["data"]),
        logs=_path_from(data["logs"]),
        desktop=_path_from(data["desktop"]),
    )


def _status_json(status: Status) -> dict[str, object]:
    """A status as JSON values."""
    passed, server = status.watcher, status.server
    return {
        "pid": status.pid,
        "version": status.version,
        "started_at": _at(status.started_at),
        "stopped_at": _at(status.stopped_at),
        "parts": list(status.parts),
        "watcher": None
        if passed is None
        else {
            "finished_at": _at(passed.finished_at),
            "duration": passed.duration,
            "error": passed.error,
            "trigger": passed.trigger,
            "problems": list(passed.problems),
        },
        "server": None
        if server is None
        else {
            "address": server.address,
            "listening": server.listening,
            "error": server.error,
            "requests": server.requests,
            "last_request_at": _at(server.last_request_at),
            "refused": server.refused,
            "live": server.live,
        },
        "checks": None if status.checks is None else _checked_json(status.checks),
        "paths": status.paths,
    }


def _status_from(data: Any) -> Status:  # noqa: ANN401 - JSON, checked here
    """A status from its JSON values; raises if any do not fit."""
    passed, server = data["watcher"], data["server"]
    return Status(
        pid=_of(data["pid"], int),
        version=_of(data["version"], str),
        started_at=datetime.fromisoformat(_of(data["started_at"], str)),
        stopped_at=_from_at(data["stopped_at"]),
        parts=_texts(data["parts"]),
        watcher=None
        if passed is None
        else PassStatus(
            datetime.fromisoformat(_of(passed["finished_at"], str)),
            _of(passed["duration"], float),
            _optional(passed["error"], str),
            _trigger(passed["trigger"]),
            _texts(passed["problems"]),
        ),
        server=None
        if server is None
        else ServerStatus(
            address=_of(server["address"], str),
            listening=_of(server["listening"], bool),
            error=_optional(server["error"], str),
            requests=_of(server["requests"], int),
            last_request_at=_from_at(server["last_request_at"]),
            refused=_of(server["refused"], int),
            live=_of(server["live"], int),
        ),
        checks=None if data["checks"] is None else _checked_from(data["checks"]),
        paths=_paths_from(data.get("paths")),  # `get`: a running Daemon may be older
    )


def write(directory: Path, status: Status) -> None:
    """Replaces the status file in `directory` as a whole."""
    path = directory / STATUS_NAME
    written = path.with_name(f"{path.name}.new")
    written.write_text(json.dumps(_status_json(status), indent=2) + "\n")
    written.replace(path)


def read(directory: Path) -> Status | None:
    """The status file in `directory`; None if there is none, or it cannot be read."""
    try:
        return _status_from(json.loads((directory / STATUS_NAME).read_text()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _locked(descriptor: int, operation: int) -> bool:
    """Whether `flock` got the lock, waiting LOCK_WAIT at most, e.g. while `is_running` looks."""
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOCK_RETRY)
        else:
            return True


@contextmanager
def held_lock(directory: Path) -> Generator[None]:
    """Holds the Daemon's lock in `directory`; raises NotStartedError if another Daemon has it."""
    private_directory(directory)
    descriptor = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if not _locked(descriptor, fcntl.LOCK_EX):
            running = read(directory)
            pid = f" (pid {running.pid})" if running else ""
            raise NotStartedError(f"a daemon is already running on this machine{pid}")
        yield
    finally:
        os.close(descriptor)  # releases the lock


def is_running(directory: Path) -> bool:
    """Whether a Daemon holds the lock in `directory`."""
    try:
        descriptor = os.open(directory / LOCK_NAME, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)  # released by closing
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(descriptor)
