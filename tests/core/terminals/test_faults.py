"""What goes wrong around Terminals: tmux stuck or gone midway, the database busy, systemd stuck."""

import logging
import os
import signal
import sqlite3
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from hephaistos.core.db import sessions
from hephaistos.core.observers import terminals as observer
from hephaistos.core.state.terminals import TerminalStatus
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import scopes
from hephaistos.core.utils.errors import DatabaseBusyError, HephaistosError
from hephaistos.core.utils.paths import Paths
from support import held, keeper_like, shell_script, stored

pytestmark = pytest.mark.tmux


@pytest.fixture
def set_up(keeper: TmuxKeeper, machine: Paths) -> Paths:
    del keeper  # its server ended afterwards
    return machine


def script(tmp_path: Path, name: str, text: str) -> Path:
    (tmp_path / "bin").mkdir(exist_ok=True)
    return shell_script(tmp_path / "bin" / name, text)


@contextmanager
def paused(keeper: TmuxKeeper) -> Generator[None]:
    """The tmux server stopped, as if hung, then going on; held by a pidfd once found to be of
    this test, so that no signal reaches another process (`support.held`)."""
    command = [keeper.binary, "-L", keeper.socket, "display-message", "-p", "#{pid}"]
    server = int(subprocess.run(command, capture_output=True, encoding="utf-8", check=True).stdout)
    with held(server) as found:
        assert (
            Path(f"/proc/{server}/comm").read_text(encoding="utf-8").strip() == "tmux: server"
        )  # once held
        signal.pidfd_send_signal(found, signal.SIGSTOP)
        try:
            yield
        finally:
            signal.pidfd_send_signal(found, signal.SIGCONT)


def test_tmux_hung_during_a_pass(set_up: Paths, keeper: TmuxKeeper, tmp_path: Path) -> None:
    actions.create(set_up, tmp_path, name="api")
    before = stored(set_up)["api"]
    with paused(keeper):
        result = observer.observe(set_up, keeper_like(keeper, timeout=0.5))
    assert result == observer.Result(None, "tmux timed out after 0.5 s")
    assert stored(set_up)["api"] == before  # as last known, its age showing it
    assert observer.observe(set_up, keeper).changes is not None
    assert stored(set_up)["api"].status is TerminalStatus.OPEN


def test_the_server_ending_right_after_a_create(
    set_up: Paths, keeper: TmuxKeeper, tmp_path: Path
) -> None:
    real = keeper.binary
    ending = script(
        tmp_path,
        "tmux",
        f'"{real}" "$@"; status=$?\n'
        f'case " $* " in *" new-session "*) "{real}" -L {keeper.socket} kill-server ;; esac\n'
        "exit $status",
    )
    lost = (
        r"^terminal api was lost right after it started: the tmux server exited; create it again$"
    )
    with pytest.raises(HephaistosError, match=lost):
        actions.create(
            set_up,
            tmp_path,
            name="api",
            keeper=keeper_like(keeper, binary=str(ending), timeout=5.0),
        )
    assert stored(set_up) == {}  # never seen open


def test_the_database_busy_right_after_a_create(
    set_up: Paths, keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locker = sqlite3.connect(set_up.database, autocommit=True)
    create = keeper.create

    def create_then_lock(*args: object, **kwargs: object) -> object:
        created = create(*args, **kwargs)  # type: ignore[arg-type]
        locker.execute("BEGIN IMMEDIATE")  # another process writing for long
        return created

    with monkeypatch.context() as fault:
        fault.setattr(sessions, "BUSY_TIMEOUT_MS", 200)
        fault.setattr(keeper, "create", create_then_lock)
        with pytest.raises(DatabaseBusyError):
            actions.create(set_up, tmp_path, name="api", command=["sleep", "60"], keeper=keeper)
    locker.execute("ROLLBACK")
    locker.close()
    observer.observe(set_up, keeper)  # the next observation finds it
    assert stored(set_up)["api"].status is TerminalStatus.OPEN


def test_systemd_stuck_when_creating(
    set_up: Paths,
    keeper: TmuxKeeper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stuck = script(tmp_path, "systemctl", "exec sleep 10")
    script(tmp_path, "systemd-run", 'shift 5; exec "$@"')
    monkeypatch.setenv("PATH", f"{stuck.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(scopes, "TIMEOUT", 0.3)
    with caplog.at_level(logging.WARNING, logger=scopes.log.name):
        created = actions.create(set_up, tmp_path, name="api", keeper=keeper)
    assert created.status is TerminalStatus.OPEN  # without a scope of its own
    assert keeper.user_manager is None
    assert [r.getMessage() for r in caplog.records if r.name == scopes.log.name] == [
        "systemctl --user timed out after 0.3 s; not using systemd scopes"
    ]


def test_paths_that_arent_utf8_stop_no_observation(
    set_up: Paths, keeper: TmuxKeeper, tmp_path: Path, raw: str
) -> None:
    """A session there is left alone: its directory would be stored, and restored, as it is."""
    odd = tmp_path / raw
    odd.mkdir()
    command = [keeper.binary, "-L", keeper.socket, "new-session", "-d", "-s", "mine", "-c"]
    subprocess.run([*command, str(odd), "sleep 600"], check=True)  # by hand, there
    subprocess.run([*command[:-2], "theirs", "-c", str(tmp_path), "sleep 600"], check=True)
    assert observer.observe(set_up, keeper).changes is not None
    assert list(stored(set_up)) == ["theirs"]
