import subprocess
import sys
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hephaistos.core.db import raw
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.db.tables import Table
from hephaistos.core.observers import terminals as observer
from hephaistos.core.registry import machines
from hephaistos.core.state import terminals
from hephaistos.core.state.terminals import LostBecause, TerminalStatus
from hephaistos.core.terminals.keeper import KeeperError, Session
from hephaistos.core.terminals.tmux import ID_OPTION, TmuxKeeper
from hephaistos.core.utils import scopes
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.scopes import Scopes
from hephaistos.daemon.watcher import worker
from support import Reaped, Spawn, eventually

pytestmark = pytest.mark.tmux


@pytest.fixture
def set_up(paths: Paths) -> Paths:
    machines.set_up(paths, "laptop")
    return paths


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    """A stand-in for the boot ID file, so that tests can reboot."""
    path = tmp_path / "boot_id"
    path.write_text("boot-1\n")
    return path


def tmux(keeper: TmuxKeeper, *args: str) -> str:
    """Runs tmux on the socket of the Keeper as a user would; returns its output."""
    command = [keeper.binary, "-L", keeper.socket, "-f", "/dev/null", *args]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"tmux {args[0]} failed: {result.stderr}"
    return result.stdout


def by_hand(keeper: TmuxKeeper, name: str, directory: Path) -> None:
    tmux(keeper, "new-session", "-d", "-s", name, "-c", str(directory))


def observe(paths: Paths, keeper: TmuxKeeper, boot: Path) -> observer.Result:
    return observer.observe(paths, keeper, boot_file=boot)


def stored(paths: Paths) -> dict[str, terminals.TerminalState]:
    with read_session(paths) as session:
        return {state.name: state for state in terminals.on_this_machine(session)}


def tmux_ids(keeper: TmuxKeeper) -> dict[str, uuid.UUID | None]:
    return {session.name: session.terminal_id for session in keeper.sessions()}


