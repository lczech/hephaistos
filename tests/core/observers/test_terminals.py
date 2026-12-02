import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hephaistos.core.db import raw
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.db.tables import Table
from hephaistos.core.observers import terminals as observer
from hephaistos.core.state.terminals import GoneBecause, TerminalStatus
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import KeeperError, Session
from hephaistos.core.terminals.tmux import ID_OPTION, TmuxKeeper
from hephaistos.core.utils import scopes
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.scopes import UserManager
from hephaistos.daemon.watcher import worker
from support import Gate, Reaped, Spawn, eventually, executable, keeper_like, stored, tmux

pytestmark = pytest.mark.tmux


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    """A stand-in for the boot ID file, so that tests can reboot."""
    path = tmp_path / "boot_id"
    path.write_text("boot-1\n", encoding="utf-8")
    return path


def by_hand(keeper: TmuxKeeper, name: str, directory: Path) -> None:
    tmux(keeper, "new-session", "-d", "-s", name, "-c", str(directory))


def observe(paths: Paths, keeper: TmuxKeeper, boot: Path) -> observer.Result:
    return observer.observe(paths, keeper, boot_file=boot)


def tmux_ids(keeper: TmuxKeeper) -> dict[str, uuid.UUID | None]:
    return {session.name: session.terminal_id for session in keeper.sessions()}


