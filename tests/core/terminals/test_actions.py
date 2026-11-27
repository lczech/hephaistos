import dataclasses
import fnmatch
import logging
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hephaistos.core import config
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.registry import machines
from hephaistos.core.state import terminals
from hephaistos.core.state.terminals import NoSuchTerminalError, TerminalState, TerminalStatus
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import KeeperError, LeftoversUnknownError, Session
from hephaistos.core.terminals.tmux import TmuxKeeper, scope_of, terminal_scopes, terminal_unit
from hephaistos.core.utils import processes, scopes
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import Timestamp, new_id
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.scopes import Scopes
from support import Reaped, Spawn, eventually, kill_nothing, signal_own, slow_scopes

pytestmark = pytest.mark.tmux


@pytest.fixture
def set_up(paths: Paths, keeper: TmuxKeeper) -> Paths:
    """A Machine whose Keeper is the one of this test, its server ended afterwards."""
    del keeper
    machines.set_up(paths, "laptop")
    return paths


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    path = tmp_path / "proj"
    path.mkdir()
    return path


def tmux(keeper: TmuxKeeper, *args: str) -> str:
    command = [keeper.binary, "-L", keeper.socket, "-f", "/dev/null", *args]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"tmux {args[0]} failed: {result.stderr}"
    return result.stdout


def stored(paths: Paths) -> dict[str, terminals.TerminalState]:
    with read_session(paths) as session:
        return {state.name: state for state in terminals.on_this_machine(session)}


def lose_all(keeper: TmuxKeeper, paths: Paths) -> None:
    """Kills the server, as a crash would, and observes that."""
    tmux(keeper, "kill-server")
    actions.observer.observe(paths, keeper)


def test_default_names(set_up: Paths, proj: Path) -> None:
    names = [actions.create(set_up, proj).name for _ in range(3)]
    assert names == ["proj-1", "proj-2", "proj-3"]
    assert all(state.status is TerminalStatus.OPEN for state in stored(set_up).values())


def test_a_given_name_and_command(set_up: Paths, proj: Path) -> None:
    created = actions.create(set_up, proj, name="build", command=["sleep", "60"])
    assert (created.name, created.command, created.directory) == ("build", ("sleep", "60"), proj)
    assert stored(set_up)["build"].command == ("sleep", "60")


@pytest.mark.parametrize("name", ["", "-x", "a.b", "a:b", "a b", "x" * 65])
def test_invalid_names(set_up: Paths, proj: Path, name: str) -> None:
    with pytest.raises(HephaistosError, match="is not a terminal name"):
        actions.create(set_up, proj, name=name)


def test_the_longest_name(set_up: Paths, proj: Path) -> None:
    assert actions.create(set_up, proj, name="x" * 64).name == "x" * 64


