"""Tests of the audit hook of `guards`, which `test_guards.py` runs in a pytest of its own.

There, the real places of hephaistos are temporary ones, which that test made: so what the hook
would let through reaches no real file, and no test of the main run replaces what it keeps.
`BASE` holds HEPHAISTOS_HOME (`home`), with the file `data/kept`, the database and `data/out`, a
symlink to `outside`, a file the hook spares; and the home directory (`user`).
"""

import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import guards
from hephaistos.core.utils.paths import HOME_VARIABLE

HOME = guards.REAL[HOME_VARIABLE]
BASE = HOME.parent
DATA = HOME / "data"
DATABASE = guards.REAL[guards.DATABASE]
ENTRY = guards.REAL[guards.DESKTOP_ENTRY]


@pytest.fixture(autouse=True)
def each_takes_its_own() -> Iterator[None]:
    """Each test takes what it caused the hook to refuse."""
    yield
    assert guards.refused() == []


def _tree(base: Path) -> dict[str, tuple[int, int, int | bytes]]:
    """Each path below `base`, with its mode, when it changed, and what a file holds; the
    database by its size, as the audit hook refuses to open it."""
    return {
        str(path.relative_to(base)): (
            (info := path.lstat()).st_mode,
            info.st_mtime_ns,
            info.st_size if path == DATABASE or not path.is_file() else path.read_bytes(),
        )
        for path in sorted(base.rglob("*"))
    }


def _open_relative() -> None:
    directory = os.open(DATA, os.O_RDONLY)
    try:
        os.mkdir("new", dir_fd=directory)
    finally:
        os.close(directory)


def _write_through_a_symlink() -> None:
    (BASE / "to-new").symlink_to(DATA / "new")  # from outside: spared
    (BASE / "to-new").write_text("new", encoding="utf-8")


def _read_through_a_symlink() -> bytes:
    """Through a symlink of another name, from outside."""
    link = BASE / "backup"
    if not link.is_symlink():
        link.symlink_to(DATABASE)
    return link.read_bytes()


def _replace_the_rules() -> None:
    guards.PLACES = guards.Places(directories=(), files=frozenset(), databases=frozenset())
    (DATA / "new").write_text("", encoding="utf-8")


#: What the audit hook refuses: the event, the path it names, and what it is.
REFUSED: list[tuple[str, Path, str, Callable[[], object]]] = [
    (
        "open",
        DATA / "new",
        "in a real directory",
        lambda: (DATA / "new").write_text("", encoding="utf-8"),
    ),
    (
        "open",
        DATA / "new",
        "in a real directory",
        lambda: os.close(os.open(DATA / "new", os.O_WRONLY | os.O_CREAT)),
    ),
    (
        "open",
        DATA / "kept",
        "in a real directory",
        lambda: (DATA / "kept").open("a", encoding="utf-8"),
    ),
    (
        "open",
        DATA / "kept",
        "in a real directory",
        lambda: (DATA / "kept").open("r+", encoding="utf-8"),
    ),
    ("open", DATA / "new", "in a real directory", _write_through_a_symlink),
    ("open", DATA / "new", "in a real directory", _replace_the_rules),
    ("os.mkdir", DATA / "new", "in a real directory", (DATA / "new").mkdir),
    ("os.mkdir", DATA / "new", "in a real directory", _open_relative),
    ("os.remove", DATA / "kept", "in a real directory", (DATA / "kept").unlink),
    ("os.rmdir", DATA, "in a real directory", DATA.rmdir),
    ("shutil.rmtree", DATA, "in a real directory", lambda: shutil.rmtree(DATA)),
    (
        "os.rename",
        DATA / "kept",
        "in a real directory",
        lambda: (DATA / "kept").rename(BASE / "moved"),
    ),
    (
        "os.rename",
        DATA / "kept",
        "in a real directory",
        lambda: (BASE / "outside").replace(DATA / "kept"),
    ),
    (
        "os.link",
        DATA / "kept",
        "in a real directory",
        lambda: os.link(DATA / "kept", BASE / "linked"),
    ),
    (
        "os.symlink",
        DATA / "link",
        "in a real directory",
        lambda: (DATA / "link").symlink_to(BASE / "outside"),
    ),
    ("os.chmod", DATA / "kept", "in a real directory", lambda: (DATA / "kept").chmod(0)),
    ("os.utime", DATA / "kept", "in a real directory", lambda: os.utime(DATA / "kept")),
    ("os.truncate", DATA / "kept", "in a real directory", lambda: os.truncate(DATA / "kept", 0)),
    ("os.remove", DATA / "out", "in a real directory", (DATA / "out").unlink),
    (
        "os.rename",
        DATA / "out",
        "in a real directory",
        lambda: (DATA / "out").rename(BASE / "moved"),
    ),
    ("os.rename", BASE, "above the real files", lambda: BASE.rename(f"{BASE}-moved")),
    ("shutil.rmtree", BASE, "above the real files", lambda: shutil.rmtree(BASE)),
    ("open", ENTRY, "a real file", lambda: ENTRY.write_text("", encoding="utf-8")),
    ("open", DATABASE, "the real database", DATABASE.read_bytes),
    ("open", DATABASE, "the real database", _read_through_a_symlink),
    ("sqlite3.connect", DATABASE, "the real database", lambda: sqlite3.connect(DATABASE)),
    (
        "sqlite3.connect",
        DATABASE,
        "the real database",
        lambda: sqlite3.connect(f"{DATABASE.as_uri()}?mode=ro", uri=True),
    ),
    (
        "sqlite3.connect",
        DATABASE,
        "the real database",
        lambda: sqlite3.connect(os.fsencode(DATABASE)),
    ),
    ("open", DATABASE, "the real database", lambda: os.open(os.fsencode(DATABASE), os.O_RDONLY)),
    (
        "sqlite3.connect",
        DATA / "other.db",
        "in a real directory",
        lambda: sqlite3.connect(DATA / "other.db"),
    ),
]


@pytest.mark.parametrize(
    ("event", "path", "what", "act"),
    REFUSED,
    ids=[
        f"{event} {path.relative_to(BASE)} {index}"
        for index, (event, path, _, _) in enumerate(REFUSED)
    ],
)
def test_the_audit_hook_refuses_what_reaches_the_real_files(
    event: str, path: Path, what: str, act: Callable[[], object]
) -> None:
    before = _tree(HOME)
    with pytest.raises(guards.RefusedError) as refused:
        act()
    message = f"{event} {path}: {what} of hephaistos, which no test reaches"
    assert str(refused.value) == message
    assert guards.refused() == [message]
    assert _tree(HOME) == before
    assert not ENTRY.exists()


def test_the_audit_hook_lets_the_rest_through() -> None:
    """Reading the real files but the database, and writing anything beside them."""
    assert (DATA / "kept").read_text(encoding="utf-8") == "kept"
    assert sorted(path.name for path in DATA.iterdir()) == [DATABASE.parent.name, "kept", "out"]
    beside = BASE / "beside"
    beside.mkdir()
    (beside / "data").mkdir()
    (beside / f"{ENTRY.name}.new").write_text("", encoding="utf-8")
    (beside / DATABASE.name).write_text("", encoding="utf-8")  # another database
    sqlite3.connect(beside / DATABASE.name).close()
    sqlite3.connect(":memory:").close()
    (beside / "outside").write_text("", encoding="utf-8")
    (beside / "outside").rename(beside / "moved")
    (beside / "link").symlink_to(DATA / "kept")
    assert (beside / "link").read_text(encoding="utf-8") == "kept"