def test_sessions_made_by_hand_are_adopted(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    by_hand(keeper, "mine", tmp_path)
    result = observe(set_up, keeper, boot)
    assert result.changes is not None
    assert (result.changes.open, result.changes.added) == (1, 1)
    state = stored(set_up)["mine"]
    assert (state.status, state.directory, state.boot_id) == ("open", tmp_path, "boot-1")
    assert tmux_ids(keeper) == {"mine": state.id}


def test_created_then_ended(set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
    observe(set_up, keeper, boot)
    assert stored(set_up)["api"].id == created.terminal_id
    keeper.kill(keeper.session("api"))
    result = observe(set_up, keeper, boot)
    assert result.changes is not None
    assert result.changes.closed == 1
    assert list(stored(set_up)) == ["web"]


def test_one_that_cannot_be_read_keeps_its_row(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    odd = tmp_path / "x\t\x1f\ty"  # the separator of our listing, exactly
    odd.mkdir()
    script = 'sleep 1; cd "$1" && exec sleep 600'  # listed first, as created
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sh", "-c", script, "sh", str(odd)], {})
    observe(set_up, keeper, boot)
    eventually(lambda: not keeper.sessions())  # listed, but no longer read
    assert keeper.listing().unreadable
    result = observe(set_up, keeper, boot)
    assert result.changes is not None
    assert result.changes.closed == 0
    assert stored(set_up)["api"].status is TerminalStatus.OPEN
    assert result.problems == (
        "terminal api not observed: tmux lists its session in a form we cannot read",
    )


def test_one_whose_directory_cannot_be_looked_at_keeps_its_row(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    """Its current directory, as tmux prints it, holds what may be an escape, `\\b`, but its
    parent cannot be searched, so whether that path exists cannot be told: the others go on."""
    locked = tmp_path / "locked"
    odd = locked / "a\\b"
    odd.mkdir(parents=True)
    script = 'sleep 1; cd "$1" && exec sleep 600'  # listed first, as created
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sh", "-c", script, "sh", str(odd)], {})
    observe(set_up, keeper, boot)
    before = stored(set_up)["api"]
    eventually(lambda: keeper.session("api").current_directory == odd)
    locked.chmod(0)
    try:
        keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
        result = observe(set_up, keeper, boot)
    finally:
        locked.chmod(0o700)
    assert result.changes is not None
    assert result.changes.closed == 0
    assert stored(set_up)["api"] == before
    assert stored(set_up)["web"].status is TerminalStatus.OPEN
    said = "terminal api not observed: cannot tell its directory from what tmux prints"
    assert result.problems == (f"{said}: Permission denied",)


def test_one_that_cannot_be_adopted_leaves_the_others_observed(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. as tmux fails for it: it is adopted at the next observation, and says why not."""
    by_hand(keeper, "mine", tmp_path)
    by_hand(keeper, "yours", tmp_path)
    adopt = TmuxKeeper.adopt

    def failing(self: TmuxKeeper, session: Session, terminal_id: uuid.UUID) -> uuid.UUID | None:
        if session.name == "mine":
            raise KeeperError("tmux if-shell failed: no luck")
        return adopt(self, session, terminal_id)

    with monkeypatch.context() as fault:
        fault.setattr(TmuxKeeper, "adopt", failing)
        result = observe(set_up, keeper, boot)
        assert result.changes is not None
        assert result.error is None
        assert result.problems == ("session mine not adopted: tmux if-shell failed: no luck",)
        assert list(stored(set_up)) == ["yours"]
    assert observe(set_up, keeper, boot).problems == ()
    assert list(stored(set_up)) == ["mine", "yours"]


def keeper_asking(keeper: TmuxKeeper, detect: Callable[[], Scopes | None]) -> TmuxKeeper:
    """A Keeper on the socket of `keeper`, which finds the systemd user manager by `detect`."""
    return TmuxKeeper(
        binary=keeper.binary,
        socket=keeper.socket,
        config_file=keeper.config_file,
        history=keeper.history,
        detect_scopes=detect,
    )


@pytest.mark.parametrize("how", ["closed by hand", "with its server"])
def test_an_open_one_in_a_scope_stays_open_until_systemd_answers(  # noqa: PLR0913, PLR0917 - fixtures
    set_up: Paths,
    keeper: TmuxKeeper,
    boot: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reaped: Reaped,
    how: str,
) -> None:
    """Its session ended, but what is left of it is unknown while systemd does not answer about
    its scope, so its row stays as it was, open, never ended for want of an answer, saying why;
    once systemd answers, it ended, or is lost, with what is left of it."""
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(set_up, keeper, boot)
    with write_session(set_up) as session:
        session.conn.execute("UPDATE state_terminals SET scoped = 1")
    before = stored(set_up)["api"]
    # What is left in its scope; not a child of this process, which asks, and never counts.
    started = "sleep 600 >/dev/null 2>&1 & echo $!"
    left = int(subprocess.run(["sh", "-c", started], capture_output=True, check=True).stdout)
    reaped.append(left)
    if how == "closed by hand":
        tmux(keeper, "kill-session", "-t", "=api")
    else:
        tmux(keeper, "kill-server")
    result = observe(set_up, keeper_asking(keeper, lambda: None), boot)
    assert (result.changes is not None, result.error) == (True, None)
    unknown = "cannot tell what is left of terminal api, as the systemd user manager does not"
    assert result.problems == (f"{unknown} answer here",)
    assert stored(set_up)["api"] == before
    # The manager answers: the scope holds the process left.
    cgroups = tmp_path / "cgroups"
    (cgroups / "scope").mkdir(parents=True)
    (cgroups / "scope" / "cgroup.procs").write_text(f"{left}\n")
    monkeypatch.setattr(scopes, "CGROUPS", cgroups)
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("#!/bin/sh\necho /scope\n")  # the ControlGroup of any unit
    systemctl.chmod(0o755)
    manager = Scopes("systemd-run", {}, str(systemctl))
    assert observe(set_up, keeper_asking(keeper, lambda: manager), boot).problems == ()
    found = stored(set_up)["api"]
    if how == "closed by hand":
        assert (found.status, found.lost_because) == (TerminalStatus.ENDED, LostBecause.CLOSED)
    else:
        assert (found.status, found.lost_because) == (TerminalStatus.LOST, LostBecause.SERVER)
    assert found.still_running == ("sleep",)


def test_lost_when_the_server_dies(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(set_up, keeper, boot)
    tmux(keeper, "kill-server")
    observe(set_up, keeper, boot)
    assert stored(set_up)["api"].status is TerminalStatus.LOST


def test_lost_after_a_reboot(set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
    observe(set_up, keeper, boot)
    keeper.kill(keeper.session("api"))  # as if its server came back after the reboot, without it
    boot.write_text("boot-2\n")
    observe(set_up, keeper, boot)
    assert {name: state.status for name, state in stored(set_up).items()} == {
        "api": "lost",
        "web": "open",
    }
    assert stored(set_up)["web"].boot_id == "boot-2"


def test_one_made_by_hand_brings_a_lost_one_back(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(set_up, keeper, boot)
    tmux(keeper, "kill-server")
    observe(set_up, keeper, boot)
    by_hand(keeper, "api", tmp_path)
    observe(set_up, keeper, boot)
    state = stored(set_up)["api"]
    assert (state.id, state.status) == (created.terminal_id, "open")
    assert tmux_ids(keeper) == {"api": created.terminal_id}


def test_a_copied_id_is_replaced(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(set_up, keeper, boot)
    by_hand(keeper, "copy", tmp_path)
    tmux(keeper, "set-option", "-t", "=copy:", ID_OPTION, str(created.terminal_id))
    observe(set_up, keeper, boot)
    ids = tmux_ids(keeper)
    assert ids["api"] == created.terminal_id
    assert ids["copy"] not in (None, created.terminal_id)
    assert {name: state.id for name, state in stored(set_up).items()} == ids


def test_odd_names_by_hand(set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    for name in ("x y", "ünï-😀", "-lead"):
        by_hand(keeper, name, tmp_path)
    observe(set_up, keeper, boot)
    assert sorted(stored(set_up)) == sorted(["x y", "ünï-😀", "-lead"])


def test_observers_at_once_adopt_once(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, spawned: Spawn
) -> None:
    for name in ("a", "b", "c"):
        by_hand(keeper, name, tmp_path)

    def once(_: int) -> observer.Result:
        return observe(set_up, keeper, boot)

    with ThreadPoolExecutor(5) as pool:
        list(pool.map(once, range(5)))
    script = (
        "from hephaistos.core.observers import terminals;"
        "from hephaistos.core.utils.paths import Paths;"
        "terminals.observe(Paths.from_environment())"
    )
    for name in ("d", "e"):
        by_hand(keeper, name, tmp_path)
    processes = [spawned([sys.executable, "-c", script]) for _ in range(4)]
    assert [process.wait(timeout=30) for process in processes] == [0] * 4
    observe(set_up, keeper, boot)
    ids = tmux_ids(keeper)
    assert len(set(ids.values())) == 5
    assert {name: state.id for name, state in stored(set_up).items()} == ids


def test_without_tmux(set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    missing = TmuxKeeper(
        binary=str(tmp_path / "no-tmux"),
        socket=keeper.socket,
        config_file=keeper.config_file,
        history=10,
        detect_scopes=lambda: None,
    )
    assert observe(set_up, missing, boot) == observer.Result(None)  # no Terminals: no news
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(set_up, keeper, boot)
    before = stored(set_up)
    result = observe(set_up, missing, boot)
    assert result.changes is None
    assert result.error is not None
    assert "tmux is not installed" in result.error
    assert stored(set_up) == before


def test_the_boot_id(tmp_path: Path) -> None:
    assert observer.boot_id(tmp_path / "missing") == observer.UNKNOWN_BOOT
    if observer.BOOT_ID.exists():
        assert observer.boot_id() == observer.BOOT_ID.read_text().strip()


def test_the_watchers_pass(set_up: Paths, keeper: TmuxKeeper, tmp_path: Path) -> None:
    by_hand(keeper, "mine", tmp_path)
    done = worker.observed(set_up)
    assert isinstance(done, worker.Done)
    assert done.terminals == 1
    assert list(stored(set_up)) == ["mine"]


def test_raw_listing(set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sleep", "60"], {})
    observe(set_up, keeper, boot)
    with read_session(set_up) as session:
        listed = raw.rows(session, Table.STATE_TERMINALS.value)
    [values] = listed.values
    row = dict(zip(listed.columns, values, strict=True))
    types = dict(zip(listed.columns, listed.types, strict=True))
    assert (row["name"], row["status"], row["directory"]) == ("api", "open", str(tmp_path))
    assert row["command"] is None  # only creating through the Core knows it
    assert isinstance(row["id"], uuid.UUID)
    assert (types["id"], types["started_at"], types["observed_at"]) == ("id", "time", "clock")


def test_ended_ones_after_a_reboot(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    """They stay ended, with how, and say that their screen went, and why; open ones are lost."""
    keeper.create(uuid.uuid4(), "build", tmp_path, ["sh", "-c", "exit 4"], {})
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    eventually(lambda: keeper.session("build").ending)
    observe(set_up, keeper, boot)
    tmux(keeper, "kill-server")  # as a reboot does
    boot.write_text("boot-2\n")
    result = observe(set_up, keeper, boot)
    assert result.changes is not None
    assert (result.changes.lost, result.changes.closed) == (2, 0)
    build, api = stored(set_up)["build"], stored(set_up)["api"]
    assert (build.status, build.exit_status, build.lost_because) == ("ended", 4, "reboot")
    assert (api.status, api.lost_because) == ("lost", "reboot")
    assert build.boot_id == "boot-1"  # the boot it ran in


def test_one_made_by_hand_takes_the_id_of_an_ended_one_whose_session_went(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "build", tmp_path, ["sh", "-c", "exit 4"], {})
    eventually(lambda: keeper.session("build").ending)
    observe(set_up, keeper, boot)
    tmux(keeper, "kill-server")
    observe(set_up, keeper, boot)
    by_hand(keeper, "build", tmp_path)
    observe(set_up, keeper, boot)
    state = stored(set_up)["build"]
    assert (state.id, state.status, state.exit_status, state.noticed_at) == (
        created.terminal_id,
        "open",
        None,
        None,
    )


def test_only_running_ones_count_as_open(
    set_up: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    keeper.create(uuid.uuid4(), "build", tmp_path, ["true"], {})
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    eventually(lambda: keeper.session("build").ending)
    result = observe(set_up, keeper, boot)
    assert result.changes is not None
    assert (result.changes.open, result.changes.ended) == (1, 1)
