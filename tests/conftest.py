import contextlib
import functools
import os
import signal
import subprocess
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import cast

import pytest

import guards
from guards import check_homes
from hephaistos.core import config
from hephaistos.core.registry import machines
from hephaistos.core.terminals.tmux import TERMINAL_UNIT, TmuxKeeper, scope_of
from hephaistos.core.utils import commit_graph, scopes
from hephaistos.core.utils.paths import HOME_VARIABLE, PATH_VARIABLES, Paths
from hephaistos.desktop import apparmor
from support import eventually, hostnamectl

# Typer reads this when it first formats output: plain text, even where GITHUB_ACTIONS or
# FORCE_COLOR would colour usage errors and help.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

pytest_plugins = ("pytester",)  # for the tests of the guards

#: The D-Bus of the user, as the tests found it: for the `systemd_keeper` tests alone.
USER_BUS = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
NO_BUS = "unix:path=/nonexistent/hephaistos-tests/bus"
#: The temporary folder of pytest, as `guarded` keeps it for each test.
BASE = pytest.StashKey[Path]()


@pytest.fixture(autouse=True)
def guarded(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Keeps each test away from the files, services, desktop and system of the user, beyond
    reach of the test: in a MonkeyPatch of its own, undone after the `monkeypatch` of the test.

    Our config, data, logs and systemd unit are in a temporary HEPHAISTOS_HOME, and the home
    directory of the user is a temporary one too. systemctl and loginctl fail, there is no
    graphical session, and the AppArmor files are temporary ones: `setup` and others never reach
    the services, desktop or system of the user. The `systemd` fixture stands in for systemd;
    `systemd_keeper` reaches the real one, through the `monkeypatch` of the test.

    Nor does tmux reach the D-Bus of the user. tmux built with systemd support, as on Ubuntu,
    asks the user manager for a scope for each pane; for a pane whose program ends at once, as
    many in the tests do, that scope stays, empty and active, until the user logs out: a
    thousand of them after a few runs.

    systemd, as asked about the chassis, answers as on a laptop; git runs without the config of
    the user, with a fixed identity for commits.

    pytest sets up a fixture after those it requests, and tears it down before them: so the
    other fixtures of this file and `monkeypatch` request this one, and the guards are undone
    last (`test_guards.py`).
    """
    with pytest.MonkeyPatch.context() as guard:
        guard.setenv(HOME_VARIABLE, str(tmp_path_factory.mktemp("home")))
        guard.setenv("HOME", str(tmp_path_factory.mktemp("user")))
        for key in config.KEYS:
            guard.delenv(config.variable(key), raising=False)
        for name in ("DISPLAY", "WAYLAND_DISPLAY", *PATH_VARIABLES[1:]):  # all but our HOME
            guard.delenv(name, raising=False)
        guard.setenv("DBUS_SESSION_BUS_ADDRESS", NO_BUS)
        bin_dir = tmp_path_factory.mktemp("bin")
        for name in ("systemctl", "loginctl"):
            failing = bin_dir / name
            failing.write_text("#!/bin/sh\nexit 1\n")
            failing.chmod(0o755)
        guard.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        guard.setattr(scopes, "_failed", None)  # each test logs its own first failure
        system = tmp_path_factory.mktemp("system")
        guard.setattr(apparmor, "RESTRICTION", system / "apparmor_restrict_unprivileged_userns")
        guard.setattr(apparmor, "INSTALLED", system / "apparmor.d" / apparmor.NAME)
        guard.setattr(machines, "hostnamectl", hostnamectl({("chassis",): "laptop"}))
        git_config = tmp_path_factory.mktemp("git") / "config"
        git_config.touch()
        guard.setenv("GIT_CONFIG_GLOBAL", str(git_config))
        guard.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for role in ("AUTHOR", "COMMITTER"):
            guard.setenv(f"GIT_{role}_NAME", "Test")
            guard.setenv(f"GIT_{role}_EMAIL", "test@example.com")
        test = cast("pytest.Item", request.node)  # pyright: ignore[reportUnknownMemberType]
        test.stash[BASE] = tmp_path_factory.getbasetemp()  # for `pytest_runtest_call`
        yield


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    """Fails a test whose files may be the real ones, before it runs and after."""
    check_homes(item.stash[BASE])
    yield
    check_homes(item.stash[BASE])


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Fails each phase of a test in which the audit hook of `guards` refused something, whatever
    its outcome: also one skipped, or xfailed, as this wraps the plugin of pytest that makes it so.
    """
    del item, call
    report = yield
    if refused := guards.refused():
        guards.fail(report, "\n".join(refused))
    return report


@pytest.fixture
def monkeypatch(guarded: None, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """That of pytest, undone before the guards."""
    del guarded
    return monkeypatch


@pytest.fixture(autouse=True)
def commit_graphs_settled(guarded: None) -> Iterator[None]:
    """No commit-graph file a test asked for is still being written in the next, nor once the
    guards are undone."""
    del guarded
    yield
    commit_graph.settle()


@pytest.fixture(autouse=True)
def default_settings(guarded: None) -> Iterator[None]:
    """Each test starts with the default settings, whatever the one before activated."""
    del guarded
    config.activate(config.DEFAULTS)
    yield
    config.activate(config.DEFAULTS)


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    """Our files in a temporary HEPHAISTOS_HOME, never in the real ones."""
    monkeypatch.setenv("HEPHAISTOS_HOME", str(tmp_path / "home"))
    return Paths.from_environment()


def kill_server(keeper: TmuxKeeper) -> None:
    """Ends the tmux server of `keeper`, if one runs, and removes its socket, which tmux leaves."""
    subprocess.run(
        [keeper.binary, "-L", keeper.socket, "kill-server"], capture_output=True, check=False
    )
    keeper.socket_path.unlink(missing_ok=True)


@pytest.fixture
def reaped(guarded: None) -> Iterator[list[int]]:
    """The processes a test leaves behind, killed by their IDs once it ended, whatever it did."""
    del guarded
    pids: list[int] = []
    yield pids
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def keeper(paths: Paths) -> Iterator[TmuxKeeper]:
    """A Keeper on a socket of this test alone (its HEPHAISTOS_HOME gives it one), without systemd
    (systemctl fails in the tests); its server ended afterwards."""
    found = TmuxKeeper.from_settings(paths)
    yield found
    kill_server(found)


@pytest.fixture
def systemd_keeper(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Iterator[TmuxKeeper]:
    """A Keeper with the real systemd user manager; skips the test where there is none."""
    fake = Path(os.environ["PATH"].split(os.pathsep)[0])  # the systemctl of the tests, which fails
    assert (fake / "systemctl").exists()
    monkeypatch.setenv("PATH", os.environ["PATH"].removeprefix(f"{fake}{os.pathsep}"))
    if USER_BUS is None:
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    else:
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", USER_BUS)
    try:
        manager = scopes.detect()
    except scopes.UnansweredError:  # e.g. under heavy load
        manager = None
    if manager is None:
        pytest.skip("needs the systemd user manager")
    found = TmuxKeeper.from_settings(paths)
    yield found

    # A Terminal ended while systemd starts its scope can leave the scope behind, empty, until
    # logout: so the server ends once each has its scope, and leftovers are stopped.
    def settled(pid: int) -> bool:  # in its scope, or ended
        return (scope_of(pid) or TERMINAL_UNIT).startswith(TERMINAL_UNIT)

    for session in found.sessions() if found.running() else []:
        if session.terminal_id is not None and session.pid is not None:
            eventually(functools.partial(settled, session.pid))
    kill_server(found)
    assert found.scopes is not None
    found.scopes.stop_empty(f"{TERMINAL_UNIT}-*.scope")