def test_names_taken(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    actions.create(set_up, proj, name="api")
    with pytest.raises(
        HephaistosError, match=r"^a terminal named api exists; choose another name$"
    ):
        actions.create(set_up, proj, name="api")
    tmux(keeper, "new-session", "-d", "-s", "mine")  # by hand, not observed yet
    with pytest.raises(HephaistosError, match=r"^a terminal named mine exists"):
        actions.create(set_up, proj, name="mine")
    lose_all(keeper, set_up)
    lost = r"^a lost terminal named api exists; run `hephaistos terminal close api` to remove it,"
    with pytest.raises(HephaistosError, match=lost):
        actions.create(set_up, proj, name="api")
    assert actions.create(set_up, proj).name == "proj-1"  # lost names stay taken


def test_default_names_skip_sessions_made_by_hand(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj)
    tmux(keeper, "new-session", "-d", "-s", "proj-2")
    assert actions.create(set_up, proj).name == "proj-3"


@pytest.mark.stress
def test_default_names_race(set_up: Paths, proj: Path, spawned: Spawn) -> None:
    script = (
        "import sys; from pathlib import Path;"
        "from hephaistos.core.terminals import actions;"
        "from hephaistos.core.utils.paths import Paths;"
        "print(actions.create(Paths.from_environment(), Path(sys.argv[1])).name)"
    )
    processes = [
        spawned([sys.executable, "-c", script, str(proj)], stdout=subprocess.PIPE, text=True)
        for _ in range(10)
    ]
    names = [process.communicate(timeout=60)[0].strip() for process in processes]
    assert all(process.returncode == 0 for process in processes)
    assert sorted(names, key=terminals.name_order) == [f"proj-{n}" for n in range(1, 11)]
    assert list(stored(set_up)) == [f"proj-{n}" for n in range(1, 11)]  # numbers in order


@pytest.mark.parametrize("name", ["a b", "ünï", "new\nline", "tab\tx"])
def test_odd_directories(set_up: Paths, tmp_path: Path, name: str) -> None:
    (tmp_path / name).mkdir()
    created = actions.create(set_up, tmp_path / name)
    assert created.directory == tmp_path / name
    assert created.name.endswith("-1")


def test_a_symlink_is_resolved(set_up: Paths, proj: Path, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(proj)
    assert actions.create(set_up, tmp_path / "link").directory == proj


def test_directories_refused(set_up: Paths, tmp_path: Path) -> None:
    with pytest.raises(HephaistosError, match=r": No such file or directory$"):
        actions.create(set_up, tmp_path / "missing")
    (tmp_path / "file").write_text("")
    with pytest.raises(HephaistosError, match=r": Not a directory$"):
        actions.create(set_up, tmp_path / "file")
    (tmp_path / "closed").mkdir(mode=0o600)
    if os.access(tmp_path / "closed", os.X_OK):
        pytest.skip("running as root: every directory can be entered")
    with pytest.raises(HephaistosError, match=r"/closed: Permission denied$"):
        actions.create(set_up, tmp_path / "closed")
    with pytest.raises(HephaistosError, match=r"/closed/inside: Permission denied$"):
        actions.create(set_up, tmp_path / "closed" / "inside")


def test_the_directory_gone_later(set_up: Paths, tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    actions.create(set_up, gone, name="api", command=["sleep", "60"])
    gone.rmdir()
    assert actions.rename(set_up, "api", "web").directory == gone


@pytest.mark.parametrize(
    "command",
    [
        ["sh", "-c", "exec sleep 60", "x;"],
        ["sh", "-c", "exec sleep 60", "", 'it\'s "quoted"'],
        ["sh", "-c", "exec sleep 60", *["a" * 50] * 200],
    ],
)
def test_odd_commands(set_up: Paths, proj: Path, command: list[str]) -> None:
    created = actions.create(set_up, proj, name="odd", command=command)
    assert created.command == tuple(command)


@pytest.fixture
def settled(keeper: TmuxKeeper, monkeypatch: pytest.MonkeyPatch) -> TmuxKeeper:
    """The Keeper, whose `create` returns once the program it started ended, which it must: so
    the observation after it finds that, whatever the load."""
    create = keeper.create

    def created_then_settled(  # noqa: PLR0913 - those of `create`
        terminal_id: uuid.UUID,
        name: str,
        directory: Path,
        command: Sequence[str] | None,
        environment: Mapping[str, str],
        *,
        size: tuple[int, int] | None = None,
    ) -> Session:
        session = create(terminal_id, name, directory, command, environment, size=size)
        eventually(lambda: all(s.ending for s in keeper.sessions() if s.name == name) or None)
        return session

    monkeypatch.setattr(keeper, "create", created_then_settled)
    return keeper


@pytest.fixture
def slow(keeper: TmuxKeeper, tmp_path: Path) -> TmuxKeeper:
    """A Keeper on the same socket, with slow scopes; see `slow_scopes`."""
    return TmuxKeeper(
        binary=keeper.binary,
        socket=keeper.socket,
        config_file=keeper.config_file,
        history=keeper.history,
        detect_scopes=lambda: slow_scopes(tmp_path),
    )


@pytest.mark.parametrize(
    ("command", "status"), [(["true"], 0), (["false"], 1), (["no-such-program-hephaistos"], 127)]
)
def test_a_command_that_ended_already_is_created_ended(
    set_up: Paths, settled: TmuxKeeper, proj: Path, command: list[str], status: int
) -> None:
    """To be seen, e.g. what a typo gave: its screen stays."""
    keeper = settled
    created = actions.create(set_up, proj, name="quick", command=command, keeper=keeper)
    assert (created.status, created.exit_status, created.command) == (
        TerminalStatus.ENDED,
        status,
        tuple(command),
    )
    assert stored(set_up)["quick"] == created
    assert created.program == command[0]  # not a wrapper tmux gave, while starting or dead
    if status == 127:
        assert "no-such-program-hephaistos" in everything(keeper, "quick")


def test_a_command_still_starting_is_created_open(
    set_up: Paths, slow: TmuxKeeper, proj: Path
) -> None:
    """Then it ends as any command does, staying with its screen."""
    command = ["no-such-program-hephaistos"]
    created = actions.create(set_up, proj, name="quick", command=command, keeper=slow)
    assert created.status is TerminalStatus.OPEN  # its wrapper still waits
    eventually(lambda: slow.session("quick").ending)
    actions.observer.observe(set_up, slow)
    state = stored(set_up)["quick"]
    assert (state.status, state.exit_status) == (TerminalStatus.ENDED, 127)


def test_a_shell_that_closed_already(set_up: Paths, settled: TmuxKeeper, proj: Path) -> None:
    """E.g. a profile that exits: refused, as nothing is left of it."""
    with pytest.raises(
        HephaistosError,
        match=r"^terminal quick closed: its shell, /bin/false, exited;"
        r" check SHELL, or the profile of that shell$",
    ):
        actions.create(
            set_up, proj, name="quick", keeper=settled, environment={"SHELL": "/bin/false"}
        )
    assert stored(set_up) == {}


def test_a_shell_still_starting_is_created_open(
    set_up: Paths, slow: TmuxKeeper, proj: Path
) -> None:
    """Then it closes as any shell that exits does."""
    environment = {"SHELL": "/bin/false"}
    created = actions.create(set_up, proj, name="quick", keeper=slow, environment=environment)
    assert created.status is TerminalStatus.OPEN
    eventually(lambda: not slow.sessions())
    actions.observer.observe(set_up, slow)
    assert stored(set_up) == {}
    with pytest.raises(
        HephaistosError, match=r"^terminal quick closed before attaching: its shell, /bin/false,"
    ):
        actions.attach_created(set_up, created, keeper=slow, environment=environment)


def test_rename(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    created = actions.create(set_up, proj, name="api")
    actions.create(set_up, proj, name="web")
    assert actions.rename(set_up, "api", "api").id == created.id  # the same: nothing to do
    renamed = actions.rename(set_up, "api", "back")
    assert (renamed.id, renamed.name) == (created.id, "back")
    assert {session.name for session in keeper.sessions()} == {"back", "web"}
    with pytest.raises(HephaistosError, match=r"^a terminal named web exists"):
        actions.rename(set_up, "back", "web")
    with pytest.raises(HephaistosError, match="is not a terminal name"):
        actions.rename(set_up, "back", "a.b")
    with pytest.raises(NoSuchTerminalError, match=r"^no terminal named nope on this machine$"):
        actions.rename(set_up, "nope", "x")


def test_rename_a_lost_one(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    created = actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    renamed = actions.rename(set_up, "api", "old")
    assert (renamed.id, renamed.name, renamed.status) == (created.id, "old", "lost")


def test_close(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    actions.create(set_up, proj, name="api")
    actions.create(set_up, proj, name="web")
    closed = actions.close(set_up, "api")
    assert (closed.was.name, closed.closing) == ("api", None)
    assert list(stored(set_up)) == ["web"]
    assert {session.name for session in keeper.sessions()} == {"web"}
    with pytest.raises(NoSuchTerminalError):
        actions.close(set_up, "api")


def test_close_one_lost_meanwhile(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actions.create(set_up, proj, name="api")
    kill = keeper.kill

    def crashed_first(session: Session, **how: bool) -> None:
        tmux(keeper, "kill-server")  # the server ends after the first observation
        kill(session, **how)

    monkeypatch.setattr(keeper, "kill", crashed_first)
    actions.close(set_up, "api", keeper=keeper)
    assert stored(set_up) == {}  # not left as lost


@pytest.mark.parametrize("boot", ["this", "an earlier one"])
def test_close_a_lost_one_of_a_scope_systemd_does_not_answer_about(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, boot: str
) -> None:
    """E.g. closed over SSH, without a user manager: what is left of one lost in this boot is
    unknown, so the close is refused, naming it and what to do; of one lost in an earlier boot,
    nothing is left, so it closes."""
    created = actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    boot_id = actions.observer.boot_id() if boot == "this" else "before"
    with write_session(set_up) as written:
        written.conn.execute(
            "UPDATE state_terminals SET scoped = 1, boot_id = ? WHERE id = ?",
            (boot_id, created.id.bytes),
        )
    if boot == "this":
        for force, done in [(False, "close"), (True, "kill")]:
            with pytest.raises(actions.ScopeUnreachableError) as refused:
                actions.close(set_up, "api", keeper=keeper, force=force)
            assert str(refused.value) == (
                "terminal api ran in a systemd scope, and the systemd user manager does not"
                " answer here"
            )
            assert (refused.value.done, refused.value.lasting) == (done, True)
        with pytest.raises(actions.ScopeUnreachableError) as refused:
            actions.restore(set_up, "api", keeper=keeper)
        assert refused.value.done == "restore"
        assert stored(set_up)["api"].status is TerminalStatus.LOST
    else:
        assert actions.close(set_up, "api", keeper=keeper).closing is None
        assert stored(set_up) == {}


@pytest.mark.parametrize("force", [False, True], ids=["close", "kill"])
def test_one_in_a_scope_is_not_closed_where_systemd_does_not_answer(
    set_up: Paths,
    systemd_keeper: TmuxKeeper,
    proj: Path,
    force: bool,  # noqa: FBT001
) -> None:
    """E.g. from a CLI in a sudo or container shell: what is left of it could not be told once
    its session ended, so it is refused before anything ends, saying so."""
    command = ["sleep", "600"]
    actions.create(set_up, proj, name="api", command=command, keeper=systemd_keeper)
    assert observed_running(set_up, systemd_keeper, "api", "sleep").scoped
    cli = without_systemd(systemd_keeper)
    with pytest.raises(actions.ScopeUnreachableError) as refused:
        actions.close(set_up, "api", force=force, keeper=cli)
    assert str(refused.value) == (
        "terminal api runs in a systemd scope, and the systemd user manager does not answer here"
    )
    assert systemd_keeper.session("api").alive  # nothing ended
    found = stored(set_up)["api"]
    assert (found.status, found.closed_at) == (TerminalStatus.OPEN, None)


def test_one_in_a_scope_is_not_closed_while_systemd_is_late(
    set_up: Paths, systemd_keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. under heavy load: the user manager did not answer the Keeper in time, which may
    pass, so it is refused before anything ends, saying to try again; a new Keeper asks again,
    and closes it."""
    actions.create(set_up, proj, name="api", command=["sleep", "600"], keeper=systemd_keeper)
    assert observed_running(set_up, systemd_keeper, "api", "sleep").scoped
    monkeypatch.setattr(scopes, "TIMEOUT", 0.3)

    def late() -> Scopes:
        raise scopes.UnansweredError("show-environment")

    with pytest.raises(actions.ScopeUnreachableError) as refused:
        actions.close(set_up, "api", keeper=without_systemd(systemd_keeper, late))
    assert str(refused.value) == (
        "terminal api runs in a systemd scope, and the systemd user manager did not answer within"
        " 0.3 s; try again"
    )
    assert not refused.value.lasting
    assert systemd_keeper.session("api").alive  # nothing ended
    actions.close(set_up, "api")  # a new Keeper, which systemd answers
    assert stored(set_up) == {}


def without_systemd(
    keeper: TmuxKeeper, detect: Callable[[], Scopes | None] = lambda: None
) -> TmuxKeeper:
    """A Keeper on the socket of `keeper` where the systemd user manager does not answer, as
    `detect` finds it: by default not at all."""
    return TmuxKeeper(
        binary=keeper.binary,
        socket=keeper.socket,
        config_file=keeper.config_file,
        history=keeper.history,
        detect_scopes=detect,
    )


def test_one_closing_since_an_earlier_boot_asks_systemd_nothing(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    """Nothing of it is left after a reboot, so it closes, also where systemd does not answer."""
    created = actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    with write_session(set_up) as written:
        written.conn.execute(
            "UPDATE state_terminals SET status = 'closing', closed_at = noticed_at,"
            " noticed_at = NULL, lost_because = NULL, scoped = 1, boot_id = 'before' WHERE id = ?",
            (created.id.bytes,),
        )
    assert not actions.observer.observe_closing(set_up, keeper)
    assert stored(set_up) == {}


def test_close_a_lost_one(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    assert actions.close(set_up, "api").was.status is TerminalStatus.LOST
    assert stored(set_up) == {}


def test_a_close_of_a_lost_one_closes_it_restored_meanwhile(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process restores it after the close found it lost, before its row is removed."""
    actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    check = keeper.check_leftovers

    def restored_meanwhile(terminal_id: uuid.UUID, *, scoped: bool) -> None:
        monkeypatch.setattr(keeper, "check_leftovers", check)  # once: the restore checks too
        check(terminal_id, scoped=scoped)
        actions.restore(set_up, terminal_id, keeper=keeper, environment={"SHELL": "/bin/sh"})

    monkeypatch.setattr(keeper, "check_leftovers", restored_meanwhile)
    actions.close(set_up, "api", keeper=keeper)
    actions.observer.observe(set_up, keeper)
    assert (stored(set_up), keeper.sessions()) == ({}, [])


def test_a_close_of_a_lost_one_restored_meanwhile_counts_it_closed_once_gone(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the restore, finding it closed, ends its new session before the close ends it."""
    actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    check, close = keeper.check_leftovers, actions.close

    def restored_meanwhile(terminal_id: uuid.UUID, *, scoped: bool) -> None:
        monkeypatch.setattr(keeper, "check_leftovers", check)
        check(terminal_id, scoped=scoped)
        actions.restore(set_up, terminal_id, keeper=keeper, environment={"SHELL": "/bin/sh"})

    def ended_first(*args: Any, **kwargs: Any) -> actions.Closed:  # noqa: ANN401 - of `close`
        tmux(keeper, "kill-session", "-t", keeper.session("api").key)  # by that restore
        return close(*args, **kwargs)

    monkeypatch.setattr(keeper, "check_leftovers", restored_meanwhile)
    monkeypatch.setattr(actions, "close", ended_first)  # the close as it closes it again
    assert close(set_up, "api", keeper=keeper).closing is None
    assert (stored(set_up), keeper.sessions()) == ({}, [])


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_restore_of_one_closed_meanwhile_ends_what_it_started(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Another process closes it before or after the restore starts its session."""
    created = actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    create = keeper.create

    def closed_meanwhile(*args: Any, **kwargs: Any) -> Session:  # noqa: ANN401 - those of `create`
        if when == "before":
            actions.close(set_up, created.id, keeper=keeper)
        made = create(*args, **kwargs)
        if when == "after":
            actions.close(set_up, created.id, keeper=keeper)
        return made

    monkeypatch.setattr(keeper, "create", closed_meanwhile)
    with pytest.raises(HephaistosError, match=r"^terminal api closed meanwhile$"):
        actions.restore(set_up, "api", keeper=keeper, environment={"SHELL": "/bin/sh"})
    actions.observer.observe(set_up, keeper)
    assert (stored(set_up), keeper.sessions()) == ({}, [])


def test_kill(set_up: Paths, proj: Path, tmp_path: Path) -> None:
    script = f'trap "" HUP TERM; echo $$ > {tmp_path}/pid; exec sleep 60'
    actions.create(set_up, proj, name="stubborn", command=["sh", "-c", script])
    actions.close(set_up, "stubborn", force=True)
    assert stored(set_up) == {}


def observed_running(paths: Paths, keeper: TmuxKeeper, name: str, program: str) -> TerminalState:
    """The Terminal `name` once observed with `program` in its foreground."""

    def running() -> TerminalState | None:
        actions.observer.observe(paths, keeper)
        state = stored(paths)[name]
        return state if state.program == program else None

    found = eventually(running)
    assert found is not None
    return found


def test_at_its_prompt_by_the_foreground_process(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    actions.observer.observe(set_up, keeper)
    shell = stored(set_up)["api"]
    assert shell.at_prompt
    assert shell.program_pid == shell.pid == keeper.session("api").pid
    tmux(keeper, "send-keys", "-t", "=api:", "sleep 60", "Enter")
    running = observed_running(set_up, keeper, "api", "sleep")
    assert not running.at_prompt
    assert running.program_pid not in {None, running.pid}
    tmux(keeper, "send-keys", "-t", "=api:", "C-c", "sh", "Enter")  # a shell in the shell
    nested = observed_running(set_up, keeper, "api", "sh")
    assert (nested.at_prompt, nested.pid) == (False, shell.pid)


def test_close_only_at_its_prompt(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    tmux(keeper, "send-keys", "-t", "=api:", "sleep 60", "Enter")
    observed_running(set_up, keeper, "api", "sleep")
    with pytest.raises(
        actions.ProgramRunningError, match=r"^'sleep' is running in api$"
    ) as refused:
        actions.close(set_up, "api", only_at_prompt=True)
    assert refused.value.terminal_id == stored(set_up)["api"].id
    assert keeper.session("api").ending is None  # left running
    tmux(keeper, "send-keys", "-t", "=api:", "C-c", "")
    observed_running(set_up, keeper, "api", "sh")
    actions.close(set_up, "api", only_at_prompt=True)
    assert stored(set_up) == {}


def children(pid: int) -> list[str]:
    """The programs of the children of a process."""
    return [name for _, name in children_by_pid(pid)]


def children_by_pid(pid: int) -> list[tuple[int, str]]:
    """The children of a process, each by its ID and program."""
    found = subprocess.run(
        ["ps", "-o", "pid=,comm=", "--ppid", str(pid)], capture_output=True, text=True, check=False
    )
    listed = (line.split(None, 1) for line in found.stdout.splitlines())
    return [(int(child), name.strip()) for child, name in listed]


def test_at_its_prompt_only_in_every_pane(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    """Closing ends every pane, so one split off running a command keeps it from its prompt."""
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    tmux(keeper, "split-window", "-d", "-t", "=api:", "sleep 60")

    def split() -> TerminalState | None:
        actions.observer.observe(set_up, keeper)
        state = stored(set_up)["api"]
        return state if state.panes == 2 else None

    found = eventually(split)
    assert found is not None
    assert not found.at_prompt
    assert (found.program, found.program_pid) == ("sh", found.pid)  # of the first pane
    with pytest.raises(actions.ProgramRunningError, match=r"^'sleep' is running in api$"):
        actions.close(set_up, "api", only_at_prompt=True)
    assert keeper.session("api").panes == 2  # left running


def test_at_its_prompt_after_exec(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    """`exec` keeps the process, whichever shell then waits at the prompt."""
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    actions.observer.observe(set_up, keeper)
    before = stored(set_up)["api"]
    tmux(keeper, "send-keys", "-t", "=api:", "exec bash --norc --noprofile", "Enter")
    after = observed_running(set_up, keeper, "api", "bash")
    assert (after.at_prompt, after.pid) == (True, before.pid)


def test_at_its_prompt_where_the_shell_does_not_say(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """Known limits: a shell without job control keeps what it runs in its own process group, so
    in the foreground; a job in the background is not in the foreground either way."""
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    pid = keeper.session("api").pid
    assert pid is not None
    tmux(keeper, "send-keys", "-t", "=api:", "sleep 61 &", "Enter")
    eventually(lambda: "sleep" in children(pid))
    # The job is in a process group of its own, not in the foreground: as the server ends, it
    # gets no SIGHUP, which sh does not pass on either, so it would outlive the test.
    reaped.extend(child for child, name in children_by_pid(pid) if name == "sleep")
    actions.observer.observe(set_up, keeper)
    assert stored(set_up)["api"].at_prompt
    tmux(keeper, "send-keys", "-t", "=api:", "set +m; sleep 62", "Enter")
    eventually(lambda: children(pid).count("sleep") == 2)
    actions.observer.observe(set_up, keeper)
    assert stored(set_up)["api"].at_prompt


def test_close_only_at_its_prompt_where_the_os_does_not_say(
    set_up: Paths, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. without ps: what runs is unknown, so it is not at its prompt, and its shell is not
    blamed."""
    actions.create(set_up, proj, name="api")

    def unknown(_: object) -> dict[int, int]:
        return {}

    monkeypatch.setattr(processes, "foreground_groups", unknown)
    with pytest.raises(actions.ProgramRunningError, match=r"^cannot tell what runs in api$"):
        actions.close(set_up, "api", only_at_prompt=True)
    assert stored(set_up)["api"].program_pid is None


def test_close_only_at_its_prompt_refuses_a_command(set_up: Paths, proj: Path) -> None:
    """Its program is no shell, so it never waits at a prompt: closing ends it."""
    actions.create(set_up, proj, name="job", command=["sleep", "60"])
    with pytest.raises(actions.ProgramRunningError, match=r"^'sleep' is running in job$"):
        actions.close(set_up, "job", only_at_prompt=True)
    actions.close(set_up, "job")
    assert stored(set_up) == {}


@pytest.mark.parametrize("command", [None, ["sleep", "60"]], ids=["shell", "command"])
def test_close_only_detached_leaves_one_attached_elsewhere(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, command: list[str] | None
) -> None:
    """Before what runs counts, also for a command, which is always running; the close recorded
    goes again."""
    actions.create(set_up, proj, name="api", command=command)
    actions.create(set_up, proj, name="beside", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "beside")
    attach = f"TMUX= {keeper.binary} -L {keeper.socket} attach -t =api"
    tmux(keeper, "send-keys", "-t", "=beside:", attach, "Enter")
    eventually(lambda: keeper.session("api").attached == 1)
    for at_prompt in (True, False):
        with pytest.raises(actions.AttachedElsewhereError):
            actions.close(set_up, "api", only_at_prompt=at_prompt, only_detached=True)
        assert stored(set_up)["api"].status is TerminalStatus.OPEN
        assert stored(set_up)["api"].closed_at is None
    tmux(keeper, "detach-client", "-s", "=api")
    eventually(lambda: keeper.session("api").attached == 0)
    if command is None:
        actions.close(set_up, "api", only_at_prompt=True, only_detached=True)
    else:
        with pytest.raises(actions.ProgramRunningError):
            actions.close(set_up, "api", only_at_prompt=True, only_detached=True)
        actions.close(set_up, "api", only_detached=True)
    assert set(stored(set_up)) == {"beside"}


def test_close_only_at_its_prompt_closes_ended_and_lost_ones(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    ended_one(set_up, keeper, proj)
    actions.create(set_up, proj, name="api")
    observed = stored(set_up)
    assert (observed["build"].program_pid, observed["build"].at_prompt) == (None, False)
    actions.close(set_up, "build", only_at_prompt=True)
    lose_all(keeper, set_up)
    lost = stored(set_up)["api"]
    assert (lost.pid, lost.program_pid, lost.at_prompt) == (None, None, False)
    actions.close(set_up, "api", only_at_prompt=True)
    assert stored(set_up) == {}


@pytest.mark.stress
def test_closes_at_once(set_up: Paths, proj: Path) -> None:
    actions.create(set_up, proj, name="api")

    def attempt(_: int) -> str:
        try:
            actions.close(set_up, "api")
        except NoSuchTerminalError:
            return "gone"
        return "killed"

    with ThreadPoolExecutor(2) as pool:
        outcomes = sorted(pool.map(attempt, range(2)))
    assert outcomes in (["gone", "killed"], ["killed", "killed"])
    assert stored(set_up) == {}


@pytest.mark.stress
def test_a_rename_racing_a_close(set_up: Paths, proj: Path) -> None:
    actions.create(set_up, proj, name="api")

    def rename(_: int) -> str:
        try:
            actions.rename(set_up, "api", "web")
        except NoSuchTerminalError:
            return "gone"
        return "renamed"

    with ThreadPoolExecutor(2) as pool:
        renaming = pool.submit(rename, 0)
        pool.submit(actions.close, set_up, "api")
        assert renaming.result() in ("gone", "renamed")
    actions.observer.observe(set_up)
    assert len(stored(set_up)) <= 1


def test_lost_ones_are_logged(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, caplog: pytest.LogCaptureFixture
) -> None:
    actions.create(set_up, proj, name="api")
    actions.create(set_up, proj, name="web")
    with caplog.at_level(logging.INFO, logger="hephaistos.core.state.terminals"):
        lose_all(keeper, set_up)
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "the server of the keeper is gone: 2 terminals lost"),
    ]


def keeper_options(keeper: TmuxKeeper) -> list[str]:
    return ["-u", "-L", keeper.socket, "-f", str(keeper.config_file)]


def everything(keeper: TmuxKeeper, name: str) -> str:
    """What the pane of a Terminal shows, its scrollback included."""
    return tmux(keeper, "capture-pane", "-p", "-J", "-S", "-", "-t", f"={name}:")


def prompted(keeper: TmuxKeeper, name: str) -> None:
    """Waits for the prompt of its shell: keys typed while its profile runs may be lost."""
    eventually(lambda: everything(keeper, name).rstrip().endswith("$"))


def screen(keeper: TmuxKeeper, name: str) -> str:
    """What the pane of a Terminal shows, once its shell has printed something."""
    return eventually(lambda: tmux(keeper, "capture-pane", "-p", "-J", "-t", f"={name}:").strip())


def test_attach(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    created = actions.create(set_up, proj, name="api")
    found, command = actions.attach(set_up, "api", environment={})
    assert found.id == created.id
    key = keeper.session("api").key
    assert command == [keeper.binary, *keeper_options(keeper), "attach-session", "-t", key]


def test_attach_refuses_a_tty_the_terminal_shows(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj, name="api")
    tty = tmux(keeper, "display-message", "-p", "-t", keeper.session("api").key, "#{pane_tty}")
    with pytest.raises(
        HephaistosError,
        match=r"^this command runs inside terminal api, which cannot show itself;"
        r" attach to it from another terminal emulator$",
    ):
        actions.attach(set_up, "api", environment={}, tty=tty.strip())
    actions.attach(set_up, "api", environment={}, tty="/dev/pts/nonexistent")


def test_two_restores_at_once(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = actions.create(set_up, proj, name="api")
    lose_all(keeper, set_up)
    create = keeper.create

    def raced(*args: Any, **kwargs: Any) -> Session:  # noqa: ANN401 - those of `create`
        create(*args, **kwargs)  # another attach, which had seen it lost too, restores it first
        return create(*args, **kwargs)

    monkeypatch.setattr(keeper, "create", raced)
    found, command = actions.attach(set_up, "api", keeper=keeper, environment={"SHELL": "/bin/sh"})
    assert (found.id, found.status) == (created.id, TerminalStatus.OPEN)
    assert command[-2:] == ["-t", keeper.session("api").key]


def test_a_created_one_attaches_by_its_id(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    created = actions.create(set_up, proj, name="api")
    tmux(keeper, "rename-session", "-t", keeper.session("api").key, "renamed")
    command = actions.attach_created(set_up, created, keeper=keeper)
    assert command[-2:] == ["-t", keeper.session("renamed").key]


def test_a_created_command_that_ended_before_attaching(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    """It attaches to its last screen."""
    created = actions.create(set_up, proj, name="build", command=["sleep", "0.5"])
    eventually(lambda: keeper.session("build").ending)
    command = actions.attach_created(set_up, created, keeper=keeper)
    assert command[-2:] == ["-t", keeper.session("build").key]


def test_a_created_shell_that_exited_before_attaching(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    created = actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "sh")
    tmux(keeper, "send-keys", "-t", "=sh:", "exit 1", "Enter")
    eventually(lambda: not keeper.sessions())
    with pytest.raises(
        HephaistosError,
        match=r"^terminal sh closed before attaching: its shell, /bin/sh, exited;"
        r" check SHELL, or the profile of that shell$",
    ):
        actions.attach_created(set_up, created, keeper=keeper, environment={"SHELL": "/bin/sh"})


def test_attach_to_one_ended_meanwhile(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actions.create(set_up, proj, name="api")
    observe = actions.observer.observe

    def observed_then_killed(*args: object, **kwargs: object) -> object:
        result = observe(*args, **kwargs)  # type: ignore[arg-type]
        tmux(keeper, "kill-session", "-t", keeper.session("api").key)
        return result

    monkeypatch.setattr(actions.observer, "observe", observed_then_killed)
    with pytest.raises(HephaistosError, match=r"^terminal api closed meanwhile$"):
        actions.attach(set_up, "api", keeper=keeper, environment={})


def test_attach_decides_by_the_tty_not_the_variable(set_up: Paths, proj: Path) -> None:
    """`HEPHAISTOS_TERMINAL` spreads, e.g. into a tmux of the user whose server started inside the
    Terminal, and from there into sessions shown elsewhere: attaching there is fine."""
    created = actions.create(set_up, proj, name="api")
    spread = {"HEPHAISTOS_TERMINAL": str(created.id)}
    found, _ = actions.attach(set_up, "api", environment=spread, tty="/dev/pts/nonexistent")
    assert found.id == created.id
    with pytest.raises(NoSuchTerminalError):
        actions.attach(set_up, "nope", environment={})


def test_attach_restores_a_lost_one_as_a_shell(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    created = actions.create(set_up, proj, name="build", command=["sleep", "600"])
    lose_all(keeper, set_up)
    lost = stored(set_up)["build"]
    found, _ = actions.attach(set_up, "build", environment={"SHELL": "/bin/sh"})
    assert (found.id, found.name, found.status, found.command) == (
        created.id,
        "build",
        TerminalStatus.OPEN,
        None,  # it runs a shell now, not its command again
    )
    session = keeper.session("build")
    assert (session.terminal_id, session.directory) == (created.id, proj)
    assert lost.noticed_at is not None
    assert screen(keeper, "build").startswith(
        "hephaistos restored this terminal as a new shell, as the tmux server ended"
        f" (noticed {lost.noticed_at.astimezone():%Y-%m-%d %H:%M};"
        f" last active {lost.active_at.astimezone():%Y-%m-%d %H:%M});"
        " earlier output is gone; it ran sleep 600, which does not start again"
    )
    assert eventually(lambda: keeper.session("build").program == "sh")  # the login shell


def test_a_restored_one_says_the_machine_restarted(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj, name="api")
    with write_session(set_up) as session:  # as if seen last in another boot
        state = terminals.by_name(session, "api")
        session.conn.execute(
            "UPDATE state_terminals SET boot_id = 'before' WHERE id = ?", (state.id.bytes,)
        )
    lose_all(keeper, set_up)
    assert stored(set_up)["api"].lost_because == "reboot"
    actions.attach(set_up, "api", environment={"SHELL": "/bin/sh"})
    said = "hephaistos restored this terminal as a new shell, as the machine restarted (noticed"
    assert screen(keeper, "api").startswith(said)


def test_a_restored_one_starts_in_its_last_directory(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    (proj / "sub").mkdir()
    actions.create(set_up, proj, name="api", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "api")
    tmux(keeper, "send-keys", "-t", "=api:", "cd sub", "Enter")
    eventually(lambda: keeper.session("api").current_directory == proj / "sub")
    actions.observer.observe(set_up, keeper)
    lose_all(keeper, set_up)
    actions.attach(set_up, "api", environment={"SHELL": "/bin/sh"})
    assert keeper.session("api").current_directory == proj / "sub"
    assert "so it starts in" not in screen(keeper, "api")
    assert stored(set_up)["api"].directory == proj  # where it started, as before


def test_a_restored_one_whose_directory_is_gone_starts_in_its_nearest_parent(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    gone = proj / "gone" / "deeper"
    gone.mkdir(parents=True)
    actions.create(set_up, gone, name="api")
    lose_all(keeper, set_up)
    gone.rmdir()
    gone.parent.rmdir()
    actions.attach(set_up, "api", environment={"SHELL": "/bin/sh"})
    assert f"{gone} is gone, so it starts in {proj}" in screen(keeper, "api")
    assert keeper.session("api").current_directory == proj
    assert stored(set_up)["api"].directory == gone  # where it started, as before


def lost_in(directory: Path, current: Path | None = None) -> terminals.TerminalState:
    """A lost Terminal that started in `directory`, last seen in `current`."""
    now = datetime.now(UTC)
    return terminals.TerminalState(
        id=uuid.uuid4(), name="api", directory=directory, command=None,
        status=TerminalStatus.LOST, boot_id="boot", started_at=now, active_at=now,
        current_directory=current, program="sh", attached=0, panes=1,
        observed_at=Timestamp(0), observed_by=uuid.uuid4(), noticed_at=now,
    )  # fmt: skip


def test_restoring_starts_at_home_where_no_parent_but_the_root_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    gone = Path("/nonexistent-hephaistos-test/deeper")
    assert actions.restored_in(lost_in(gone.parent / "start", gone)) == (
        tmp_path,
        f"; {gone} is gone, so it starts in the home directory",
    )
    assert actions.restored_in(lost_in(tmp_path)) == (tmp_path, "")


def test_restoring_starts_where_it_started_if_its_last_directory_is_gone(tmp_path: Path) -> None:
    start, gone = tmp_path / "start", tmp_path / "build" / "gone"
    start.mkdir()
    assert actions.restored_in(lost_in(start, gone)) == (
        start,
        f"; {gone} is gone, so it starts where it started",
    )


def noticed_days_ago(paths: Paths, name: str, days: float) -> None:
    """Moves back when the session of a Terminal was found gone."""
    moment = datetime.now(UTC) - timedelta(days=days)
    with write_session(paths) as session:
        session.conn.execute(
            "UPDATE state_terminals SET noticed_at = ? WHERE name = ?",
            (int(moment.timestamp() * 1000), name),
        )


def test_terminals_gone_long_ago_are_forgotten(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    for name in ("old", "recent"):
        actions.create(set_up, proj, name=name)
    ended_one(set_up, keeper, proj, name="ended")
    lose_all(keeper, set_up)  # the ended one with its last screen
    actions.create(set_up, proj, name="open")
    noticed_days_ago(set_up, "old", 30.1)
    noticed_days_ago(set_up, "ended", 40)
    noticed_days_ago(set_up, "recent", 29.9)
    forgotten = actions.forget_gone(set_up)
    assert sorted(found.name for found in forgotten) == ["ended", "old"]
    assert sorted(stored(set_up)) == ["open", "recent"]
    assert actions.forget_gone(set_up, now=datetime.now(UTC) + timedelta(hours=1)) == []
    later = actions.forget_gone(set_up, now=datetime.now(UTC) + timedelta(days=2))
    assert [found.name for found in later] == ["recent"]


def test_terminals_gone_are_never_forgotten_with_0_days(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj, name="old")
    lose_all(keeper, set_up)
    noticed_days_ago(set_up, "old", 1000)
    never = dataclasses.replace(config.DEFAULTS.terminals, forget_after_days=0)
    config.activate(dataclasses.replace(config.DEFAULTS, terminals=never))
    assert actions.forget_gone(set_up) == []
    assert list(stored(set_up)) == ["old"]


# Ended ones: their session stays until killed; those whose session went too keep their row.


def ended_one(paths: Paths, keeper: TmuxKeeper, proj: Path, name: str = "build") -> None:
    """Creates a command Terminal that ends with status 3, once observed so."""
    actions.create(paths, proj, name=name, command=["sh", "-c", "echo built; exit 3"])
    eventually(lambda: keeper.session(name).ending)
    actions.observer.observe(paths, keeper)


def test_attach_to_an_ended_one_shows_its_last_screen(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    ended_one(set_up, keeper, proj)
    found, command = actions.attach(set_up, "build", environment={})
    assert (found.status, found.exit_status) == (TerminalStatus.ENDED, 3)
    assert command[-2:] == ["-t", keeper.session("build").key]
    assert "built" in everything(keeper, "build")
    assert len(keeper.sessions()) == 1  # nothing started again


def test_attach_to_an_ended_one_whose_screen_went(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    """Refused, as there is nothing to show; nothing starts again, as its command may have been
    anything, e.g. a deployment."""
    ended_one(set_up, keeper, proj)
    lose_all(keeper, set_up)
    with pytest.raises(
        HephaistosError,
        match=r"^the command of terminal build exited with status 3, and its last screen is gone,"
        r" as the tmux server ended; run `hephaistos terminal close build` to remove it$",
    ):
        actions.attach(set_up, "build", environment={"SHELL": "/bin/sh"})
    assert keeper.sessions() == []
    assert stored(set_up)["build"].status is TerminalStatus.ENDED


def test_names_taken_by_ended_ones(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    ended_one(set_up, keeper, proj)
    taken = (
        r"^an ended terminal named build exists;"
        r" run `hephaistos terminal close build` to close it, or choose another name$"
    )
    with pytest.raises(HephaistosError, match=taken):
        actions.create(set_up, proj, name="build")
    actions.create(set_up, proj, name="api")
    with pytest.raises(HephaistosError, match=taken):
        actions.rename(set_up, "api", "build")
    assert actions.create(set_up, proj).name == "proj-1"
    ended_one(set_up, keeper, proj, name="proj-2")
    lose_all(keeper, set_up)  # a name stays taken while the row holds it
    assert actions.create(set_up, proj).name == "proj-3"


def test_rename_an_ended_one(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    ended_one(set_up, keeper, proj)
    renamed = actions.rename(set_up, "build", "built")
    assert (renamed.name, renamed.status, renamed.exit_status) == ("built", "ended", 3)
    assert keeper.session("built").ending is not None
    lose_all(keeper, set_up)
    again = actions.rename(set_up, "built", "old")  # its row alone
    assert (again.name, again.status, again.session_gone) == ("old", "ended", True)


@pytest.mark.parametrize("force", [False, True])
def test_close_an_ended_one(set_up: Paths, keeper: TmuxKeeper, proj: Path, force: bool) -> None:  # noqa: FBT001
    ended_one(set_up, keeper, proj)
    actions.create(set_up, proj, name="api")
    killed = actions.close(set_up, "build", force=force).was
    assert (killed.name, killed.status) == ("build", TerminalStatus.ENDED)
    assert [session.name for session in keeper.sessions()] == ["api"]
    assert list(stored(set_up)) == ["api"]


def test_close_an_ended_one_whose_session_went(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    ended_one(set_up, keeper, proj)
    lose_all(keeper, set_up)
    killed = actions.close(set_up, "build").was
    assert (killed.status, killed.session_gone) == (TerminalStatus.ENDED, True)
    assert stored(set_up) == {}


def test_a_command_that_ends_while_running_is_kept(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    """With how and when, through observations that come after."""
    actions.create(set_up, proj, name="job", command=["sh", "-c", "sleep 0.5; kill -TERM $$"])
    assert stored(set_up)["job"].status is TerminalStatus.OPEN
    eventually(lambda: keeper.session("job").ending)
    for _ in range(3):
        actions.observer.observe(set_up, keeper)
    state = stored(set_up)["job"]
    assert (state.status, state.exit_status, state.ended_at is not None) == ("ended", None, True)
    assert terminals.ending_text(state) in {"ended by signal 15 (SIGTERM)", "ended by a signal"}


def test_a_shell_that_exits_loses_its_row(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "sh")
    tmux(keeper, "send-keys", "-t", "=sh:", "false; exit", "Enter")
    eventually(lambda: not keeper.sessions())
    actions.observer.observe(set_up, keeper)
    assert stored(set_up) == {}


def test_a_shell_ended_by_a_signal_stays(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    """E.g. by the OOM killer: seen, not gone without a word."""
    actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})
    pid = keeper.session("sh").pid
    assert pid is not None
    signal_own(pid, signal.SIGKILL)
    eventually(lambda: keeper.session("sh").ending)
    actions.observer.observe(set_up, keeper)
    state = stored(set_up)["sh"]
    assert (state.status, state.command, state.exit_status) == ("ended", None, None)


# Closing: what ignores SIGHUP runs on, and the Terminal stays, closing, while any of it is left.

#: A program that ignores SIGHUP, as closing sends, then sleeps `$1` seconds.
STUBBORN = "import signal, sys, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep({})"


def kill_after(seconds: float) -> None:
    """Activates `terminals.kill_after_seconds`."""
    changed = dataclasses.replace(config.DEFAULTS.terminals, kill_after_seconds=seconds)
    config.activate(dataclasses.replace(config.DEFAULTS, terminals=changed))


def stubborn(
    paths: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped, seconds: float = 600
) -> TerminalState:
    """A Terminal whose program ignores SIGHUP and runs `seconds`, once observed running."""
    command = ["python3", "-c", STUBBORN.format(seconds)]
    actions.create(paths, proj, name="stub", command=command, keeper=keeper)
    found = observed_running(paths, keeper, "stub", "python3")
    assert found.pid is not None
    reaped.append(found.pid)
    return found


def alive(pid: int) -> bool:
    """Whether a process runs: not gone, nor a zombie."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return False
    return state != "Z"


def closing_looked_at(paths: Paths, keeper: TmuxKeeper) -> TerminalState | None:
    """The Terminal `stub` once the Daemon would look at what is left; None once gone."""
    actions.observer.observe_closing(paths, keeper)
    return stored(paths).get("stub")


@pytest.mark.parametrize("scoped", [False, True], ids=["by its variable", "by its scope"])
def test_closing_one_whose_program_ignores_sighup(
    set_up: Paths,
    request: pytest.FixtureRequest,
    proj: Path,
    reaped: Reaped,
    scoped: bool,  # noqa: FBT001
) -> None:
    """Without systemd, by `HEPHAISTOS_TERMINAL` in their environment; with, by its scope."""
    keeper: TmuxKeeper = request.getfixturevalue("systemd_keeper" if scoped else "keeper")
    kill_after(1.0)
    found = stubborn(set_up, keeper, proj, reaped)
    assert (keeper.scopes is not None) is scoped
    closed = actions.close(set_up, "stub", keeper=keeper)
    assert closed.was.status is TerminalStatus.OPEN
    assert closed.closing is not None
    assert (closed.closing.status, closed.closing.still_running) == ("closing", ())
    assert closed.closing.closed_at is not None
    assert keeper.sessions() == []
    assert found.pid is not None
    assert alive(found.pid)

    def named() -> TerminalState | None:
        now = closing_looked_at(set_up, keeper)
        return now if now is not None and now.still_running else None

    shown = eventually(named)
    assert shown is not None
    assert shown.still_running == ("python3",)
    assert shown.closed_at == closed.closing.closed_at
    killed = actions.close(set_up, "stub", force=True, keeper=keeper)
    assert (killed.was.status, killed.closing) == (TerminalStatus.CLOSING, None)
    assert stored(set_up) == {}
    pid = found.pid
    eventually(lambda: not alive(pid))


def test_closing_waits_for_a_program_that_ends_by_itself(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """`terminal close` waits up to `terminals.kill_after_seconds`; it ends within it."""
    found = stubborn(set_up, keeper, proj, reaped, seconds=2)
    assert found.pid is not None
    closed = actions.close(set_up, "stub", keeper=keeper, wait=20)
    assert closed.closing is None
    assert not alive(found.pid)  # it waited for it, as it ended after its session
    assert stored(set_up) == {}


def test_a_closing_one_goes_once_its_program_ends(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """As the Daemon finds, looking each second."""
    stubborn(set_up, keeper, proj, reaped, seconds=2)
    assert actions.close(set_up, "stub", keeper=keeper).closing is not None
    assert eventually(lambda: closing_looked_at(set_up, keeper) is None)
    assert not actions.observer.observe_closing(set_up, keeper)  # nothing to look at


def test_a_closing_one_shows_nothing(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    stubborn(set_up, keeper, proj, reaped)
    actions.close(set_up, "stub", keeper=keeper)
    with pytest.raises(HephaistosError, match="terminal stub is closing, and a program is still"):
        actions.attach(set_up, "stub", keeper=keeper)
    renamed = actions.rename(set_up, "stub", "old", keeper=keeper)  # its row alone
    assert (renamed.name, renamed.status) == ("old", TerminalStatus.CLOSING)
    with pytest.raises(
        HephaistosError,
        match="a closing terminal named old exists; run `hephaistos terminal kill old`",
    ):
        actions.create(set_up, proj, name="old", keeper=keeper)
    actions.close(set_up, "old", keeper=keeper, force=True)
    assert stored(set_up) == {}


def test_an_ended_one_closed_with_a_job_left_is_closing(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """A job its command left, e.g. by nohup, keeps it closing too, once closed by hephaistos."""
    # Its shell waits for nohup to ignore SIGHUP, which its end sends to its process group.
    script = "nohup sleep 600 >/dev/null 2>&1 & sleep 0.5; exit 1"
    created = actions.create(set_up, proj, name="job", command=["sh", "-c", script], keeper=keeper)
    eventually(lambda: keeper.session("job").ending)
    left = processes.with_variable("HEPHAISTOS_TERMINAL", str(created.id))
    reaped.extend(process.pid for process in left)
    assert [process.name for process in left] == ["sleep"]
    closed = actions.close(set_up, "job", keeper=keeper)
    assert closed.was.status is TerminalStatus.ENDED
    assert closed.closing is not None
    actions.close(set_up, "job", keeper=keeper, force=True)
    assert stored(set_up) == {}
    eventually(lambda: not alive(left[0].pid))


def test_a_session_killed_by_hand_with_programs_left_shows_them_at_once(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """hephaistos closed nothing: it is ended, its session gone, until nothing of it is left."""
    found = stubborn(set_up, keeper, proj, reaped)
    tmux(keeper, "kill-session", "-t", "stub")
    actions.observer.observe(set_up, keeper)
    ended = stored(set_up)["stub"]
    assert (ended.status, ended.lost_because, ended.still_running) == (
        TerminalStatus.ENDED,
        "closed",
        ("python3",),
    )
    assert found.pid is not None
    reaped.kill(found.pid)
    assert eventually(lambda: closing_looked_at(set_up, keeper) is None)


#: Starts a job that ignores SIGHUP, as `nohup` makes it, for a shell to leave running.
NOHUP_JOB = "nohup python3 -c 'import time; time.sleep(600)' >/dev/null 2>&1 &"


def nohup_job(
    paths: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped, then: str | None = None
) -> int:
    """A shell Terminal `sh` with a job started by `nohup`, then `then` typed, if given; its
    process.

    `then` is typed once the job runs python3: nohup ignores SIGHUP before it starts python3,
    so the end of the session no longer ends the job then.
    """
    created = actions.create(paths, proj, name="sh", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "sh")
    tmux(keeper, "send-keys", "-t", "=sh:", NOHUP_JOB, "Enter")

    def started() -> list[processes.Process]:
        return [
            found
            for found in processes.with_variable("HEPHAISTOS_TERMINAL", str(created.id))
            if found.name == "python3"
        ]

    job = eventually(started)
    reaped.extend(found.pid for found in job)
    if then is not None:
        tmux(keeper, "send-keys", "-t", "=sh:", then, "Enter")
    return job[0].pid


def test_a_shell_that_exits_leaving_a_job_shows_it_at_once(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """`exit` while a job of it ignores SIGHUP: ended, not closing, as hephaistos closed nothing;
    what is left shows at once, with no grace, and Kill ends it, then removes the row."""
    pid = nohup_job(set_up, keeper, proj, reaped, "exit")
    eventually(lambda: not keeper.sessions())
    actions.observer.observe(set_up, keeper)
    ended = stored(set_up)["sh"]
    assert (ended.status, ended.lost_because, ended.still_running) == (
        TerminalStatus.ENDED,
        "closed",
        ("python3",),
    )
    assert not ended.ending_known
    assert actions.observer.observe_closing(set_up, keeper)  # looked at each second
    killed = actions.close(set_up, "sh", keeper=keeper, force=True)
    assert (killed.was.status, killed.closing) == (TerminalStatus.ENDED, None)
    assert stored(set_up) == {}
    eventually(lambda: not alive(pid))


def test_closing_a_shell_with_a_job_left_is_closing(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """As hephaistos closed it: its job shows after `terminals.kill_after_seconds`, with Kill."""
    kill_after(1.0)
    pid = nohup_job(set_up, keeper, proj, reaped)
    closed = actions.close(set_up, "sh", keeper=keeper)
    assert closed.closing is not None
    assert (closed.closing.status, closed.closing.still_running) == ("closing", ())

    def named() -> TerminalState | None:
        actions.observer.observe_closing(set_up, keeper)
        now = stored(set_up).get("sh")
        return now if now is not None and now.still_running else None

    shown = eventually(named)
    assert shown is not None
    assert (shown.status, shown.still_running) == (TerminalStatus.CLOSING, ("python3",))
    assert alive(pid)
    actions.close(set_up, "sh", keeper=keeper, force=True)
    assert stored(set_up) == {}
    eventually(lambda: not alive(pid))


def test_a_close_refused_is_not_recorded(set_up: Paths, keeper: TmuxKeeper, proj: Path) -> None:
    """Refused as a program runs: should the session go otherwise, it closed by itself."""
    actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})
    prompted(keeper, "sh")
    tmux(keeper, "send-keys", "-t", "=sh:", "sleep 600", "Enter")
    observed_running(set_up, keeper, "sh", "sleep")
    with pytest.raises(actions.ProgramRunningError):
        actions.close(set_up, "sh", keeper=keeper, only_at_prompt=True)
    assert stored(set_up)["sh"].closed_at is None


def test_a_close_interrupted_is_not_recorded(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. by Ctrl+C before the session ended: should it go otherwise, it closed by itself."""
    actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})

    def interrupted(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(keeper, "kill", interrupted)
    with pytest.raises(KeyboardInterrupt):
        actions.close(set_up, "sh", keeper=keeper)
    assert stored(set_up)["sh"].closed_at is None


def test_a_close_ends_a_session_renamed_meanwhile(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By hand, after the close looked it up: it ends the session still, rather than take it for
    closed meanwhile and leave it running with the close recorded."""
    actions.create(set_up, proj, name="sh", environment={"SHELL": "/bin/sh"})
    kill = keeper.kill

    def renamed_first(session: Session, **options: bool) -> None:
        tmux(keeper, "rename-session", "-t", session.key, "renamed")
        kill(session, **options)

    monkeypatch.setattr(keeper, "kill", renamed_first)
    assert actions.close(set_up, "sh", keeper=keeper).closing is None
    assert keeper.sessions() == []
    assert stored(set_up) == {}


def test_the_server_counts_as_left_in_no_terminal(
    set_up: Paths, proj: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """A server started where `HEPHAISTOS_TERMINAL` is set, e.g. by `terminal create` in a
    Terminal, is of none: else it would keep that one closing."""
    del reaped
    inside = new_id()
    monkeypatch.setenv("HEPHAISTOS_TERMINAL", str(inside))
    keeper = TmuxKeeper.from_settings(set_up)
    actions.create(set_up, proj, name="api", keeper=keeper)
    assert processes.with_variable("HEPHAISTOS_TERMINAL", str(inside)) == []


def test_a_closing_one_names_programs_as_tmux_does(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """A script by its interpreter, as its `#!` line runs it, not by the 15 characters of its
    file the kernel keeps."""
    kill_after(0.0)
    script = proj / "a-very-long-training-script.py"
    script.write_text(f"#!/usr/bin/python3\n{STUBBORN.format(600)}\n")
    script.chmod(0o755)
    actions.create(set_up, proj, name="stub", command=[str(script)], keeper=keeper)
    found = observed_running(set_up, keeper, "stub", "python3")
    assert found.pid is not None
    reaped.append(found.pid)
    closed = actions.close(set_up, "stub", keeper=keeper, wait=0)
    assert closed.closing is not None
    shown = eventually(lambda: closing_looked_at(set_up, keeper))
    assert shown is not None
    assert shown.still_running == ("python3",)
    actions.close(set_up, "stub", keeper=keeper, force=True)


def test_a_kill_that_leaves_processes_fails(
    set_up: Paths,
    keeper: TmuxKeeper,
    proj: Path,
    reaped: Reaped,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E.g. a process of root in its scope: it says what is left, and stays closing."""
    stubborn(set_up, keeper, proj, reaped)
    assert actions.close(set_up, "stub", keeper=keeper).closing is not None

    with monkeypatch.context() as fault:
        fault.setattr(TmuxKeeper, "kill_leftovers", kill_nothing)
        with pytest.raises(
            actions.NotKilledError,
            match=r"^terminal stub is closing, and 'python3' is still running in it, which could"
            " not be killed$",
        ):
            actions.close(set_up, "stub", keeper=keeper, force=True)
        assert stored(set_up)["stub"].status is TerminalStatus.CLOSING
    actions.close(set_up, "stub", keeper=keeper, force=True)
    assert stored(set_up) == {}


def test_what_a_lost_one_left_shows_and_is_killed_keeping_it_lost(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """Its server killed in the same boot, a program that ignores SIGHUP runs on: the Terminal
    is lost, with that program left; Kill ends it, and it stays lost, to be restored."""
    found = stubborn(set_up, keeper, proj, reaped)
    assert found.pid is not None
    lose_all(keeper, set_up)
    lost = stored(set_up)["stub"]
    assert (lost.status, lost.lost_because) == (TerminalStatus.LOST, "server")
    assert lost.still_running == ("python3",)
    assert alive(found.pid)
    assert actions.observer.observe_closing(set_up, keeper)  # looked at each second
    assert stored(set_up)["stub"] == lost
    closed = actions.close(set_up, "stub", keeper=keeper, force=True)
    assert closed.closing is None
    assert not alive(found.pid)
    assert closed.lost == stored(set_up)["stub"]
    assert closed.lost is not None
    assert (closed.lost.status, closed.lost.still_running) == (TerminalStatus.LOST, ())
    restored = actions.restore(set_up, "stub", keeper=keeper)  # refused while it was left
    assert restored.status is TerminalStatus.OPEN


def test_killing_a_lost_one_that_left_nothing_keeps_it_lost(
    set_up: Paths, keeper: TmuxKeeper, proj: Path
) -> None:
    actions.create(set_up, proj, name="sh", keeper=keeper)
    lose_all(keeper, set_up)
    lost = stored(set_up)["sh"]
    closed = actions.close(set_up, "sh", keeper=keeper, force=True)
    assert closed.lost == lost
    assert stored(set_up) == {"sh": lost}
    assert actions.close(set_up, "sh", keeper=keeper).lost is None  # closing removes it
    assert stored(set_up) == {}


def test_what_a_lost_one_left_that_cannot_be_killed_keeps_it_lost(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    found = stubborn(set_up, keeper, proj, reaped)
    assert found.pid is not None
    lose_all(keeper, set_up)
    with pytest.MonkeyPatch.context() as unkillable:  # e.g. a process of root
        unkillable.setattr(TmuxKeeper, "kill_leftovers", kill_nothing)
        with pytest.raises(
            actions.NotKilledError,
            match=r"^terminal stub is lost, and 'python3' is still running in it, which could not",
        ):
            actions.close(set_up, "stub", keeper=keeper, force=True)
    lost = stored(set_up)["stub"]
    assert (lost.status, lost.still_running) == (TerminalStatus.LOST, ("python3",))
    assert alive(found.pid)


@pytest.mark.parametrize("scoped", [False, True], ids=["by its variable", "by its scope"])
def test_killing_what_a_lost_one_left_spares_it_once_restored_meanwhile(
    set_up: Paths,
    request: pytest.FixtureRequest,
    proj: Path,
    reaped: Reaped,
    scoped: bool,  # noqa: FBT001
) -> None:
    """By another client, between two looks of the Kill, once what was left ended: its new shell
    has the same ID, and the same scope, but is not what was left."""
    keeper: TmuxKeeper = request.getfixturevalue("systemd_keeper" if scoped else "keeper")
    found = stubborn(set_up, keeper, proj, reaped)
    assert found.scoped is scoped
    assert found.pid is not None
    old = found.pid
    lose_all(keeper, set_up)
    kill = keeper.kill_leftovers
    restored: list[TerminalState] = []

    def restored_after(terminal_id: uuid.UUID, *, scoped: bool) -> bool:
        killed = kill(terminal_id, scoped=scoped)
        if not restored:
            eventually(lambda: not alive(old))
            shell = {"SHELL": "/bin/sh"}
            restored.append(actions.restore(set_up, "stub", keeper=keeper, environment=shell))
        return killed

    with pytest.MonkeyPatch.context() as restoring:
        restoring.setattr(keeper, "kill_leftovers", restored_after)
        actions.close(set_up, "stub", keeper=keeper, force=True, wait=10)
    assert restored[0].status is TerminalStatus.OPEN
    [session] = keeper.sessions()
    assert session.pid is not None
    assert alive(session.pid)
    assert stored(set_up)["stub"].status is TerminalStatus.OPEN


@pytest.mark.parametrize("scoped", [False, True], ids=["by its variable", "by its scope"])
def test_restoring_a_lost_one_with_a_program_left_is_refused(
    set_up: Paths,
    request: pytest.FixtureRequest,
    proj: Path,
    reaped: Reaped,
    scoped: bool,  # noqa: FBT001
) -> None:
    """While a program that ignored SIGHUP as its server ended runs on: with systemd, a second
    scope of the same name is refused, so the new shell would end at once; the row stays lost."""
    keeper: TmuxKeeper = request.getfixturevalue("systemd_keeper" if scoped else "keeper")
    found = stubborn(set_up, keeper, proj, reaped)
    assert found.scoped is scoped
    lose_all(keeper, set_up)
    lost = stored(set_up)["stub"]
    refused = "^'python3' is still running in terminal stub; kill it first, or open a new terminal$"
    with pytest.raises(actions.StillRunningError, match=refused):
        actions.restore(set_up, "stub", keeper=keeper)
    with pytest.raises(actions.StillRunningError, match=refused):
        actions.attach(set_up, "stub", keeper=keeper)
    assert stored(set_up)["stub"] == lost
    assert keeper.sessions() == []
    assert found.pid is not None
    reaped.kill(found.pid)
    pid = found.pid
    eventually(lambda: not alive(pid))
    restored = actions.restore(set_up, "stub", keeper=keeper, environment={"SHELL": "/bin/sh"})
    assert restored.status is TerminalStatus.OPEN


def test_closing_a_lost_one_with_a_program_left_keeps_it_closing(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """As one whose session closed when it was found lost: nothing is forgotten while it runs;
    its programs show once `terminals.kill_after_seconds` passed since."""
    kill_after(0)
    found = stubborn(set_up, keeper, proj, reaped)
    lose_all(keeper, set_up)
    noticed = stored(set_up)["stub"].noticed_at
    closed = actions.close(set_up, "stub", keeper=keeper)
    assert closed.was.status is TerminalStatus.LOST
    assert closed.closing is not None
    closing = closed.closing
    assert (closing.status, closing.closed_at, closing.noticed_at) == ("closing", noticed, None)
    assert (closing.lost_because, closing.still_running) == (None, ("python3",))
    actions.close(set_up, "stub", keeper=keeper, force=True)
    assert stored(set_up) == {}
    assert found.pid is not None
    assert not alive(found.pid)


def test_a_lost_one_keeps_its_row_once_nothing_of_it_is_left(
    set_up: Paths, keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """Once the program left ends, the Daemon stops looking at it; it stays lost, to restore."""
    pid = stubborn(set_up, keeper, proj, reaped).pid
    assert pid is not None
    lose_all(keeper, set_up)
    reaped.kill(pid)
    eventually(lambda: not alive(pid))
    assert not actions.observer.observe_closing(set_up, keeper)
    lost = stored(set_up)["stub"]
    assert (lost.status, lost.still_running) == (TerminalStatus.LOST, ())
    assert not actions.observer.observe_closing(set_up, keeper)


#: A script for a pane: what `Keeper.leftovers` finds of its own Terminal, written to the file `$1`;
#: `$2` says whether by its scope. The Keeper runs no tmux for it.
LEFTOVERS_OF_ITSELF = """
import os, sys, time, uuid
from pathlib import Path
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import scopes

scoped = sys.argv[2] == "scoped"
keeper = TmuxKeeper(
    binary="tmux",
    socket="unused",
    config_file=Path("/nonexistent"),
    history=0,
    detect_scopes=scopes.detect if scoped else lambda: None,
)
leftovers = keeper.leftovers(uuid.UUID(os.environ["HEPHAISTOS_TERMINAL"]), scoped=scoped)
Path(sys.argv[1] + ".new").write_text(" ".join(leftovers) or "-")
os.replace(sys.argv[1] + ".new", sys.argv[1])
time.sleep(600)  # until its server ends
"""


@pytest.mark.parametrize("scoped", [False, True], ids=["by its variable", "by its scope"])
def test_the_process_asking_is_left_of_no_terminal(
    set_up: Paths,
    request: pytest.FixtureRequest,
    proj: Path,
    scoped: bool,  # noqa: FBT001
) -> None:
    """Not even of the one it runs in: e.g. the CLI closing the Terminal it runs in."""
    keeper: TmuxKeeper = request.getfixturevalue("systemd_keeper" if scoped else "keeper")
    said = proj / "left"
    command = [sys.executable, "-c", LEFTOVERS_OF_ITSELF, str(said), "scoped" if scoped else "-"]
    created = actions.create(set_up, proj, name="asks", command=command, keeper=keeper)
    if scoped:
        unit = f"{terminal_unit(keeper.socket, created.id)}.scope"
        assert scope_of(keeper.session("asks").pid) == unit
    assert eventually(said.exists)
    assert said.read_text() == "-"


def test_one_started_in_another_scope_from_inside_is_left_of_none(
    set_up: Paths, systemd_keeper: TmuxKeeper, proj: Path, reaped: Reaped
) -> None:
    """Its scope gone, nothing is left of a Terminal that ran in one, though a process that
    went into another scope, by `systemd-run --scope`, keeps its environment."""
    keeper = systemd_keeper
    started = proj / "started"
    script = (
        f"systemd-run --user --scope --quiet --collect -- nohup sleep 600 >/dev/null 2>&1 &"
        f" echo $! > {started}.new && mv {started}.new {started}; exec sleep 600"
    )
    actions.create(set_up, proj, name="out", command=["sh", "-c", script], keeper=keeper)
    eventually(started.exists)
    pid = int(started.read_text())
    reaped.append(pid)
    found = eventually(lambda: moved_scope_of(keeper, pid))
    assert found is not None
    assert found.startswith("run-")
    observed = observed_running(set_up, keeper, "out", "sleep")
    assert observed.scoped
    assert observed.pid is not None
    reaped.append(observed.pid)
    with_variable = processes.with_variable("HEPHAISTOS_TERMINAL", str(observed.id))
    assert pid in [process.pid for process in with_variable]  # its environment says so
    closed = actions.close(set_up, "out", keeper=keeper)
    assert closed.closing is None
    assert stored(set_up) == {}
    assert alive(pid)
    assert keeper.scopes is not None
    manager = keeper.scopes
    unit = f"{terminal_unit(keeper.socket, observed.id)}.scope"
    assert eventually(lambda: manager.cgroup(unit) is None)  # collected
    assert keeper.leftovers(observed.id, scoped=True) == []
    assert keeper.leftovers(observed.id, scoped=False) == ["sleep"]  # by its variable


def test_one_whose_remains_cannot_be_told_keeps_its_row_and_the_others_go_on(
    set_up: Paths,
    keeper: TmuxKeeper,
    proj: Path,
    reaped: Reaped,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E.g. as systemd does not answer about its scope: what is left of it is unknown, not none,
    so it stays closing as it was, and the others are observed, and looked at while they close."""
    kill_after(0)
    command = ["python3", "-c", STUBBORN.format(600)]
    pids: dict[str, int] = {}
    for name in ("stub", "other"):
        actions.create(set_up, proj, name=name, command=command, keeper=keeper)
        pid = observed_running(set_up, keeper, name, "python3").pid
        assert pid is not None
        reaped.append(pid)
        pids[name] = pid
        assert actions.close(set_up, name, keeper=keeper, wait=0).closing is not None
    before = stored(set_up)["stub"]
    leftovers = TmuxKeeper.leftovers

    def unanswered(self: TmuxKeeper, terminal_id: uuid.UUID, *, scoped: bool) -> list[str]:
        if terminal_id == before.id:
            raise LeftoversUnknownError(str(terminal_id), "systemctl failed", lasting=False)
        return leftovers(self, terminal_id, scoped=scoped)

    monkeypatch.setattr(TmuxKeeper, "leftovers", unanswered)
    reaped.kill(pids["other"])
    eventually(lambda: not alive(pids["other"]))
    unknown = "cannot tell what is left of terminal stub, as systemctl failed"
    # The caller looks again, with a new Keeper.
    with pytest.raises(LeftoversUnknownError, match=f"^{unknown}$"):
        actions.observer.observe_closing(set_up, keeper)
    assert stored(set_up) == {"stub": before}  # the other closed
    actions.create(set_up, proj, name="web", keeper=keeper, environment={"SHELL": "/bin/sh"})
    result = actions.observer.observe(set_up, keeper)
    assert (result.changes is not None, result.error) == (True, None)
    assert result.problems == (unknown,)
    assert stored(set_up)["stub"] == before
    assert stored(set_up)["web"].status is TerminalStatus.OPEN


def moved_scope_of(keeper: TmuxKeeper, pid: int) -> str | None:
    """The scope a process runs in, once systemd moved it out of that of its Terminal."""
    unit = scope_of(pid)
    ours = unit is not None and fnmatch.fnmatchcase(unit, terminal_scopes(keeper.socket))
    return unit if unit is not None and not ours else None


def test_a_scope_systemd_does_not_answer_about_keeps_its_terminal(
    set_up: Paths,
    systemd_keeper: TmuxKeeper,
    proj: Path,
    reaped: Reaped,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process in its scope that removed `HEPHAISTOS_TERMINAL`: while systemd does not answer,
    what is left is unknown, not none, so the Terminal stays closing; then it is found."""
    keeper = systemd_keeper
    command = ["env", "-u", "HEPHAISTOS_TERMINAL", "python3", "-c", STUBBORN.format(600)]
    actions.create(set_up, proj, name="stub", command=command, keeper=keeper)
    found = observed_running(set_up, keeper, "stub", "python3")
    assert found.scoped
    assert found.pid is not None
    reaped.append(found.pid)
    assert actions.close(set_up, "stub", keeper=keeper, wait=0).closing is not None
    assert processes.with_variable("HEPHAISTOS_TERMINAL", str(found.id)) == []  # hidden there

    def unanswered(_: object, unit: str) -> None:
        raise scopes.UnansweredError(unit)

    with monkeypatch.context() as fault:
        fault.setattr(scopes.Scopes, "cgroup", unanswered)
        before = stored(set_up)["stub"]
        assert before.status is TerminalStatus.CLOSING
        result = actions.observer.observe(set_up, keeper)
        assert result.error is None
        [problem] = result.problems
        assert problem.startswith("cannot tell what is left of terminal stub, as")
        failed = "cannot tell what is left of terminal stub, as systemctl failed"
        with pytest.raises(KeeperError, match=f"^{failed}$"):
            actions.observer.observe_closing(set_up, keeper)
        assert stored(set_up)["stub"] == before

    kill_after(0)
    assert actions.observer.observe_closing(set_up, keeper)
    assert stored(set_up)["stub"].still_running == ("python3",)
    actions.close(set_up, "stub", keeper=keeper, force=True)
    assert stored(set_up) == {}
    assert not alive(found.pid)
