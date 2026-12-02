"""The guards of `conftest.py`, which no test can undo."""

import os
import signal
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import guards
from hephaistos.core import config
from hephaistos.core.utils.paths import DATABASE_NAME, HOME_VARIABLE, machine_key
from hephaistos.desktop import apparmor
from support import Reaped, eventually, signal_own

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
    pytester.makeconftest((TESTS / "conftest.py").read_text(encoding="utf-8"))
    return pytester


def test_the_guards_are_set_up_first_and_torn_down_last(own_run: pytest.Pytester) -> None:
    """As the fixtures of conftest.py, and `monkeypatch`, request them; as pytest plans it. Only
    `tmp_path`, which the guards request, comes before and goes after them, so that no fixture
    finds its files removed."""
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
    assert steps[:2] == [["SETUP", "F", "tmp_path"], ["SETUP", "F", "guarded"]]
    assert steps[-2:] == [["TEARDOWN", "F", "guarded"], ["TEARDOWN", "F", "tmp_path"]]
    assert names.count("guarded") == names.count("tmp_path") == 2


def test_homes_outside_the_temporary_directory_fail(tmp_path: Path) -> None:
    base = tmp_path / "base"
    inside = {
        "HOME": str(base / "user"),
        HOME_VARIABLE: str(base / "home"),
        "XDG_DATA_HOME": str(base / "data"),
        "XDG_CONFIG_HOME": "relative",  # which the Core ignores
    }
    assert guards.unguarded(base, inside) == []
    outside = f"not in {base}, the temporary directory of pytest: a test could reach the real files"
    assert guards.unguarded(base, {**inside, "HOME": "/elsewhere"}) == [
        f"HOME is /elsewhere, {outside}"
    ]
    assert guards.unguarded(base, {**inside, "XDG_DATA_HOME": "/elsewhere"}) == [
        f"XDG_DATA_HOME is /elsewhere, {outside}",
        f"the desktop entry is /elsewhere/applications/hephaistos.desktop, {outside}",
    ]
    assert guards.unguarded(base, {k: v for k, v in inside.items() if k != HOME_VARIABLE}) == [
        "HEPHAISTOS_HOME is not set: a test could reach the real files"
    ]


def test_the_real_homes_fail_even_inside_the_temporary_directory(tmp_path: Path) -> None:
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


