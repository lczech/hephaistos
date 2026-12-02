import contextlib
import dataclasses
import fnmatch
import functools
import logging
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

import guards
from hephaistos.core import config
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.registry import clones, machines, repositories
from hephaistos.core.state import terminals as terminal_states
from hephaistos.core.terminals.keeper import KeeperError, Session
from hephaistos.core.terminals.tmux import TmuxKeeper, scope_of, terminal_scopes
from hephaistos.core.utils import commit_graph, processes, scopes
from hephaistos.core.utils.paths import HOME_VARIABLE, PATH_VARIABLES, Paths
from hephaistos.desktop import apparmor
from support import (
    KILLED_END,
    Gate,
    Reaped,
    Spawn,
    clone,
    create,
    eventually,
    executable,
    hostnamectl,
    kill_server,
    raw_name,
)

# Typer reads this when it first formats output: plain text, even where GITHUB_ACTIONS or
# FORCE_COLOR would colour usage errors and help.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

pytest_plugins = ("pytester", "failures")  # pytester for the tests of the guards

#: The D-Bus of the user, as the tests found it: for the `systemd_keeper` tests alone.
USER_BUS = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
NO_BUS = "unix:path=/nonexistent/hephaistos-tests/bus"
#: The temporary directory of pytest, as `guarded` keeps it for each test.
BASE = pytest.StashKey[Path]()


#: The name of this run in the environment of pytest (`guards.RUN_VARIABLE`).
RUN = pytest.StashKey[str]()
#: The temporary directory of this run, before any fixture (`pytest_configure`).
RUN_HOME = pytest.StashKey[tempfile.TemporaryDirectory[str]]()


def pytest_configure(config: pytest.Config) -> None:
    """Points HOME, HEPHAISTOS_HOME and the XDG directories at a temporary directory of this run,
    before any fixture of any scope sets up, so that none starts with the real ones; `guarded`
    points them at those of each test. pytest makes its own temporary directory later, for the
    fixtures.

    Python warns where text is read or written in the encoding of the locale, for want of
    another (EncodingWarning), where the run has PYTHONWARNDEFAULTENCODING=1, as CI sets it;
    `filterwarnings` makes that an error. Each Python process the run starts warns so whatever
    the run has, and fails on it.

    Our loggers log at DEBUG, so that the report of a failed test shows their records at every
    level, as pytest captures them; a test that checks records takes those of its logger only.
    """
    logging.getLogger("hephaistos").setLevel(logging.DEBUG)
    os.environ["PYTHONWARNDEFAULTENCODING"] = "1"
    # After any filters given, as the last that matches a warning decides.
    given = os.environ.get("PYTHONWARNINGS")
    os.environ["PYTHONWARNINGS"] = ",".join([*([given] if given else []), "error::EncodingWarning"])
    found = tempfile.TemporaryDirectory(prefix="hephaistos-tests-")
    config.stash[RUN_HOME] = found
    for name in (*guards.HOMES, *guards.XDG):
        os.environ[name] = str(Path(found.name) / name.lower())


def pytest_unconfigure(config: pytest.Config) -> None:
    """Removes the temporary directory of this run."""
    if (found := config.stash.get(RUN_HOME, None)) is not None:
        found.cleanup()