def test_sessions_made_by_hand_are_adopted(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    by_hand(keeper, "mine", tmp_path)
    result = observe(machine, keeper, boot)
    assert result.changes is not None
    assert (result.changes.open, result.changes.added) == (1, 1)
    state = stored(machine)["mine"]
    assert (state.status, state.directory, state.boot_id) == ("open", tmp_path, "boot-1")
    assert tmux_ids(keeper) == {"mine": state.id}


def test_created_then_ended(machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
    observe(machine, keeper, boot)
    assert stored(machine)["api"].id == created.terminal_id
    keeper.kill(keeper.session("api"))
    result = observe(machine, keeper, boot)
    assert result.changes is not None
    assert result.changes.closed == 1
    assert list(stored(machine)) == ["web"]


def test_one_that_cannot_be_read_keeps_its_row(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, gate: Gate
) -> None:
    odd = tmp_path / "x\t\x1f\ty"  # the separator of our listing, exactly
    odd.mkdir()
    script = f'read _ < {gate.quoted}; cd "$1" && exec sleep 600'  # listed first, as created
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sh", "-c", script, "sh", str(odd)], {})
    observe(machine, keeper, boot)
    gate.open()
    eventually(lambda: not keeper.sessions())  # listed, but no longer read
    assert keeper.listing().unreadable
    result = observe(machine, keeper, boot)
    assert result.changes is not None
    assert result.changes.closed == 0
    assert stored(machine)["api"].status is TerminalStatus.OPEN
    assert result.problems == (
        "terminal api not observed: cannot parse how tmux lists its session",
    )


def test_one_whose_directory_cannot_be_looked_at_keeps_its_row(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, gate: Gate
) -> None:
    """Its current directory, as tmux prints it, holds what may be an escape, `\\b`, but its
    parent cannot be searched, so whether that path exists cannot be told: the others go on."""
    locked = tmp_path / "locked"
    odd = locked / "a\\b"
    odd.mkdir(parents=True)
    script = f'read _ < {gate.quoted}; cd "$1" && exec sleep 600'  # listed first, as created
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sh", "-c", script, "sh", str(odd)], {})
    observe(machine, keeper, boot)
    before = stored(machine)["api"]
    gate.open()
    eventually(lambda: keeper.session("api").current_directory == odd)
    locked.chmod(0)
    try:
        keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
        result = observe(machine, keeper, boot)
    finally:
        locked.chmod(0o700)
    assert result.changes is not None
    assert result.changes.closed == 0
    assert stored(machine)["api"] == before
    assert stored(machine)["web"].status is TerminalStatus.OPEN
    said = "terminal api not observed: cannot parse its directory from the tmux output"
    assert result.problems == (f"{said}: Permission denied",)


def test_one_in_a_directory_not_utf8_keeps_its_row(  # noqa: PLR0913, PLR0917 - fixtures
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, raw: str, gate: Gate
) -> None:
    """Its directory is restored as it is stored: never with its bytes replaced, which may name
    another, here `raw-�`."""
    odd = tmp_path / raw
    odd.mkdir()
    (tmp_path / "raw-\ufffd").mkdir()
    script = f'read _ < {gate.quoted}; cd "$1" && exec sleep 600'
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sh", "-c", script, "sh", str(odd)], {})
    observe(machine, keeper, boot)
    before = stored(machine)["api"]
    gate.open()
    eventually(lambda: "api" not in {session.name for session in keeper.sessions()})
    keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
    result = observe(machine, keeper, boot)
    assert stored(machine)["api"] == before
    assert stored(machine)["web"].status is TerminalStatus.OPEN
    assert result.problems == (
        f"terminal api not observed: its current directory {tmp_path}/raw-\\xff is not UTF-8",
    )
    assert actions.restored_in(before) == (tmp_path, "")


def test_one_that_cannot_be_adopted_leaves_the_others_observed(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
        result = observe(machine, keeper, boot)
        assert result.changes is not None
        assert result.error is None
        assert result.problems == ("session mine not adopted: tmux if-shell failed: no luck",)
        assert list(stored(machine)) == ["yours"]
    assert observe(machine, keeper, boot).problems == ()
    assert list(stored(machine)) == ["mine", "yours"]


@pytest.mark.parametrize("how", ["closed by hand", "with its server"])
def test_an_open_one_in_a_scope_stays_open_until_systemd_answers(  # noqa: PLR0913, PLR0917 - fixtures
    machine: Paths,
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
    observe(machine, keeper, boot)
    with write_session(machine) as session:
        session.conn.execute("UPDATE state_terminals SET scoped = 1")
    before = stored(machine)["api"]
    # What is left in its scope; not a child of this process, which asks, and never counts.
    started = "sleep 600 >/dev/null 2>&1 & echo $!"
    left = int(subprocess.run(["sh", "-c", started], capture_output=True, check=True).stdout)
    reaped.append(left)
    if how == "closed by hand":
        tmux(keeper, "kill-session", "-t", "=api")
    else:
        tmux(keeper, "kill-server")
    result = observe(machine, keeper_like(keeper), boot)
    assert (result.changes is not None, result.error) == (True, None)
    unknown = "cannot list the processes left in terminal api: systemctl --user cannot connect"
    assert result.problems == (f"{unknown} to the user manager",)
    assert stored(machine)["api"] == before
    # The manager answers: the scope holds the process left.
    cgroups = tmp_path / "cgroups"
    (cgroups / "scope").mkdir(parents=True)
    (cgroups / "scope" / "cgroup.procs").write_text(f"{left}\n", encoding="utf-8")
    monkeypatch.setattr(scopes, "CGROUPS", cgroups)
    systemctl = tmp_path / "systemctl"
    executable(systemctl, "#!/bin/sh\necho /scope\n")  # the ControlGroup of any unit
    manager = UserManager("systemd-run", {}, str(systemctl))
    assert (
        observe(machine, keeper_like(keeper, detect_user_manager=lambda: manager), boot).problems
        == ()
    )
    found = stored(machine)["api"]
    if how == "closed by hand":
        assert (found.status, found.gone_because) == (TerminalStatus.ENDED, GoneBecause.CLOSED)
    else:
        assert (found.status, found.gone_because) == (TerminalStatus.LOST, GoneBecause.SERVER)
    assert found.still_running == ("sleep",)


def test_lost_when_the_server_dies(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(machine, keeper, boot)
    tmux(keeper, "kill-server")
    observe(machine, keeper, boot)
    assert stored(machine)["api"].status is TerminalStatus.LOST


def test_lost_after_a_reboot(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    keeper.create(uuid.uuid4(), "web", tmp_path, None, {})
    observe(machine, keeper, boot)
    keeper.kill(keeper.session("api"))  # as if its server came back after the reboot, without it
    boot.write_text("boot-2\n", encoding="utf-8")
    observe(machine, keeper, boot)
    assert {name: state.status for name, state in stored(machine).items()} == {
        "api": "lost",
        "web": "open",
    }
    assert stored(machine)["web"].boot_id == "boot-2"


def test_one_made_by_hand_brings_a_lost_one_back(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(machine, keeper, boot)
    tmux(keeper, "kill-server")
    observe(machine, keeper, boot)
    by_hand(keeper, "api", tmp_path)
    observe(machine, keeper, boot)
    state = stored(machine)["api"]
    assert (state.id, state.status) == (created.terminal_id, "open")
    assert tmux_ids(keeper) == {"api": created.terminal_id}


def test_a_copied_id_is_replaced(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(machine, keeper, boot)
    by_hand(keeper, "copy", tmp_path)
    tmux(keeper, "set-option", "-t", "=copy:", ID_OPTION, str(created.terminal_id))
    observe(machine, keeper, boot)
    ids = tmux_ids(keeper)
    assert ids["api"] == created.terminal_id
    assert ids["copy"] not in (None, created.terminal_id)
    assert {name: state.id for name, state in stored(machine).items()} == ids


def test_odd_names_by_hand(machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    for name in ("x y", "ünï-😀", "-lead"):
        by_hand(keeper, name, tmp_path)
    observe(machine, keeper, boot)
    assert sorted(stored(machine)) == sorted(["x y", "ünï-😀", "-lead"])


def test_observers_at_once_adopt_once(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path, spawned: Spawn
) -> None:
    for name in ("a", "b", "c"):
        by_hand(keeper, name, tmp_path)

    def once(_: int) -> observer.Result:
        return observe(machine, keeper, boot)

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
    observe(machine, keeper, boot)
    ids = tmux_ids(keeper)
    assert len(set(ids.values())) == 5
    assert {name: state.id for name, state in stored(machine).items()} == ids


def test_without_tmux(machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    missing = keeper_like(keeper, binary=str(tmp_path / "no-tmux"), history_limit=10)
    assert observe(machine, missing, boot) == observer.Result(None)  # no Terminals: no news
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    observe(machine, keeper, boot)
    before = stored(machine)
    result = observe(machine, missing, boot)
    assert result.changes is None
    assert result.error is not None
    assert "tmux is not installed" in result.error
    assert stored(machine) == before


def test_the_boot_id(tmp_path: Path) -> None:
    assert observer.boot_id(tmp_path / "missing") == observer.UNKNOWN_BOOT
    if observer.BOOT_ID.exists():
        assert observer.boot_id() == observer.BOOT_ID.read_text(encoding="utf-8").strip()


def test_the_watchers_pass(machine: Paths, keeper: TmuxKeeper, tmp_path: Path) -> None:
    by_hand(keeper, "mine", tmp_path)
    done = worker.observed(machine)
    assert isinstance(done, worker.Done)
    assert done.terminals == 1
    assert list(stored(machine)) == ["mine"]


def test_raw_listing(machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path) -> None:
    keeper.create(uuid.uuid4(), "api", tmp_path, ["sleep", "60"], {})
    observe(machine, keeper, boot)
    with read_session(machine) as session:
        listed = raw.rows(session, Table.STATE_TERMINALS.value)
    [values] = listed.values
    row = dict(zip(listed.columns, values, strict=True))
    types = dict(zip(listed.columns, listed.types, strict=True))
    assert (row["name"], row["status"], row["directory"]) == ("api", "open", str(tmp_path))
    assert row["command"] is None  # only creating through the Core knows it
    assert isinstance(row["id"], uuid.UUID)
    assert (types["id"], types["started_at"], types["observed_at"]) == ("id", "time", "clock")


def test_ended_ones_after_a_reboot(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    """They stay ended, with how, and say that their screen went, and why; open ones are lost."""
    keeper.create(uuid.uuid4(), "build", tmp_path, ["sh", "-c", "exit 4"], {})
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    eventually(lambda: keeper.session("build").ending)
    observe(machine, keeper, boot)
    tmux(keeper, "kill-server")  # as a reboot does
    boot.write_text("boot-2\n", encoding="utf-8")
    result = observe(machine, keeper, boot)
    assert result.changes is not None
    assert (result.changes.lost, result.changes.closed) == (2, 0)
    build, api = stored(machine)["build"], stored(machine)["api"]
    assert (build.status, build.exit_status, build.gone_because) == ("ended", 4, "reboot")
    assert (api.status, api.gone_because) == ("lost", "reboot")
    assert build.boot_id == "boot-1"  # the boot it ran in


def test_one_made_by_hand_takes_the_id_of_an_ended_one_whose_session_went(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    created = keeper.create(uuid.uuid4(), "build", tmp_path, ["sh", "-c", "exit 4"], {})
    eventually(lambda: keeper.session("build").ending)
    observe(machine, keeper, boot)
    tmux(keeper, "kill-server")
    observe(machine, keeper, boot)
    by_hand(keeper, "build", tmp_path)
    observe(machine, keeper, boot)
    state = stored(machine)["build"]
    assert (state.id, state.status, state.exit_status, state.noticed_at) == (
        created.terminal_id,
        "open",
        None,
        None,
    )


def test_only_running_ones_count_as_open(
    machine: Paths, keeper: TmuxKeeper, boot: Path, tmp_path: Path
) -> None:
    keeper.create(uuid.uuid4(), "build", tmp_path, ["true"], {})
    keeper.create(uuid.uuid4(), "api", tmp_path, None, {})
    eventually(lambda: keeper.session("build").ending)
    result = observe(machine, keeper, boot)
    assert result.changes is not None
    assert (result.changes.open, result.changes.ended) == (1, 1)