def test_the_audit_hook_refuses_what_reaches_the_real_files(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As `audited.py` checks, in a pytest of its own, which takes as real the places of this
    test: so neither what the hook would let through, nor a test that replaces what it keeps,
    reaches a real file."""
    base = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv(HOME_VARIABLE, str(base / "home"))
    monkeypatch.setenv("HOME", str(base / "user"))
    data = base / "home" / "data"
    (data / machine_key()).mkdir(parents=True)
    (data / "kept").write_text("kept", encoding="utf-8")
    (data / machine_key() / DATABASE_NAME).write_text("", encoding="utf-8")
    (base / "outside").write_text("outside", encoding="utf-8")
    (data / "out").symlink_to(base / "outside")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", TESTS / "audited.py")
    assert result.ret == pytest.ExitCode.OK, result.stdout.str()
    assert result.parseoutcomes()["passed"] > 1


def test_the_real_places_are_those_of_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under HEPHAISTOS_HOME and the XDG directories, as the Daemon of the user may use either."""
    home = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv("HOME", str(home / "user"))
    monkeypatch.setenv(HOME_VARIABLE, str(home / "ours"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    places = guards.real_places()
    user = home / "user"
    assert places.directories == (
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


def test_the_ports_of_the_real_daemon_are_those_its_config_may_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the config under HEPHAISTOS_HOME and in the XDG one, in a variable of the environment,
    and by default."""
    home = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv("HOME", str(home / "user"))
    monkeypatch.setenv(HOME_VARIABLE, str(home / "ours"))
    for directory, port in [
        (home / "ours", 9001),
        (home / "user" / ".config" / "hephaistos", 9002),
    ]:
        directory.mkdir(parents=True)
        (directory / "config.toml").write_text(f"[server]\nport = {port}\n", encoding="utf-8")
    monkeypatch.setenv(config.variable("server.port"), "9003")
    assert guards.real_places().ports == {guards.DAEMON_PORT, 9001, 9002, 9003}


#: Tests that reach a real directory, as the guards record it, in a run of their own.
REACHING = """
import contextlib
from pathlib import Path

import pytest

import guards
from support import Reaped, eventually

DIRECTORY = Path(guards.PLACES.directories[0])


def test_caught():
    with contextlib.suppress(Exception):
        (DIRECTORY / "caught").mkdir(parents=True)


@pytest.mark.xfail(strict=True)
def test_xfailed():
    (DIRECTORY / "xfailed").mkdir(parents=True)


def test_skipped():
    with contextlib.suppress(Exception):
        (DIRECTORY / "skipped").mkdir(parents=True)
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
    result.stdout.fnmatch_lines(["*os.mkdir */caught: in a real directory of hephaistos*"])
    result.stdout.fnmatch_lines(["*HOME is /nonexistent/hephaistos-tests/user, not in *"])
    result.stdout.no_fnmatch_line("*never runs*")
    assert not list(pytester.path.rglob("caught"))


#: A test that leaves a process running, an orphan of its shell, which names it in `pid`, and its
#: run in `run`.
LEAVING = """
import os
import subprocess

import guards
from support import Reaped, eventually

guards.LEFTOVERS_END = 0.5  # it never ends


def test_leaving(tmp_path_factory):
    started = "sleep 60 >/dev/null 2>&1 & echo $!"
    found = subprocess.run(["sh", "-c", started], capture_output=True, encoding="utf-8", check=True)
    base = tmp_path_factory.getbasetemp().parent
    (base / "pid").write_text(found.stdout, encoding="utf-8")
    (base / "run").write_text(os.environ[guards.RUN_VARIABLE], encoding="utf-8")
"""


def test_a_run_that_leaves_a_process_running_fails(
    own_run: pytest.Pytester, reaped: Reaped
) -> None:
    """Naming it; its test passed."""
    pytester = own_run
    pytester.makepyfile(test_leaving=LEAVING)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    pid = int(next(pytester.path.rglob("pid")).read_text(encoding="utf-8"))
    reaped.append(
        pid, run=next(pytester.path.rglob("run")).read_text(encoding="utf-8")
    )  # of that run
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["the guards failed this run:", f"left running: {pid} sleep 60"])


def _aliased(path: str) -> str:
    """Another name of the socket at `path`, through its directory and `..`."""
    directory = Path(path).parent
    return str(directory / ".." / directory.name / Path(path).name)


ANOTHER = "another machine"
DAEMON = "the port of the real daemon of hephaistos"
PORT = guards.DAEMON_PORT

#: What the audit hook refuses of the network, as `sys.audit` raises it, which connects nothing:
#: the event, the family of the socket, the address and the place shown, and what it is there.
SENT: list[tuple[str, socket.AddressFamily, object, str, str]] = [
    ("socket.connect", socket.AF_INET, ("192.0.2.1", 80), "192.0.2.1:80", ANOTHER),
    ("socket.connect", socket.AF_INET, ("example.com", 80), "example.com:80", ANOTHER),
    ("socket.sendto", socket.AF_INET, ("192.0.2.1", 53), "192.0.2.1:53", ANOTHER),
    ("socket.sendmsg", socket.AF_INET6, ("2001:db8::1", 53, 0, 0), "[2001:db8::1]:53", ANOTHER),
    *(
        ("socket.connect", family, (host, PORT), f"{shown}:{PORT}", DAEMON)
        for family, host, shown in [
            (socket.AF_INET, "127.0.0.1", "127.0.0.1"),
            (socket.AF_INET, "localhost", "localhost"),
            (socket.AF_INET, "0.0.0.0", "0.0.0.0"),  # noqa: S104 - an address to connect to
            (socket.AF_INET6, "::1", "[::1]"),
            (socket.AF_INET6, "::ffff:127.0.0.1", "[::ffff:127.0.0.1]"),
        ]
    ),
    *(
        ("socket.connect", socket.AF_UNIX, address, path, "a real tmux server")
        for path in sorted(guards.PLACES.sockets)
        for address in (path, os.fsencode(path), _aliased(path))
    ),
]


@pytest.mark.parametrize(
    ("event", "family", "address", "shown", "what"),
    SENT,
    ids=[f"{event} {shown}" for event, _, _, shown, _ in SENT],
)
def test_the_audit_hook_refuses_what_reaches_the_network_or_the_real_daemon(
    event: str, family: socket.AddressFamily, address: object, shown: str, what: str
) -> None:
    message = f"{event} {shown}: {what}, which no test reaches"
    with socket.socket(family) as sock, pytest.raises(guards.RefusedError) as refused:
        sys.audit(event, sock, address)
    assert str(refused.value) == message
    assert guards.refused() == [message]


def test_the_real_tmux_sockets_are_those_of_the_daemon_and_of_tmux() -> None:
    directory = Path(next(iter(guards.PLACES.sockets))).parent
    assert directory.name == f"tmux-{os.getuid()}"
    assert {Path(each).name for each in guards.PLACES.sockets} >= {"default", "hephaistos"}


def test_the_audit_hook_lets_this_machine_through(tmp_path: Path) -> None:
    """A Server of a test on another port, and a Unix socket in a temporary directory."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)):
            pass
        with socket.create_connection(("localhost", port)):
            pass
    path = tmp_path / "socket"
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(path))
        listening.listen()
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
    with socket.socket(socket.AF_UNIX) as abstract:
        abstract.bind(f"\0hephaistos-tests-{os.getpid()}")  # names no file (unix(7))
        abstract.listen()
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(abstract.getsockname())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sent:
        sent.sendto(b"", ("127.0.0.1", port))


#: A fixture of the whole session, which records the homes as it sets up.
SESSION_WIDE = """
import os

import pytest

import guards
from support import Reaped, eventually


@pytest.fixture(scope="session")
def homes():
    return {name: os.environ.get(name) for name in (*guards.HOMES, *guards.XDG)}


def test_homes(homes):
    real = {name: str(path) for name, path in guards.REAL.items()}
    for name, value in homes.items():
        assert value is not None and value != real.get(name), name
"""


def test_a_fixture_of_a_wider_scope_starts_without_the_real_homes(
    own_run: pytest.Pytester,
) -> None:
    """Before `guarded`, which only a fixture of a test can request: the run of its own takes
    the homes of this test as the real ones."""
    pytester = own_run
    pytester.makepyfile(test_wide=SESSION_WIDE)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    result.assert_outcomes(passed=1)


def test_reaped_signals_each_process_by_the_pidfd_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never by its ID, which another process may have taken once it ended; a child is reaped,
    another waited for until it ended."""

    def by_id(*_: object) -> None:
        raise AssertionError("signalled by its ID")

    monkeypatch.setattr(os, "kill", by_id)
    orphan = "sleep 60 >/dev/null 2>&1 & echo $!"
    with Reaped() as reaped, subprocess.Popen(["sleep", "60"]) as child:
        reaped.append(child.pid)
        reaped.kill(child.pid)
        assert child.wait() == -signal.SIGKILL
        reaped.kill(child.pid)  # ended and reaped: nothing
        pid = int(subprocess.run(["sh", "-c", orphan], capture_output=True, check=True).stdout)
        reaped.append(pid)
        assert Path(f"/proc/{pid}").exists()
    eventually(lambda: not Path(f"/proc/{pid}").exists())  # ended, reaped by its new parent


def test_a_signal_reaches_only_a_process_of_the_test(reaped: Reaped) -> None:
    """A child, or one whose environment names the run; not another, e.g. one that took the ID
    of a process of the test once it ended, which `Reaped` lets go too."""
    other = f"other-{uuid.uuid4()}"
    environment = {**os.environ, guards.RUN_VARIABLE: other}
    orphan = "sleep 60 >/dev/null 2>&1 & echo $!"
    started = subprocess.run(["sh", "-c", orphan], env=environment, capture_output=True, check=True)
    pid = int(started.stdout)
    reaped.append(pid, run=other)  # killed once this test ended
    with pytest.raises(pytest.fail.Exception, match=f"process {pid} ended, or is not one of"):
        signal_own(pid, signal.SIGKILL)
    with Reaped() as others:
        others.append(pid)
    assert Path(f"/proc/{pid}").exists()
    with subprocess.Popen(["sleep", "60"], env=environment) as child:
        signal_own(child.pid, signal.SIGKILL)
        assert child.wait() == -signal.SIGKILL
    pid = int(subprocess.run(["sh", "-c", orphan], capture_output=True, check=True).stdout)
    reaped.append(pid)
    signal_own(pid, signal.SIGKILL)
    eventually(lambda: not Path(f"/proc/{pid}").exists())


#: A test that leaves a child of pytest running, which names it in `pid`, and its run in `run`; and
#: starts the resource tracker of multiprocessing, which ends with pytest.
LEAVING_A_CHILD = """
import os
import subprocess
from multiprocessing import resource_tracker

import guards

guards.LEFTOVERS_END = 0.5  # it never ends


def test_leaving_a_child(tmp_path_factory):
    resource_tracker.ensure_running()
    child = subprocess.Popen(["sleep", "60"])
    base = tmp_path_factory.getbasetemp().parent
    (base / "pid").write_text(str(child.pid), encoding="utf-8")
    (base / "run").write_text(os.environ[guards.RUN_VARIABLE], encoding="utf-8")
"""


def test_a_run_that_leaves_a_child_running_fails(own_run: pytest.Pytester, reaped: Reaped) -> None:
    """Naming it, but not the resource tracker of multiprocessing."""
    pytester = own_run
    pytester.makepyfile(test_leaving=LEAVING_A_CHILD)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    pid = int(next(pytester.path.rglob("pid")).read_text(encoding="utf-8"))
    reaped.append(
        pid, run=next(pytester.path.rglob("run")).read_text(encoding="utf-8")
    )  # of that run
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    left = [line for line in result.stdout.lines if line.startswith("left running:")]
    assert left == [f"left running: {pid} sleep 60"]


#: A test whose Keeper finds a database it cannot read as it ends: its server ends all the same.
BROKEN = """
import uuid

import pytest


@pytest.mark.tmux
def test_breaking(keeper, paths, tmp_path_factory):
    keeper.create(uuid.uuid4(), "api", tmp_path_factory.getbasetemp(), None, {})
    socket = tmp_path_factory.getbasetemp().parent / "socket"
    socket.write_text(str(keeper.socket_path), encoding="utf-8")
    paths.database.parent.mkdir(parents=True)
    paths.database.write_text("not a database", encoding="utf-8")
"""


@pytest.mark.tmux
def test_a_keeper_ends_its_server_whatever_fails_as_it_ends(own_run: pytest.Pytester) -> None:
    pytester = own_run
    pytester.makepyfile(test_broken=BROKEN)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*DatabaseError*"])
    socket_path = Path(next(pytester.path.rglob("socket")).read_text(encoding="utf-8"))
    assert not socket_path.exists()


#: A test whose Terminal leaves a program that ends only once asked twice after it was killed:
#: the Keeper and how it ends what is left of a Terminal stand-ins, which name what they were
#: asked in `asked`.
LINGERING = """
import uuid

import pytest

from hephaistos.core.terminals.tmux import TmuxKeeper


@pytest.fixture
def lingering(monkeypatch, tmp_path_factory):
    asked = tmp_path_factory.getbasetemp().parent / "asked"
    left = [["sleep"], ["sleep"]]

    def record(what):
        with asked.open("a", encoding="utf-8") as file:
            file.write(f"{what}\\n")

    def kill_leftovers(self, terminal_id, *, scoped):
        record("killed")
        return True

    def leftovers(self, terminal_id, *, scoped):
        record("asked")
        return left.pop() if left else []

    monkeypatch.setattr(TmuxKeeper, "create", lambda *_: None)
    monkeypatch.setattr(TmuxKeeper, "kill_leftovers", kill_leftovers)
    monkeypatch.setattr(TmuxKeeper, "leftovers", leftovers)


def test_lingering(lingering, keeper):
    keeper.create(uuid.uuid4())
"""


def test_a_keeper_waits_until_what_it_killed_of_a_terminal_ended(own_run: pytest.Pytester) -> None:
    """Asking what is left until none is, as it ends: not only killing it."""
    pytester = own_run
    pytester.makepyfile(test_lingering=LINGERING)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--import-mode=importlib")
    result.assert_outcomes(passed=1)
    asked = next(pytester.path.rglob("asked")).read_text(encoding="utf-8").split()
    assert asked == ["killed", "asked", "asked", "asked"]