def pytest_sessionstart(session: pytest.Session) -> None:
    """Names this run in the environment that each process started inherits."""
    session.stash[RUN] = guards.start_run()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fails the run if a process it started still runs, or the audit hook refused something
    outside the tests; it lists each, and kills nothing. Last, after pytest tore down the
    fixtures of the session, which may end processes."""
    found = [f"left running: {each}" for each in guards.leftovers(session.stash[RUN])]
    found += guards.refused()
    if not found:
        return
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for line in ["the guards failed this run:", *found]:
        if reporter is None:
            print(line, file=sys.stderr)  # noqa: T201 - where pytest reports nothing
        else:
            reporter.write_line(line, red=True)


@pytest.fixture(autouse=True)
def guarded(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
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
    last (`test_guards.py`). This one requests `tmp_path`, which pytest removes as it tears it
    down once the test passed (`tmp_path_retention_policy`): after all other fixtures, so that
    none, e.g. a commit-graph file still being written, finds its files gone.
    """
    del tmp_path
    with pytest.MonkeyPatch.context() as guard:
        guard.setenv(HOME_VARIABLE, str(tmp_path_factory.mktemp("home")))
        guard.setenv("HOME", str(tmp_path_factory.mktemp("user")))
        for key in config.KEYS:
            guard.delenv(config.variable(key), raising=False)
        for name in ("DISPLAY", "WAYLAND_DISPLAY", *PATH_VARIABLES[1:]):  # all but our HOME
            guard.delenv(name, raising=False)
        guard.setenv("DBUS_SESSION_BUS_ADDRESS", NO_BUS)
        bin_dir = tmp_path_factory.mktemp("bin")
        for name in guards.FAILING:
            failing = bin_dir / name
            executable(failing, "#!/bin/sh\nexit 1\n")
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
        test.stash[BASE] = tmp_path_factory.getbasetemp()  # for `pytest_runtest_makereport`
        yield


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Fails a phase of a test in which the audit hook of `guards` refused something, and its
    setup or call if they left an environment that may lead to the real files, whatever their
    outcome: also skipped, or xfailed, as this wraps the plugin of pytest that makes them so.

    pytest makes the report of a phase as it ends, before the next begins: so the environment is
    that of the test, as its setup left it, and as it ran.
    """
    report = yield
    found = guards.refused()
    if call.when != "teardown" and BASE in item.stash:
        found += guards.unguarded(item.stash[BASE])
    if found:
        guards.fail(report, "\n".join(found))
    return report


@pytest.fixture
def monkeypatch(guarded: None, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """That of pytest, undone before the guards."""
    del guarded
    return monkeypatch


@pytest.fixture(autouse=True)
def process_groups(guarded: None) -> Iterator[processes.Groups]:
    """The process groups that a test starts (`processes.started`), apart from those of the
    others, so that a test stopping them all (`stop_all`) leaves the next free to start some.

    Fails a test that leaves one running, once the commit-graph files it asked for were
    written (`commit_graphs_settled`, which requests this one, so is torn down before), after
    killing what it left.
    """
    del guarded
    groups = processes.Groups()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(processes, "GROUPS", groups)
        yield groups
        if left := groups.close():
            processes.kill_all()
            pytest.fail(f"process groups left running: {[each.args for each in left]}")


@pytest.fixture(autouse=True)
def commit_graphs_settled(process_groups: processes.Groups) -> Iterator[None]:
    """No commit-graph file a test asked for is still being written in the next, nor once the
    guards are undone, nor as `process_groups` looks for groups left running."""
    del process_groups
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


@pytest.fixture
def raw(tmp_path: Path) -> str:
    """`support.RAW`, a name holding a byte that is not UTF-8, which `tmp_path` takes."""
    return raw_name(tmp_path)


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    """A `support.Gate` in `tmp_path`, at which a script waits until the test opens it."""
    return Gate(tmp_path / "gate")


@pytest.fixture
def machine(paths: Paths) -> Paths:
    """`paths`, with this Machine set up, as `laptop`."""
    machines.set_up(paths, "laptop")
    return paths


@pytest.fixture
def repo(machine: Paths, tmp_path: Path) -> Path:
    """A set-up Machine with Clone `repo` of Repository `proj`, cloned from `origin`."""
    repo = clone(create(tmp_path / "origin"), tmp_path / "repo")
    candidate = clones.inspect(repo)
    with write_session(machine) as session:
        repositories.register(session, "proj")
        clones.register(session, "proj", candidate)
    return repo


@pytest.fixture
def spawned(guarded: None) -> Iterator[Spawn]:
    """Starts processes as `subprocess.Popen` does; after the test, whatever it did, kills each
    still running and waits for it, as the documentation of `communicate` advises."""
    del guarded
    with contextlib.ExitStack() as started:

        def spawn(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:  # noqa: ANN401 - of Popen
            process: subprocess.Popen[str] = started.enter_context(
                subprocess.Popen(*args, **kwargs)
            )
            started.callback(process.kill)  # before the Popen closes its pipes and waits
            return process

        yield spawn


@pytest.fixture
def reaped(guarded: None) -> Iterator[Reaped]:
    """The processes a test leaves behind, each held from the moment it adds it, killed and
    waited for once it ended, whatever it did; those that a test starts itself, `spawned` ends."""
    del guarded
    with Reaped() as found:
        yield found


@contextlib.contextmanager
def ending_terminals(
    keeper: TmuxKeeper, paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    """Ends the Terminals of a test, on the server of `keeper`, whatever it did: its server,
    then what is left of each (`Keeper.kill_leftovers`), e.g. a job that ignored SIGHUP, waiting
    until none is left (`Keeper.leftovers`), for KILLED_END at most.

    The Terminals are those created in this process, as each TmuxKeeper records here, those in
    the State, e.g. created by other processes, and those listed as it ends. By their scope,
    where systemd answers, and by their variable, which also finds one that went into another
    scope.
    """
    created: set[uuid.UUID] = set()
    # As they are before the test, which may replace them, e.g. by one that kills nothing.
    create, sessions = TmuxKeeper.create, TmuxKeeper.sessions
    kill, left = TmuxKeeper.kill_leftovers, TmuxKeeper.leftovers

    def recorded(self: TmuxKeeper, terminal_id: uuid.UUID, *args: Any, **kwargs: Any) -> Session:  # noqa: ANN401 - those of `create`
        created.add(terminal_id)
        return create(self, terminal_id, *args, **kwargs)

    def listed() -> None:
        with contextlib.suppress(KeeperError):
            found = sessions(keeper)
            created.update(each.terminal_id for each in found if each.terminal_id is not None)

    def stored() -> None:
        if paths.database.exists():
            with read_session(paths) as session:
                created.update(terminal.id for terminal in terminal_states.on_this_machine(session))

    def kill_leftovers() -> None:
        with contextlib.ExitStack() as each:
            for terminal_id in sorted(created):
                for scoped in (False, True) if keeper.user_manager else (False,):
                    each.callback(kill_quietly, terminal_id, scoped=scoped)

    def kill_quietly(terminal_id: uuid.UUID, *, scoped: bool) -> None:
        with contextlib.suppress(KeeperError):
            if kill(keeper, terminal_id, scoped=scoped):
                eventually(lambda: not left(keeper, terminal_id, scoped=scoped), KILLED_END)

    monkeypatch.setattr(TmuxKeeper, "create", recorded)
    # Each step runs whatever the test, or a step before, raised, last to first: what failed is
    # raised once all ran, and what a step missed is left to the check at the end of the run.
    with contextlib.ExitStack() as ending:
        ending.callback(kill_leftovers)
        ending.callback(keeper.socket_path.unlink, missing_ok=True)  # which tmux leaves
        ending.callback(kill_server, keeper)
        ending.callback(stored)
        ending.callback(listed)
        yield


@pytest.fixture
def keeper(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Iterator[TmuxKeeper]:
    """A Keeper on a socket of this test alone (its HEPHAISTOS_HOME gives it one), without systemd
    (systemctl fails in the tests); its Terminals ended afterwards (`ending_terminals`)."""
    found = TmuxKeeper.from_settings(paths)
    with ending_terminals(found, paths, monkeypatch):
        yield found


def tested_server(keeper: TmuxKeeper) -> None:
    """Fails unless the server of `keeper`, if it runs, has the name of this run in its
    environment, as each process started in the test has."""
    if not keeper.running():
        return
    command = [keeper.binary, "-L", keeper.socket, "display-message", "-p", "#{pid}"]
    server = int(subprocess.run(command, capture_output=True, encoding="utf-8", check=True).stdout)
    if not processes.has_variable(server, guards.RUN_VARIABLE, os.environ[guards.RUN_VARIABLE]):
        pytest.fail("the tmux server of this test runs without the environment of the test")


@pytest.fixture
def systemd_keeper(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Iterator[TmuxKeeper]:
    """A Keeper with the real systemd user manager; skips the test where there is none. Its
    Terminals are ended afterwards (`ending_terminals`), and the empty scopes stopped.

    What it starts in a scope takes the environment of the manager, as for users, but for the
    homes and the name of the run, which it takes from the test (`guards.Tested`): so its tmux
    server and Terminals reach no real file, and the check at the end of the run finds them.
    systemd-run, starting a scope, runs its command in the environment it was given itself.
    Another Keeper, e.g. one that a command makes, takes that of the manager: the test fails
    where one started the server so (`tested_server`).
    """
    fake = guards.failing_tools()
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
    manager = dataclasses.replace(manager, environment=guards.Tested(manager.environment))
    found = TmuxKeeper.from_settings(paths)
    monkeypatch.setattr(found, "user_manager", manager)

    # A Terminal ended while systemd starts its scope can leave the scope behind, empty, until
    # logout: so the server ends once each has its scope, and empty scopes are stopped.
    def settled(pid: int) -> bool:  # in its scope, or ended
        unit = scope_of(pid)
        return unit is None or fnmatch.fnmatchcase(unit, terminal_scopes(found.socket))

    try:
        with ending_terminals(found, paths, monkeypatch):
            yield found
            for session in found.sessions() if found.running() else []:
                if session.terminal_id is not None and session.pid is not None:
                    eventually(functools.partial(settled, session.pid))
            tested_server(found)
    finally:
        manager.stop_empty(terminal_scopes(found.socket))
