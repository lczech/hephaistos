"""The guards of `conftest.py`, which no test can undo."""

import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import guards
from hephaistos.core.utils.paths import DATABASE_NAME, HOME_VARIABLE, machine_key
from hephaistos.desktop import apparmor

TESTS = Path(__file__).parent


def test_undoing_the_monkeypatch_of_a_test_keeps_the_guards(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    guarded = dict(os.environ)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    monkeypatch.setattr(apparmor, "RESTRICTION", tmp_path / "restriction")
    monkeypatch.undo()
    assert dict(os.environ) == guarded
    base = tmp_path_factory.getbasetemp()
    assert guards.unguarded(base) == []
    assert apparmor.RESTRICTION.is_relative_to(base)


#: A test that requests the common fixtures, and adds an autouse one.
REQUESTING = """
import pytest


@pytest.fixture(autouse=True)
def autouse():
    yield


def test_requesting(monkeypatch, paths, keeper, reaped):
    pass
"""


@pytest.fixture
def own_run(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """A run of pytest of its own, in a subprocess, with conftest.py and the helpers beside it."""
    monkeypatch.setenv("PYTHONPATH", str(TESTS))
    pytester.makeconftest((TESTS / "conftest.py").read_text())
    return pytester


def test_the_guards_are_set_up_first_and_torn_down_last(own_run: pytest.Pytester) -> None:
    """As the fixtures of conftest.py, and `monkeypatch`, request them; as pytest plans it."""
    pytester = own_run
    pytester.makepyfile(test_requesting=REQUESTING)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--setup-plan")
    steps = [
        line.split()[:3]
        for line in result.stdout.lines
        if line.strip().startswith(("SETUP", "TEARDOWN")) and " F " in line
    ]
    names = [name for _, _, name in steps]
    assert {"commit_graphs_settled", "default_settings", "monkeypatch", "reaped"} < set(names)
    assert steps[0] == ["SETUP", "F", "guarded"]
    assert steps[-1] == ["TEARDOWN", "F", "guarded"]
    assert names.count("guarded") == 2


def test_homes_outside_the_temporary_folder_fail(tmp_path: Path) -> None:
    base = tmp_path / "base"
    inside = {
        "HOME": str(base / "user"),
        HOME_VARIABLE: str(base / "home"),
        "XDG_DATA_HOME": str(base / "data"),
        "XDG_CONFIG_HOME": "relative",  # which the Core ignores
    }
    assert guards.unguarded(base, inside) == []
    outside = f"not in {base}, the temporary folder of pytest: a test could reach the real files"
    assert guards.unguarded(base, {**inside, "HOME": "/elsewhere"}) == [
        f"HOME is /elsewhere, {outside}"
    ]
    assert guards.unguarded(base, {**inside, "XDG_DATA_HOME": "/elsewhere"}) == [
        f"XDG_DATA_HOME is /elsewhere, {outside}",
        f"the launcher entry is /elsewhere/applications/hephaistos.desktop, {outside}",
    ]
    assert guards.unguarded(base, {k: v for k, v in inside.items() if k != HOME_VARIABLE}) == [
        "HEPHAISTOS_HOME is not set: a test could reach the real files"
    ]


def test_the_real_homes_fail_even_inside_the_temporary_folder(tmp_path: Path) -> None:
    real = guards.REAL["HOME"]
    env = {"HOME": str(real), HOME_VARIABLE: str(tmp_path)}
    assert f"HOME is {real}, the real one" in guards.unguarded(real.parent, env)


def test_a_relative_home_counts_from_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    (base / "work").mkdir(parents=True)
    env = {"HOME": str(base / "user"), HOME_VARIABLE: "home", "XDG_DATA_HOME": str(base / "data")}
    monkeypatch.chdir(base / "work")
    assert guards.unguarded(base, env) == []
    monkeypatch.chdir(tmp_path)
    assert guards.unguarded(base, env)[0].startswith(f"HEPHAISTOS_HOME is home, not in {base}")
    (tmp_path / "gone").mkdir()
    monkeypatch.chdir(tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    assert guards.unguarded(base, env) == []  # leads nowhere


@pytest.fixture
def real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The real places of hephaistos for the audit hook, in a temporary folder for one test, so
    that what the hook would let through reaches no real file: `data`, with the file `kept` and
    the database, and the launcher entry `entry`. Beside them, `outside`, a file the hook spares.
    """
    base = Path(os.path.realpath(tmp_path))
    (base / "data").mkdir()
    (base / "data" / "kept").write_text("kept")
    (base / "data" / DATABASE_NAME).write_text("")
    (base / "outside").write_text("outside")
    places = guards.Places(
        folders=(str(base / "data"),),
        files=frozenset({str(base / "entry")}),
        databases=frozenset({str(base / "data" / DATABASE_NAME)}),
    )
    monkeypatch.setattr(guards, "PLACES", places)
    yield base
    assert guards.refused() == []  # each test takes what it caused


def _tree(base: Path) -> dict[str, tuple[int, int, int | bytes]]:
    """Each path below `base`, with its mode, when it changed, and what a file holds; the
    database by its size, as the audit hook refuses to open it."""
    return {
        str(path.relative_to(base)): (
            (info := path.lstat()).st_mode,
            info.st_mtime_ns,
            info.st_size if path.name == DATABASE_NAME or not path.is_file() else path.read_bytes(),
        )
        for path in sorted(base.rglob("*"))
    }


def _open_relative(base: Path) -> None:
    folder = os.open(base / "data", os.O_RDONLY)
    try:
        os.mkdir("new", dir_fd=folder)
    finally:
        os.close(folder)


def _write_through_a_symlink(base: Path) -> None:
    (base / "link").symlink_to(base / "data" / "new")  # from outside: spared
    (base / "link").write_text("new")


#: What the audit hook refuses: the event, the path it names, and what it is.
REFUSED: list[tuple[str, str, str, Callable[[Path], object]]] = [
    ("open", "data/new", "in a real folder", lambda base: (base / "data" / "new").write_text("")),
    (
        "open",
        "data/new",
        "in a real folder",
        lambda base: os.close(os.open(base / "data" / "new", os.O_WRONLY | os.O_CREAT)),
    ),
    ("open", "data/kept", "in a real folder", lambda base: (base / "data" / "kept").open("a")),
    ("open", "data/kept", "in a real folder", lambda base: (base / "data" / "kept").open("r+")),
    ("open", "data/new", "in a real folder", _write_through_a_symlink),
    ("os.mkdir", "data/new", "in a real folder", lambda base: (base / "data" / "new").mkdir()),
    ("os.mkdir", "data/new", "in a real folder", _open_relative),
    ("os.remove", "data/kept", "in a real folder", lambda base: (base / "data" / "kept").unlink()),
    ("os.rmdir", "data", "in a real folder", lambda base: (base / "data").rmdir()),
    ("shutil.rmtree", "data", "in a real folder", lambda base: shutil.rmtree(base / "data")),
    (
        "os.rename",
        "data/kept",
        "in a real folder",
        lambda base: (base / "data" / "kept").rename(base / "moved"),
    ),
    (
        "os.rename",
        "data/kept",
        "in a real folder",
        lambda base: (base / "outside").replace(base / "data" / "kept"),
    ),
    (
        "os.link",
        "data/kept",
        "in a real folder",
        lambda base: os.link(base / "data" / "kept", base / "linked"),
    ),
    (
        "os.symlink",
        "data/link",
        "in a real folder",
        lambda base: (base / "data" / "link").symlink_to(base / "outside"),
    ),
    ("os.chmod", "data/kept", "in a real folder", lambda base: (base / "data" / "kept").chmod(0)),
    ("os.utime", "data/kept", "in a real folder", lambda base: os.utime(base / "data" / "kept")),
    (
        "os.truncate",
        "data/kept",
        "in a real folder",
        lambda base: os.truncate(base / "data" / "kept", 0),
    ),
    ("open", "entry", "a real file", lambda base: (base / "entry").write_text("")),
    (
        "open",
        f"data/{DATABASE_NAME}",
        "the real database",
        lambda base: (base / "data" / DATABASE_NAME).read_bytes(),
    ),
    (
        "sqlite3.connect",
        f"data/{DATABASE_NAME}",
        "the real database",
        lambda base: sqlite3.connect(base / "data" / DATABASE_NAME),
    ),
    (
        "sqlite3.connect",
        f"data/{DATABASE_NAME}",
        "the real database",
        lambda base: sqlite3.connect(
            f"{(base / 'data' / DATABASE_NAME).as_uri()}?mode=ro", uri=True
        ),
    ),
]


@pytest.mark.parametrize(
    ("event", "path", "what", "act"),
    REFUSED,
    ids=[f"{event} {path} {index}" for index, (event, path, _, _) in enumerate(REFUSED)],
)
def test_the_audit_hook_refuses_what_reaches_the_real_files(
    real: Path, event: str, path: str, what: str, act: Callable[[Path], object]
) -> None:
    before = _tree(real / "data")
    with pytest.raises(guards.RealFilesError) as refused:
        act(real)
    message = f"{event} {real / path}: {what} of hephaistos, which no test reaches"
    assert str(refused.value) == message
    assert guards.refused() == [message]
    assert _tree(real / "data") == before
    assert not (real / "entry").exists()


def test_the_audit_hook_lets_the_rest_through(real: Path) -> None:
    """Reading the real files but the database, and writing anything beside them."""
    assert (real / "data" / "kept").read_text() == "kept"
    assert sorted(path.name for path in (real / "data").iterdir()) == [DATABASE_NAME, "kept"]
    (real / "data-like").mkdir()
    (real / "entry.new").write_text("")
    (real / DATABASE_NAME).write_text("")  # another database
    sqlite3.connect(real / DATABASE_NAME).close()
    (real / "outside").rename(real / "moved")
    (real / "link").symlink_to(real / "data" / "kept")
    assert (real / "link").read_text() == "kept"


def test_the_real_places_are_those_of_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under HEPHAISTOS_HOME and the XDG folders, as the Daemon of the user may use either."""
    home = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv("HOME", str(home / "user"))
    monkeypatch.setenv(HOME_VARIABLE, str(home / "ours"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    places = guards.real_places()
    user = home / "user"
    assert places.folders == (
        str(home / "data" / "hephaistos"),
        str(home / "ours"),
        str(user / ".config" / "hephaistos"),
        str(user / ".config" / "systemd" / "user"),
        str(user / ".local" / "state" / "hephaistos"),
    )
    assert places.files == {
        str(home / "data" / "applications" / "hephaistos.desktop"),
        str(home / "data" / "icons" / "hicolor" / "scalable" / "apps" / "hephaistos.svg"),
    }
    key = machine_key()
    assert places.databases == {
        str(home / "ours" / "data" / key / DATABASE_NAME),
        str(home / "data" / "hephaistos" / key / DATABASE_NAME),
    }


#: Tests that reach a real folder, as the guards record it, in a run of their own.
REACHING = """
import contextlib
from pathlib import Path

import pytest

import guards

FOLDER = Path(guards.PLACES.folders[0])


def test_caught():
    with contextlib.suppress(Exception):
        (FOLDER / "caught").mkdir(parents=True)


@pytest.mark.xfail(strict=True)
def test_xfailed():
    (FOLDER / "xfailed").mkdir(parents=True)


def test_skipped():
    with contextlib.suppress(Exception):
        (FOLDER / "skipped").mkdir(parents=True)
    pytest.skip("after reaching it")


def test_leaving_home(monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent/hephaistos-tests/user")


@pytest.mark.xfail(strict=True)
def test_leaving_home_xfailed(monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent/hephaistos-tests/user")
    raise AssertionError


def test_leaving_home_skipped(monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent/hephaistos-tests/user")
    pytest.skip("after leaving it")


@pytest.fixture
def left(monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent/hephaistos-tests/user")


def test_after_a_setup_leaving_home(left):
    raise AssertionError("never runs")
"""


def test_a_test_that_reaches_or_leaves_its_files_fails_whatever_its_outcome(
    own_run: pytest.Pytester,
) -> None:
    """Also one whose refusal the code under test caught, xfailed, or skipped; and one whose
    setup left them, which does not run. The run of its own records the real places from the
    environment of this test, temporary ones."""
    pytester = own_run
    pytester.makepyfile(test_reaching=REACHING)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    result.assert_outcomes(failed=6, errors=1)
    result.stdout.fnmatch_lines(["*os.mkdir */caught: in a real folder of hephaistos*"])
    result.stdout.fnmatch_lines(["*HOME is /nonexistent/hephaistos-tests/user, not in *"])
    result.stdout.no_fnmatch_line("*never runs*")
    assert not list(pytester.path.rglob("caught"))


#: A test that leaves a process running, an orphan of its shell, which names it in `pid`.
LEAVING = """
import subprocess

import guards

guards.LEFTOVERS_END = 0.5  # it never ends


def test_leaving(tmp_path_factory):
    started = "sleep 60 >/dev/null 2>&1 & echo $!"
    pid = subprocess.run(["sh", "-c", started], capture_output=True, text=True, check=True).stdout
    (tmp_path_factory.getbasetemp().parent / "pid").write_text(pid)
"""


def test_a_run_that_leaves_a_process_running_fails(
    own_run: pytest.Pytester, reaped: list[int]
) -> None:
    """Naming it; its test passed."""
    pytester = own_run
    pytester.makepyfile(test_leaving=LEAVING)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    pid = int(next(pytester.path.rglob("pid")).read_text())
    reaped.append(pid)
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["the guards failed this run:", f"left running: {pid} sleep 60"])
