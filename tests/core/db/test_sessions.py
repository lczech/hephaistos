import itertools
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from hephaistos.core.db import sessions
from hephaistos.core.db.sessions import SCHEMA, SCHEMA_VERSION, read_session, write_session
from hephaistos.core.db.tables import Category, Table
from hephaistos.core.registry import machines, repositories
from hephaistos.core.utils.errors import (
    AlreadySetUpError,
    DatabaseBusyError,
    NotSetUpError,
    SchemaMismatchError,
)
from hephaistos.core.utils.ids import Timestamp
from hephaistos.core.utils.paths import Paths
from support import Spawn


def _clock(paths: Paths) -> Timestamp:
    with read_session(paths) as session:
        value = session.meta("clock")
    assert isinstance(value, int)
    return Timestamp(value)


def test_tables_match_schema() -> None:
    in_schema = set(re.findall(r"CREATE TABLE (\w+)", SCHEMA))
    assert in_schema == {table.value for table in Table}


def test_schema_is_read_as_utf8_whatever_the_locale() -> None:
    """Its comments are not all ASCII; another encoding would fail, or hash it otherwise."""
    # ASCII, as Python leaves it with neither UTF-8 mode nor the C locale coerced to C.UTF-8.
    env = os.environ | {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    code = "from hephaistos.core.db.sessions import SCHEMA_HASH; print(SCHEMA_HASH)"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, encoding="utf-8", env=env, check=False
    )
    assert (result.returncode, result.stdout.strip()) == (0, sessions.SCHEMA_HASH), result.stderr
    assert not SCHEMA.isascii()


def test_table_categories() -> None:
    assert Table.META.category is Category.LOCAL
    assert Table.REGISTRY_CLONES.category is Category.REGISTRY
    assert Table.STATE_WORKTREES.category is Category.STATE
    assert Table.EVENTS.category is Category.EVENTS


def test_sessions_need_setup(paths: Paths) -> None:
    with pytest.raises(NotSetUpError), read_session(paths):
        pass
    with pytest.raises(NotSetUpError), write_session(paths):
        pass


def test_setup_only_once(machine: Paths) -> None:
    with pytest.raises(AlreadySetUpError):
        machines.set_up(machine)


