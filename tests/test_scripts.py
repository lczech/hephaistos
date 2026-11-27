"""The development scripts under scripts/, run as a developer runs them, on throwaway checkouts."""

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import guards
from hephaistos.core.db.sessions import SCHEMA_VERSION, read_session, write_session
from hephaistos.core.registry import machines, repositories
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status
from support import ROOT, create, git


def worktree_with_scripts(tmp_path: Path, name: str) -> Path:
    """A git worktree `name` of a new repository, holding a copy of our scripts."""
    main = create(tmp_path / "main")
    worktree = tmp_path / "worktrees" / name
    git(main, "worktree", "add", "--quiet", str(worktree))
    shutil.copytree(ROOT / "scripts", worktree / "scripts")
    return worktree


def worktree_gui(worktree: Path, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs the script in the environment of the test, as the guards made it, with the system
    tools alone on its PATH, so that it finds no uv or hephaistos of the user; but first the
    failing systemctl and loginctl of the guards."""
    return subprocess.run(
        ["sh", str(worktree / "scripts" / "worktree_gui.sh"), *args],
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(guards.failing_tools()), "/usr/bin", "/bin"]),
            "HOME": str(root.parent),
            "WORKTREE_GUI_ROOT": str(root),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def instance(root: Path, name: str, worktree: Path | str) -> Path:
    """An instance directory as `worktree_gui.sh start` leaves it, of a Daemon not running."""
    directory = root / name
    (directory / "home").mkdir(parents=True)
    (directory / "worktree").write_text(f"{worktree}\n")
    (directory / "port").write_text("8300\n")
    return directory


@pytest.mark.parametrize("command", ["stop", "remove"])
def test_worktree_gui_leaves_the_instance_of_another_worktree_of_the_same_name(
    tmp_path: Path, command: str
) -> None:
    worktree = worktree_with_scripts(tmp_path, "feature")
    root = tmp_path / "instances"
    theirs = instance(root, "feature", "/elsewhere/feature")

    result = worktree_gui(worktree, root, command)

    assert result.returncode == 1
    assert "/elsewhere/feature" in result.stderr
    assert (theirs / "home").is_dir()


def test_worktree_gui_removes_the_instance_of_this_worktree(tmp_path: Path) -> None:
    worktree = worktree_with_scripts(tmp_path, "feature")
    root = tmp_path / "instances"
    ours = instance(root, "feature", worktree)

    result = worktree_gui(worktree, root, "remove")

    assert result.returncode == 0, result.stderr
    assert not ours.exists()


def migrate_db(*args: str) -> subprocess.CompletedProcess[str]:
    """Runs the script on the database of the HEPHAISTOS_HOME of the test."""
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate_db.py"), *args],
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )


def schema(database: Path) -> dict[str, tuple[str, list[tuple[object, ...]]]]:
    """Each table and index by name: its SQL, as a table renamed by ALTER TABLE has it unquoted,
    and its columns."""
    conn = sqlite3.connect(database)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {
            name: (
                re.sub(r'^CREATE TABLE "(\w+)"', r"CREATE TABLE \1", sql),
                [tuple(row) for row in conn.execute(f'PRAGMA table_info("{name}")')],
            )
            for name, sql in rows
        }
    finally:
        conn.close()


@pytest.fixture
def older(paths: Paths) -> Path:
    """The database of a Machine `laptop` with Repository `proj`, in the shape of an older schema:
    machines lack the column `chassis`, Repositories the collation and check of their name, and
    the index of their names; its version is one less, its hash another."""
    machines.set_up(paths, "laptop")
    with write_session(paths) as session:
        repositories.register(session, "proj")
    conn = sqlite3.connect(paths.database, autocommit=True)
    try:
        (sql,) = conn.execute(
            "SELECT sql FROM sqlite_schema WHERE name = 'registry_repositories'"
        ).fetchone()
        plain = re.sub(r"COLLATE NOCASE CHECK \(.*?\),\n", ",\n", sql, flags=re.DOTALL)
        assert plain != sql
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(f"""
            BEGIN;
            ALTER TABLE registry_machines DROP COLUMN chassis;
            {plain.replace("registry_repositories", "registry_repositories_old", 1)};
            INSERT INTO registry_repositories_old SELECT * FROM registry_repositories;
            DROP TABLE registry_repositories;
            ALTER TABLE registry_repositories_old RENAME TO registry_repositories;
            PRAGMA user_version = {SCHEMA_VERSION - 1};
            UPDATE meta SET value = 'older' WHERE key = 'schema_hash';
            COMMIT;
        """)  # noqa: S608 - our own statements
    finally:
        conn.close()
    return paths.database


def test_migrate_db_brings_a_database_to_the_schema_with_its_data(
    older: Path, tmp_path: Path
) -> None:
    result = migrate_db()

    assert result.returncode == 0, result.stderr
    new = Paths(tmp_path / "new" / "config", tmp_path / "new" / "data", tmp_path / "new" / "state")
    machines.set_up(new)
    assert schema(older) == schema(new.database)
    conn = sqlite3.connect(older)
    try:
        assert conn.execute("SELECT name, chassis FROM registry_machines").fetchall() == [
            ("laptop", None)
        ]
        assert conn.execute("SELECT name FROM registry_repositories").fetchall() == [("proj",)]
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    finally:
        conn.close()
    with read_session(Paths.from_environment()) as session:  # names compared ignoring case again
        assert repositories.find(session, "PROJ") is not None
    (backup,) = older.parent.glob(f"{older.name}.schema-{SCHEMA_VERSION - 1}.*")
    assert schema(backup) != schema(older)


def test_migrate_db_changes_nothing_in_a_dry_run(older: Path) -> None:
    before = schema(older)

    result = migrate_db("--dry-run")

    assert result.returncode == 0, result.stderr
    assert "rebuilt registry_machines: added ['chassis']" in result.stdout
    assert schema(older) == before
    assert not list(older.parent.glob(f"{older.name}.schema-*"))


def test_migrate_db_refuses_a_database_another_process_has_open(older: Path) -> None:
    before = schema(older)
    other = sqlite3.connect(older)
    try:
        other.execute("SELECT count(*) FROM meta").fetchone()  # open, and idle

        result = migrate_db()
    finally:
        other.close()

    assert result.returncode == 1
    assert "another process has" in result.stderr
    assert schema(older) == before


def test_migrate_db_refuses_while_the_daemon_runs(older: Path, paths: Paths) -> None:
    before = schema(older)
    with status.held_lock(paths.state_dir):
        result = migrate_db()

    assert result.returncode == 1
    assert "the daemon runs" in result.stderr
    assert schema(older) == before