def test_failed_setup_leaves_nothing_set_up(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("crash during setup")

    with monkeypatch.context() as fault:
        fault.setattr(machines, "add", fail)
        with pytest.raises(RuntimeError):
            machines.set_up(paths)
        assert not paths.database.exists()
        assert list(paths.data_dir.iterdir()) == []

    machines.set_up(paths)
    assert paths.database.exists()


def test_leftovers_of_a_killed_setup_are_removed(paths: Paths) -> None:
    paths.data_dir.mkdir(parents=True)
    building = paths.database.with_name(paths.database.name + ".new")
    for leftover in (building, Path(f"{building}-wal"), Path(f"{building}-shm")):
        leftover.write_bytes(b"not a database")
    machines.set_up(paths)
    with read_session(paths) as session:
        assert repositories.summaries(session) == []
    assert not [path for path in paths.data_dir.iterdir() if ".new" in path.name]


def test_journal_mode_follows_filesystem(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    def network(_: Paths) -> bool:
        return True

    monkeypatch.setattr(sessions, "data_dir_is_network", network)
    machines.set_up(paths)
    with read_session(paths) as session:
        assert session.journal_mode == "delete"


def test_local_filesystem_uses_wal(machine: Paths) -> None:
    with read_session(machine) as session:
        assert session.journal_mode == "wal"


def test_read_session_cannot_write(machine: Paths) -> None:
    with (
        read_session(machine) as session,
        pytest.raises(sqlite3.OperationalError, match="readonly"),
    ):
        session.conn.execute("DELETE FROM events")


def test_write_session_persists_clock(machine: Paths) -> None:
    before = _clock(machine)
    with write_session(machine) as session:
        first = session.tick()
        second = session.tick()
    assert before < first < second
    assert _clock(machine) == second
    with write_session(machine) as session:
        assert session.tick() > second


def _add_and_fail(paths: Paths) -> None:
    with write_session(paths) as session:
        repositories.register(session, "lost")
        raise ValueError("rolled back")


def test_events_are_logged_once_committed(machine: Paths, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    with pytest.raises(ValueError, match="rolled back"):
        _add_and_fail(machine)
    [rolled_back] = caplog.records
    assert rolled_back.levelname == "WARNING"
    assert rolled_back.getMessage() == "rolled back: ValueError: rolled back"
    assert vars(rolled_back)["events"] == 1
    assert rolled_back.exc_info is None
    caplog.clear()
    with write_session(machine) as session:
        added = repositories.register(session, "kept")
    [logged] = caplog.records
    assert logged.getMessage() == "recorded repository.registered"
    assert getattr(logged, "subject") == added.id  # noqa: B009 - an extra field


WRITER = """
import sys, time
from pathlib import Path
from hephaistos.core.db.sessions import write_session
from hephaistos.core.registry import repositories
from hephaistos.core.utils.paths import Paths

paths = Paths.from_environment()
while not Path(sys.argv[3]).exists():  # all start together
    time.sleep(0.001)
for number in range(int(sys.argv[2])):
    with write_session(paths) as session:
        repositories.register(session, f"{sys.argv[1]}-{number}")
        time.sleep(0.002)  # holds the lock a while, so that the others wait
    time.sleep(0.001)  # lets the others take their turn
"""


def test_concurrent_writers_wait_and_keep_the_clock_in_commit_order(
    machine: Paths, tmp_path: Path, spawned: Spawn
) -> None:
    writers, sessions_each = 4, 25
    start = tmp_path / "start"
    processes = [
        spawned(
            [sys.executable, "-c", WRITER, f"writer{index}", str(sessions_each), str(start)],
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        for index in range(writers)
    ]
    start.touch()
    for process in processes:
        _, errors = process.communicate(timeout=60)
        assert process.returncode == 0, errors
    with read_session(machine) as session:
        times = [
            row[0]
            for row in session.conn.execute(
                "SELECT recorded_at FROM events WHERE kind = 'repository.registered' ORDER BY rowid"
            )
        ]
        names = {row[0] for row in session.conn.execute("SELECT name FROM registry_repositories")}
    assert len(times) == writers * sessions_each
    assert all(earlier < later for earlier, later in itertools.pairwise(times))
    assert _clock(machine) == times[-1]
    assert len(names) == writers * sessions_each


def test_reading_does_not_wait_for_a_write_session(machine: Paths) -> None:
    with write_session(machine) as session:
        repositories.register(session, "pending")
        with read_session(machine) as reading:
            assert repositories.summaries(reading) == []
    with read_session(machine) as reading:
        assert [summary.repository.name for summary in repositories.summaries(reading)] == [
            "pending"
        ]


def test_database_busy_too_long_is_reported(
    machine: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "BUSY_TIMEOUT_MS", 50)
    holder = sqlite3.connect(machine.database, autocommit=True)
    try:
        holder.execute("BEGIN IMMEDIATE")  # another writer, writing for long
        busy = r"^the database is locked \(waited 0\.05 s\); try again$"
        with pytest.raises(DatabaseBusyError, match=busy), write_session(machine):
            pass
        with read_session(machine) as session:  # reading does not wait
            assert session.clock_value > 0
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_write_session_rolls_back_on_error(machine: Paths) -> None:
    def delete_events_then_fail() -> None:
        with write_session(machine) as session:
            session.tick()
            session.conn.execute("DELETE FROM events")
            raise RuntimeError

    before = _clock(machine)
    with pytest.raises(RuntimeError):
        delete_events_then_fail()
    assert _clock(machine) == before
    with read_session(machine) as session:
        assert session.conn.execute("SELECT count(*) FROM events").fetchone()[0] > 0


@pytest.mark.parametrize(
    ("version", "schema_hash", "message"),
    [
        (
            SCHEMA_VERSION - 1,
            "old",
            (
                rf"has schema {SCHEMA_VERSION - 1};"
                rf" this version of hephaistos needs {SCHEMA_VERSION}: .*setup --reset"
            ),
        ),
        (
            SCHEMA_VERSION + 1,
            "new",
            rf"has schema {SCHEMA_VERSION + 1}, newer .*`hephaistos daemon restart`",
        ),
        (
            SCHEMA_VERSION,
            "changed",
            (
                rf"schema {SCHEMA_VERSION},"
                r" which differs from that of this version of hephaistos: .*--reset"
            ),
        ),
    ],
)
def test_another_schema_is_reported_by_how_it_differs(
    machine: Paths, version: int, schema_hash: str, message: str
) -> None:
    with sqlite3.connect(machine.database) as conn:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_hash'", (schema_hash,))
    conn.close()
    with pytest.raises(SchemaMismatchError, match=message), read_session(machine):
        pass
