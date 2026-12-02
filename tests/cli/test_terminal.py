import dataclasses
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from hephaistos.cli import terminal as terminal_cli
from hephaistos.cli import tty
from hephaistos.cli.main import app
from hephaistos.core import config
from hephaistos.core.db.sessions import write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.observers.terminals import Result
from hephaistos.core.state import terminals
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import TERMINAL_VARIABLE, Session
from hephaistos.core.terminals.tmux import SIZED, TmuxKeeper, installation
from hephaistos.core.utils import scopes
from hephaistos.core.utils.paths import Paths
from support import (
    Gate,
    Reaped,
    cli_json,
    clone,
    create,
    eventually,
    executable,
    git,
    kill_nothing,
    kill_server,
    says_signals,
    shell_script,
    slow_user_manager,
)

pytestmark = pytest.mark.tmux

runner = CliRunner()


@pytest.fixture(autouse=True)
def set_up(keeper: TmuxKeeper) -> None:
    """Set up, with a tmux socket of this test alone, its server ended afterwards."""
    del keeper
    runner.invoke(app, ["setup", "--name", "laptop"])


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    """A registered Clone of Repository `proj`, with Worktree `feature` inside it."""
    path = clone(create(tmp_path / "source"), tmp_path / "proj")
    git(path, "worktree", "add", "--quiet", "-b", "feature", str(path / ".worktrees" / "feature"))
    result = runner.invoke(app, ["clone", "register", str(path), "--repo", "proj", "--yes"])
    assert result.exit_code == 0, result.output
    return path


def fields_of(lines: list[str]) -> dict[str, str]:
    """The fields that `show` prints: a label, which may have spaces, then two or more."""
    return dict(re.split(r" {2,}", line, maxsplit=1) for line in lines)


def ok(*args: str) -> list[str]:
    result = runner.invoke(app, ["terminal", *args])
    assert result.exit_code == 0, result.output
    return result.stdout.splitlines()


def failed(*args: str) -> str:
    result = runner.invoke(app, ["terminal", *args])
    assert result.exit_code == 1, result.output
    return str(result.exception)


def test_create(proj: Path) -> None:
    assert ok("create", "--dir", str(proj)) == [
        f"Created terminal proj-1 in {proj}",
        "  attach with: hephaistos terminal attach proj-1",
    ]
    lines = ok("create", "-n", "build", "-d", str(proj), "--", "sh", "-c", "exec sleep 60")
    assert lines[0] == f"Created terminal build in {proj}, with command: sh -c 'exec sleep 60'"


def test_a_command_without_dashes(proj: Path) -> None:
    ok("create", "-d", str(proj), "sleep", "60")
    assert json.loads("\n".join(ok("show", "proj-1", "--json")))["command"] == ["sleep", "60"]


def test_options_after_the_command_are_its_own(proj: Path) -> None:
    ok("create", "-d", str(proj), "sh", "-c", "exec sleep 60", "-n", "x")
    assert json.loads("\n".join(ok("show", "proj-1", "--json")))["command"][-2:] == ["-n", "x"]


def test_list(proj: Path, tmp_path: Path) -> None:
    ok("create", "-d", str(proj))
    ok("create", "-d", str(proj / ".worktrees" / "feature"), "-n", "feat")
    ok("create", "-d", str(tmp_path), "-n", "elsewhere", "--", "sleep", "60")
    lines = ok("list")
    assert lines[0].split() == [
        "name",
        "status",
        "repository",
        "directory",
        "program",
        "attached",
        "active",
    ]
    rows = [line.split() for line in lines[1:]]
    assert [row[:4] for row in rows] == [
        ["elsewhere", "open", "-", str(tmp_path)],
        ["feat", "open", "proj", str(proj / ".worktrees" / "feature")],
        ["proj-1", "open", "proj", str(proj)],
    ]
    assert rows[0][4:] == ["sleep", "-", "now"]


def test_list_sorts_numbers_as_numbers(tmp_path: Path) -> None:
    for name in ("t-10", "t-2", "t-1"):
        ok("create", "-n", name, "-d", str(tmp_path))
    assert [line.split()[0] for line in ok("list")[1:]] == ["t-1", "t-2", "t-10"]


def test_odd_names_and_directories_are_escaped(tmp_path: Path) -> None:
    (tmp_path / "new\nline").mkdir()
    ok("create", "-d", str(tmp_path / "new\nline"), "-n", "odd")
    [_, row] = ok("list")
    assert f"{tmp_path}/new\\nline" in row
    data = json.loads("\n".join(ok("list", "--json")))
    assert data[0]["directory"] == str(tmp_path / "new\nline")


def test_show(proj: Path) -> None:
    worktree = proj / ".worktrees" / "feature"
    ok("create", "-d", str(worktree), "-n", "feat")
    fields = fields_of(ok("show", "feat"))
    assert fields["status"] == "open"
    assert (fields["directory"], fields["current directory"]) == (str(worktree), str(worktree))
    assert (fields["command"], fields["attached"]) == ("-", "0")
    assert (fields["repository"], fields["checkout"]) == ("proj", str(worktree))
    assert "panes" not in fields
    data = json.loads("\n".join(ok("show", "feat", "--json")))
    assert data["checkout"]["repository"]["name"] == "proj"
    assert data["checkout"]["clone"]["path"] == str(proj)
    assert data["checkout"]["worktree"]["name"] == "feature"
    assert data["observed_by"]["name"] == "laptop"


def test_show_a_split_one(keeper: TmuxKeeper, tmp_path: Path) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    subprocess.run([keeper.binary, "-L", keeper.socket, "split-window", "-t", "=api:"], check=True)
    assert fields_of(ok("show", "api"))["panes"] == "2"


def test_unknown_ones() -> None:
    for args in (("show", "x"), ("rename", "x", "y"), ("close", "x"), ("kill", "x")):
        assert failed(*args) == "no terminal named x on this machine"


def test_rename_close_and_kill(tmp_path: Path) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    assert ok("rename", "api", "web") == ["Renamed terminal api to web"]
    assert ok("close", "web") == ["Closed terminal web"]
    ok("create", "-n", "stubborn", "-d", str(tmp_path), "--", "sh", "-c", "trap '' HUP; sleep 600")
    assert ok("kill", "stubborn") == ["Killed terminal stubborn"]
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


@pytest.mark.parametrize(("answer", "closed"), [("y\n", True), ("\n", False)])
def test_close_asks_in_a_terminal_while_a_program_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    closed: bool,  # noqa: FBT001
) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "sleep", "600")
    monkeypatch.setattr(tty, "attachable", lambda: True)
    result = runner.invoke(app, ["terminal", "close", "api"], input=answer)
    assert result.output.startswith("'sleep' is running in api. Close it? [y/N]: ")
    assert result.output.endswith("Closed terminal api\n" if closed else "Aborted.\n")
    assert result.exit_code == (0 if closed else 1)
    assert len(ok("list")) == (1 if closed else 2)  # the header, and the Terminal if kept


def test_close_asks_nothing_inside_the_terminal_it_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There, the command itself runs in the foreground: so it would always ask."""
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "sleep", "600")
    ok("create", "-n", "web", "-d", str(tmp_path), "--", "sleep", "600")
    api = json.loads("\n".join(ok("show", "api", "--json")))["id"]
    monkeypatch.setattr(tty, "attachable", lambda: True)
    monkeypatch.setenv(TERMINAL_VARIABLE, api)
    assert ok("close", "api") == ["Closed terminal api"]
    result = runner.invoke(app, ["terminal", "close", "web"], input="\n")  # another one asks
    assert result.output.startswith("'sleep' is running in web. Close it? [y/N]: ")


def test_close_closes_the_terminal_it_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By its ID: renamed while asking, another one taking its name, it still closes."""
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "sleep", "600")
    monkeypatch.setattr(tty, "attachable", lambda: True)

    def renamed_meanwhile(text: str, **_: object) -> bool:
        assert text == "'sleep' is running in api. Close it?"
        paths = Paths.from_environment()  # not by the CLI, which would attach in a terminal
        actions.rename(paths, "api", "old")
        actions.create(paths, tmp_path, name="api", command=["sleep", "600"])
        return True

    monkeypatch.setattr(typer, "confirm", renamed_meanwhile)
    assert ok("close", "api") == ["Closed terminal old"]
    assert [line.split()[0] for line in ok("list")] == ["name", "api"]


def test_close_asks_nothing_at_its_prompt_or_from_a_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    ok("create", "-n", "job", "-d", str(tmp_path), "--", "sleep", "600")
    monkeypatch.setattr(tty, "attachable", lambda: True)
    assert ok("close", "api") == ["Closed terminal api"]  # at its prompt
    monkeypatch.setattr(tty, "attachable", lambda: False)
    assert ok("close", "job") == ["Closed terminal job"]


def test_close_a_lost_one(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Nothing is left to close, so it is removed; `kill` kills only what is left of it."""
    ok("create", "-n", "api", "-d", str(tmp_path))
    assert kill_server(keeper)
    assert ok("list")[1].split()[:5] == ["api", "lost", "(tmux", "server", "exited)"]
    nothing = "No processes were left in lost terminal api to kill;"
    assert ok("kill", "api") == [f"{nothing} `hephaistos terminal attach api` restores it"]
    assert ok("list")[1].split()[:2] == ["api", "lost"]
    assert ok("close", "api") == ["Removed lost terminal api"]


def test_close_says_where_systemd_does_not_answer(
    paths: Paths, keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For one that ran in a scope, as in some sudo or container shells, which this test is."""
    ok("create", "-n", "api", "-d", str(tmp_path), "--detached")
    assert kill_server(keeper)
    ok("list")
    with write_session(paths) as session:
        session.conn.execute("UPDATE state_terminals SET scoped = 1")
    assert failed("close", "api") == (
        "terminal api ran in a systemd scope, and systemctl --user cannot connect to the user"
        " manager, as in some sudo or container shells; close it from the GUI,"
        " or from a login shell"
    )
    becomes = Exec(monkeypatch)
    assert failed("attach", "api").endswith("; restore it from the GUI, or from a login shell")
    assert becomes.commands == []


def test_close_says_to_try_again_where_systemd_is_late(
    paths: Paths, keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. under heavy load: that may pass, wherever it runs."""
    ok("create", "-n", "api", "-d", str(tmp_path), "--detached")
    assert kill_server(keeper)
    ok("list")
    with write_session(paths) as session:
        session.conn.execute("UPDATE state_terminals SET scoped = 1")
    late = tmp_path / "bin"
    late.mkdir()
    for name, body in (("systemctl", "exec sleep 10"), ("systemd-run", "echo systemd 255")):
        shell_script((late / name), body)
    monkeypatch.setenv("PATH", f"{late}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(scopes, "TIMEOUT", 0.3)
    assert failed("close", "api") == (
        "terminal api ran in a systemd scope, and systemctl --user timed out after 0.3 s; try again"
    )


def test_list_says_why_one_was_lost(paths: Paths, keeper: TmuxKeeper, tmp_path: Path) -> None:
    """As it says how one ended."""
    ok("create", "-n", "api", "-d", str(tmp_path))
    with write_session(paths) as session:  # as if seen last in another boot
        state = terminals.by_name(session, "api")
        session.conn.execute(
            "UPDATE state_terminals SET boot_id = 'before' WHERE id = ?", (state.id.bytes,)
        )
    kill_server(keeper)
    assert ok("list")[1].split()[:4] == ["api", "lost", "(machine", "restarted)"]


def test_unobserved_ones_show_when_they_last_were(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    seen = ok("show", "api", "--time-format", "full")
    [observed] = [line.split(None, 1)[1] for line in seen if line.startswith("observed ")]

    unobserved(monkeypatch)
    for args in (["list"], ["list", "--json"], ["show", "api"]):
        result = runner.invoke(app, ["terminal", *args])
        assert result.exit_code == 0, result.output
        assert result.stderr == (
            f"warning: showing terminals as last observed at {observed}: tmux is gone\n"
        )


def unobserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Observing fails, as where tmux is gone: the CLI shows what is stored."""

    def failing(paths: Paths) -> Result:
        del paths
        return Result(None, "tmux is gone")

    monkeypatch.setattr(observer, "observe", failing)


def test_one_not_observed_is_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The others are observed; it shows as last observed."""
    ok("create", "-n", "api", "-d", str(tmp_path))
    observe = observer.observe
    problem = "cannot list the processes left in terminal stub: systemctl failed"

    def partly(paths: Paths) -> Result:
        return dataclasses.replace(observe(paths), problems=(problem,))

    monkeypatch.setattr(observer, "observe", partly)
    result = runner.invoke(app, ["terminal", "list"])
    assert result.exit_code == 0, result.output
    assert result.stderr == f"warning: {problem}\n"
    assert result.stdout.splitlines()[1].split()[:2] == ["api", "open"]


def test_unobserved_and_none_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    unobserved(monkeypatch)
    result = runner.invoke(app, ["terminal", "list"])
    assert result.exit_code == 0, result.output
    assert result.stderr == "warning: showing terminals as last stored: tmux is gone\n"


def test_a_program_not_known_shows_as_a_dash(
    paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. one seen only while our wrappers started it."""
    ok("create", "-n", "api", "-d", str(tmp_path))
    with write_session(paths) as session:
        session.conn.execute("UPDATE state_terminals SET program = ''")
    unobserved(monkeypatch)  # which would see the program now
    assert ok("list")[1].split()[4] == "-"
    fields = fields_of(ok("show", "api"))
    assert fields["program"] == "-"


def test_errors_are_messages(tmp_path: Path) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    assert failed("create", "-n", "api", "-d", str(tmp_path)) == (
        "a terminal named api exists; choose another name"
    )
    assert failed("create", "-n", "a.b", "-d", str(tmp_path)).startswith(
        "'a.b' is not a terminal name"
    )
    assert failed("create", "-d", str(tmp_path / "missing")) == (
        f"{tmp_path}/missing: No such file or directory"
    )
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    try:  # ours, not the readability check of Typer: entering needs execute, not read
        assert failed("create", "-d", str(closed)) == f"{closed}: Permission denied"
    finally:
        closed.chmod(0o700)


def test_rename_to_its_own_name(tmp_path: Path) -> None:
    ok("create", "-n", "api", "-d", str(tmp_path))
    assert ok("rename", "api", "api") == ["Terminal api already has that name"]


def test_help_names_close_and_kill() -> None:
    result = runner.invoke(app, ["terminal", "--help"])
    assert result.exit_code == 0, result.output
    assert "shells or commands" in result.output
    assert re.search(
        r"close\s+Close a terminal, as a terminal emulator closes a tab", result.output
    )
    assert re.search(r"kill\s+Kill a terminal that does not close", result.output)


def test_list_many_quickly(keeper: TmuxKeeper, tmp_path: Path) -> None:
    for batch in range(0, 200, 25):
        commands: list[str] = []
        for n in range(batch, batch + 25):
            commands += ["new-session", "-d", "-s", f"t{n}", "-c", str(tmp_path), ";"]
        subprocess.run([keeper.binary, "-L", keeper.socket, *commands[:-1]], check=True)
    ok("list")  # adopts them all
    start = time.monotonic()
    assert len(ok("list")) == 201
    assert time.monotonic() - start < 3


class Exec:
    """Stands in for `os.execvp`: records the command the CLI would become."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.commands: list[list[str]] = []
        monkeypatch.setattr(terminal_cli.os, "execvp", self)
        monkeypatch.setattr(tty, "attachable", lambda: True)

    def __call__(self, file: str, args: list[str]) -> None:
        assert file == args[0]
        self.commands.append(args)
        raise SystemExit(0)  # as the process would be replaced


def test_attach_needs_a_terminal_emulator(proj: Path) -> None:
    ok("create", "-d", str(proj))
    assert failed("attach", "proj-1") == (
        "this command attaches only when run interactively; run it in a terminal emulator"
    )


def test_attach_becomes_tmux(
    keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok("create", "-d", str(proj))
    becomes = Exec(monkeypatch)
    ok("attach", "proj-1")
    key = keeper.session("proj-1").key
    assert becomes.commands == [
        [keeper.binary, "-u", "-L", keeper.socket, "-f", str(keeper.config_file),
         "attach-session", "-t", key],
    ]  # fmt: skip


def test_attach_refuses_a_lost_one_with_a_program_left(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """Its new shell would end at once with systemd, as its old scope runs on."""
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    ok("create", "-n", "api", "-d", str(tmp_path), "--detached", "--", "python3", "-c", stubborn)

    def running() -> int | None:
        found = keeper.session("api")
        return found.pid if found.program == "python3" else None

    pid = eventually(running)
    assert pid is not None
    reaped.append(pid)
    assert kill_server(keeper)
    becomes = Exec(monkeypatch)
    assert failed("attach", "api") == (
        "'python3' is still running in terminal api; kill it first, or open a new terminal"
    )
    assert becomes.commands == []


def test_create_attaches_unless_detached(
    keeper: TmuxKeeper, proj: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    becomes = Exec(monkeypatch)
    assert ok("create", "-d", str(proj)) == []  # it became tmux, printing nothing
    assert becomes.commands[0][-2:] == ["-t", keeper.session("proj-1").key]
    lines = ok("create", "-d", str(proj), "--detached")
    assert lines[0] == f"Created terminal proj-2 in {proj}"
    assert len(becomes.commands) == 1


def test_attach_needs_both_ends_the_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stream:
        def __init__(self, *, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    for stdin, stdout in [(True, False), (False, True)]:
        monkeypatch.setattr(tty.sys, "stdin", Stream(tty=stdin))
        monkeypatch.setattr(tty.sys, "stdout", Stream(tty=stdout))
        assert not tty.attachable()
    monkeypatch.setattr(tty.sys, "stdout", Stream(tty=True))
    monkeypatch.setattr(tty.sys, "stdin", Stream(tty=True))
    assert tty.attachable()


def cli_text(*args: str) -> str:
    """The CLI with `args`, as a shell command: as a user would type it."""
    return shlex.join([sys.executable, "-c", "from hephaistos.cli.main import run; run()", *args])


def test_attach_inside_the_terminal_itself(keeper: TmuxKeeper, proj: Path, tmp_path: Path) -> None:
    ok("create", "-d", str(proj), "-n", "api", "--detached", "--", "sh")
    said = tmp_path / "said"
    typed = f"{cli_text('terminal', 'attach', 'api')} 2> {said}.part; mv {said}.part {said}"
    target = keeper.session("api").key
    command = [keeper.binary, "-L", keeper.socket, "send-keys", "-t", target]
    subprocess.run([*command, "-l", typed], check=True)
    subprocess.run([*command, "Enter"], check=True)
    eventually(said.exists)
    assert said.read_text(encoding="utf-8") == (
        "error: this command runs inside terminal api, and a terminal cannot attach to itself;"
        " attach to it from another terminal emulator\n"
    )


class Outer:
    """A terminal emulator for the tests: a tmux of its own, without a prefix of its own, so
    that every key reaches what runs in it."""

    def __init__(self, keeper: TmuxKeeper, tmp_path: Path) -> None:
        self.binary = keeper.binary
        self.socket = f"{keeper.socket}-outer"
        self.socket_path = keeper.socket_path.with_name(self.socket)
        self.out = tmp_path / "outer-done"

    def tmux(self, *args: str) -> str:
        command = [self.binary, "-L", self.socket, "-f", "/dev/null", *args]
        return subprocess.run(command, capture_output=True, encoding="utf-8", check=True).stdout

    def run(
        self,
        *args: str,
        in_tmux: bool = False,
        spread: str | None = None,
        variables: Mapping[str, str] | None = None,
        size: tuple[int, int] = (100, 30),
    ) -> None:
        """Runs the CLI in it, as a user would type it: with nothing of tmux in its environment,
        unless `in_tmux`, as in a tmux of the user; `spread` is a `HEPHAISTOS_TERMINAL` there.
        `variables` are set for the CLI too; `size` is the outer terminal's, columns and rows."""
        unset = "" if in_tmux else "-u TMUX -u TMUX_PANE"
        named = {**({} if spread is None else {"HEPHAISTOS_TERMINAL": spread}), **(variables or {})}
        assigned = shlex.join(f"{name}={value}" for name, value in named.items())
        command = f"env {unset} {assigned} {cli_text(*args)}"
        script = f"{command}; echo done > {self.out}; exec sleep 600"
        columns, rows = map(str, size)
        self.tmux("new-session", "-d", "-x", columns, "-y", rows, "-s", "outer", script)
        self.tmux("set", "-g", "prefix", "None")

    def screen(self) -> str:
        """What it shows, lines that wrap joined."""
        return self.tmux("capture-pane", "-p", "-J", "-t", "=outer:")

    def end(self) -> None:
        """Ends its server, and removes its socket, which tmux leaves."""
        command = [self.binary, "-L", self.socket, "kill-server"]
        subprocess.run(command, capture_output=True, check=False)
        self.socket_path.unlink(missing_ok=True)


@pytest.fixture
def outer(keeper: TmuxKeeper, tmp_path: Path) -> Iterator[Outer]:
    found = Outer(keeper, tmp_path)
    yield found
    found.end()


def test_attach_is_plain_tmux(outer: Outer, proj: Path) -> None:
    ok("create", "-d", str(proj), "-n", "api", "--", "sh", "-c", "echo hello there; exec sleep 600")
    outer.run("terminal", "attach", "api")
    eventually(lambda: "hello there" in outer.screen())
    assert eventually(lambda: "[api]" in outer.screen().splitlines()[-1])  # the bar of tmux
    outer.tmux("send-keys", "-t", "=outer:", "C-b", "d")  # the keys of tmux: detach
    eventually(outer.out.exists)
    # Drawn after it ended, maybe.
    assert eventually(lambda: "[detached (from session api)]" in outer.screen())
    assert ok("show", "api")[0].split() == ["name", "api"]  # still running


def skip_unsized(keeper: TmuxKeeper) -> None:
    """Skips a test of the size a session starts at, and of the outer terminal's, with a tmux
    that starts one made detached at `default-size` whatever `-x` and `-y` say."""
    version = installation(keeper.binary).version
    if version is not None and version < SIZED:
        pytest.skip("tmux 3.2a starts a session made detached at 80x24 whatever -x and -y say")


def started_at(size: Path) -> str:
    """What `stty size` wrote into `size` as a program started, e.g. `30 100`: rows, columns."""
    return eventually(lambda: size.read_text(encoding="utf-8").strip() if size.exists() else "")


def test_a_terminal_created_to_attach_starts_at_the_size_it_attaches_at(
    keeper: TmuxKeeper, outer: Outer, proj: Path, tmp_path: Path
) -> None:
    skip_unsized(keeper)
    size = tmp_path / "size"
    outer.run("terminal", "create", "-d", str(proj), "-n", "api", "--", "sh", "-c",
              f"stty size > {size}; exec sleep 600")  # fmt: skip
    assert started_at(size) == "30 100"  # not tmux's default-size, 80x24, before it attached


def test_a_terminal_restored_to_attach_starts_at_the_size_it_attaches_at(
    keeper: TmuxKeeper, outer: Outer, proj: Path, tmp_path: Path
) -> None:
    skip_unsized(keeper)
    ok("create", "-d", str(proj), "-n", "api", "--", "sleep", "600")
    assert kill_server(keeper)
    size, shell = tmp_path / "size", tmp_path / "shell"  # the login shell it starts again
    executable(shell, f"#!/bin/sh\nstty size > {size}\nexec sleep 600\n")
    outer.run("terminal", "attach", "api", variables={"SHELL": str(shell)})
    assert started_at(size) == "30 100"


def test_a_terminal_takes_the_size_of_the_client_used_last(
    keeper: TmuxKeeper, outer: Outer, proj: Path
) -> None:
    """Started at one terminal's size, it still follows the client used last, as tmux's
    `window-size latest` has it."""
    skip_unsized(keeper)
    outer.run("terminal", "create", "-d", str(proj), "-n", "api", "--", "sleep", "600")

    def width() -> str:
        """The width of its window; empty until created."""
        found = [session for session in keeper.sessions() if session.name == "api"]
        if not found:
            return ""
        shown = [keeper.binary, "-L", keeper.socket, "display-message", "-p", "-t", found[0].key]
        result = subprocess.run(
            [*shown, "#{window_width}"], capture_output=True, encoding="utf-8", check=True
        )
        return result.stdout.strip()

    assert eventually(lambda: width() == "100")
    outer.end()
    outer.run("terminal", "attach", "api", size=(120, 40))
    assert eventually(lambda: width() == "120")


def test_attach_restores_a_lost_one(
    keeper: TmuxKeeper, outer: Outer, proj: Path, tmp_path: Path
) -> None:
    ok("create", "-d", str(proj), "-n", "api", "--", "sleep", "600")
    assert kill_server(keeper)
    # The login shell it starts again: one with a short prompt. A tmux that ignores the size it
    # is started at, 3.2a, starts it at 80x24, then widens it; a prompt of readline over two of
    # those rows, as CI's long one, is drawn again a row too high, over the line's last row.
    shell = tmp_path / "shell"
    executable(shell, "#!/bin/sh\nprintf '$ '\nexec sleep 600\n")
    outer.run("terminal", "attach", "api", variables={"SHELL": str(shell)})
    said = (
        "hephaistos restored this terminal as a new shell, because the tmux server exited (noticed"
    )
    ended = "; earlier output was lost; it ran sleep 600, which is not restarted"
    eventually(lambda: ended in outer.screen())  # its end: the line takes three rows
    assert said in outer.screen()
    assert ok("list")[1].split()[:2] == ["api", "open"]


def test_attach_from_a_tmux_of_the_user(outer: Outer, proj: Path) -> None:
    """tmux attaches from a pane of another server; so do we, also where `HEPHAISTOS_TERMINAL`
    spread into it, as into a tmux of the user whose server started inside the Terminal."""
    ok("create", "-d", str(proj), "-n", "api", "--", "sh", "-c", "echo hello there; exec sleep 600")
    shown = cli_json("terminal", "show", "api")
    # TMUX names the socket of the outer one.
    outer.run("terminal", "attach", "api", in_tmux=True, spread=shown["id"])
    eventually(lambda: "hello there" in outer.screen())


# Ended ones, and those whose session went.


@pytest.fixture
def settled(keeper: TmuxKeeper, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keepers whose `create` returns once the program it started ended, which it must: so the
    observation after it finds that, whatever the load."""
    create = TmuxKeeper.create

    def created_then_settled(  # noqa: PLR0913, PLR0917 - those of `create`
        self: TmuxKeeper,
        terminal_id: uuid.UUID,
        name: str,
        directory: Path,
        command: Sequence[str] | None,
        environment: Mapping[str, str],
        *,
        size: tuple[int, int] | None = None,
    ) -> Session:
        session = create(self, terminal_id, name, directory, command, environment, size=size)
        eventually(lambda: all(s.ending for s in keeper.sessions() if s.name == name) or None)
        return session

    monkeypatch.setattr(TmuxKeeper, "create", created_then_settled)


@pytest.mark.usefixtures("settled")
def test_a_command_that_ended_already(tmp_path: Path) -> None:
    lines = ok("create", "-n", "build", "-d", str(tmp_path), "--", "sh", "-c", "exit 3")
    assert lines == [
        f"Created terminal build in {tmp_path}, with command: sh -c 'exit 3'",
        "  its command exited with status 3",
        "  see its last screen with: hephaistos terminal attach build",
    ]
    assert ok("list")[1].split()[:4] == ["build", "ended", "(status", "3)"]
    fields = fields_of(ok("show", "build"))
    assert fields["status"] == "ended (status 3)"
    assert "ended" in fields
    assert "noticed" not in fields
    assert "next" not in fields  # its last screen shows how, as attach does
    data = json.loads("\n".join(ok("show", "build", "--json")))
    assert (data["status"], data["exit_status"], data["exit_signal"]) == ("ended", 3, None)
    assert data["exit_signal_name"] is None
    assert data["ended_at"] is not None
    assert (data["noticed_at"], data["gone_because"]) == (None, None)


@pytest.mark.usefixtures("settled")
def test_a_command_killed_by_a_signal_gives_its_name(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """The name of the signal is that of this Machine, so that a client needs no table of them."""
    if not says_signals(keeper):
        pytest.skip("tmux before 3.3 does not say which signal ended a pane")
    ok("create", "-n", "killed", "-d", str(tmp_path), "--", "sh", "-c", "kill -TERM $$")
    data = json.loads("\n".join(ok("show", "killed", "--json")))
    assert (data["exit_status"], data["exit_signal"], data["exit_signal_name"]) == (
        None,
        signal.SIGTERM.value,
        "SIGTERM",
    )


@pytest.mark.usefixtures("settled")
def test_a_shell_that_closed_already(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/false")
    assert failed("create", "-n", "sh", "-d", str(tmp_path), "--detached") == (
        "terminal sh closed: its shell, /bin/false, exited;"
        " check SHELL, or the profile of that shell"
    )
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


def test_a_command_still_starting(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: Gate
) -> None:
    """Said as found: created, with what it was given; it ends once it starts, staying."""
    monkeypatch.setattr(TmuxKeeper, "user_manager", slow_user_manager(gate))
    lines = ok("create", "-n", "typo", "-d", str(tmp_path), "--", "no-such-program-hephaistos")
    assert lines == [
        f"Created terminal typo in {tmp_path}, with command: no-such-program-hephaistos",
        "  attach with: hephaistos terminal attach typo",
    ]
    gate.open()
    eventually(lambda: keeper.session("typo").ending)
    assert ok("list")[1].split()[:3] == ["typo", "ended", "(status"]


@pytest.mark.usefixtures("settled")
def test_one_a_signal_ended(tmp_path: Path) -> None:
    ok("create", "-n", "job", "-d", str(tmp_path), "--", "sh", "-c", "kill -KILL $$")
    said = {"ended (signal 9, SIGKILL)", "ended (signal)"}  # tmux before 3.3 does not say which
    assert any(ok("list")[1].split(None, 1)[1].startswith(status) for status in said)
    fields = fields_of(ok("show", "job"))
    assert fields["status"] in said


def test_show_says_when_and_why_a_session_went(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok("create", "-n", "build", "-d", str(tmp_path), "--", "sh", "-c", "exit 3")
    ok("create", "-n", "api", "-d", str(tmp_path))
    kill_server(keeper)
    build = fields_of(ok("show", "build", "--time-format", "relative"))
    assert (build["status"], build["noticed"]) == ("ended (status 3, screen gone)", "now")
    [listed] = [line for line in ok("list") if line.startswith("build ")]
    assert listed.split(None, 1)[1].startswith("ended (status 3, screen gone)")
    api = fields_of(ok("show", "api", "--time-format", "relative"))
    assert (api["status"], api["noticed"]) == ("lost (tmux server exited)", "now")
    assert "ended" not in api
    assert build["next"] == "`hephaistos terminal close build` removes it"
    assert api["next"] == (
        "`hephaistos terminal attach api` restores it, as a new shell;"
        " `hephaistos terminal close api` removes it"
    )
    [build_json, api_json] = sorted(
        json.loads("\n".join(ok("list", "--json"))), key=lambda item: item["name"] != "build"
    )
    assert (build_json["status"], build_json["exit_status"]) == ("ended", 3)
    assert (build_json["ending_known"], api_json["ending_known"]) == (True, True)
    assert (build_json["gone_because"], api_json["gone_because"]) == ("server", "server")
    assert (api_json["status"], api_json["ended_at"]) == ("lost", None)
    assert build_json["noticed_at"] is not None
    Exec(monkeypatch)  # as if run interactively
    assert failed("attach", "build") == (
        "the command of terminal build exited with status 3, and its last screen was lost"
        " because the tmux server exited; run `hephaistos terminal close build` to remove it"
    )


@pytest.mark.usefixtures("settled")
@pytest.mark.parametrize("command", ["close", "kill"])
def test_close_ended_ones(keeper: TmuxKeeper, tmp_path: Path, command: str) -> None:
    """One closes with its last screen; one whose screen is gone is removed."""
    ok("create", "-n", "a", "-d", str(tmp_path), "--", "true")
    ok("create", "-n", "b", "-d", str(tmp_path), "--", "true")
    assert ok(command, "a") == ["Closed ended terminal a"]
    kill_server(keeper)
    assert ok(command, "b") == ["Removed ended terminal b"]
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


@pytest.mark.usefixtures("settled")
def test_names_of_ended_ones_stay_taken(tmp_path: Path) -> None:
    ok("create", "-n", "build", "-d", str(tmp_path), "--", "true")
    assert failed("create", "-n", "build", "-d", str(tmp_path)) == (
        "an ended terminal named build exists;"
        " run `hephaistos terminal close build` to close it, or choose another name"
    )


def dead_line(keeper: TmuxKeeper, said: str, old: str) -> str:
    """The start of the line on a dead pane: ours, `said`, with tmux 3.3 or later; else that of
    tmux, as `Pane is dead (<old>`."""
    return said if installation(keeper.binary).hints else f"Pane is dead ({old}"


def shown(keeper: TmuxKeeper, outer: Outer, name: str, text: str) -> bool:
    """Whether `text` shows, attached, or in the scrollback: tmux draws its line on a dead pane by
    scrolling the screen up one line, so the top line, e.g. the only line of output, moves there
    unless a larger client pulls it back."""
    if text in outer.screen():
        return True
    command = [
        keeper.binary,
        "-L",
        keeper.socket,
        "capture-pane",
        "-p",
        "-S",
        "-",
        "-t",
        f"={name}:",
    ]
    return text in subprocess.run(command, capture_output=True, encoding="utf-8", check=True).stdout


def test_attach_to_an_ended_one_shows_its_last_screen(
    keeper: TmuxKeeper, outer: Outer, tmp_path: Path
) -> None:
    """Plain tmux, with its line on how it ended; typing does nothing, Ctrl+B d leaves."""
    script = "echo all built; exit 3"
    ok("create", "-n", "build", "-d", str(tmp_path), "--", "sh", "-c", script)
    outer.run("terminal", "attach", "build")
    line = dead_line(keeper, "Command exited with status 3", "status 3")
    assert eventually(lambda: line in outer.screen())
    assert shown(keeper, outer, "build", "all built")
    outer.tmux("send-keys", "-t", "=outer:", "-l", "typed")
    time.sleep(0.2)
    assert "typed" not in outer.screen()
    outer.tmux("send-keys", "-t", "=outer:", "C-b", "d")
    eventually(outer.out.exists)
    assert ok("list")[1].split()[:2] == ["build", "ended"]


def test_ctrl_d_closes_an_ended_one(keeper: TmuxKeeper, outer: Outer, tmp_path: Path) -> None:
    """As it closes a shell; tmux 3.3 and later say so on its line."""
    ok("create", "-n", "build", "-d", str(tmp_path), "--", "sh", "-c", "echo all built; exit 3")
    outer.run("terminal", "attach", "build")
    line = dead_line(keeper, "Command exited with status 3", "status 3")
    assert eventually(lambda: line in outer.screen())
    hint = "press Ctrl+D to close it" in outer.screen()
    assert hint is installation(keeper.binary).hints
    outer.tmux("send-keys", "-t", "=outer:", "C-d")
    eventually(outer.out.exists)
    assert eventually(lambda: "[exited]" in outer.screen())  # drawn after it ended, maybe
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


def test_ctrl_d_reaches_a_running_program(keeper: TmuxKeeper, outer: Outer, tmp_path: Path) -> None:
    """Only a dead pane takes it: a program gets it, e.g. as the end of its input.

    cat runs below sh, not in its place (`exec`): alone, cat at times dies of SIGHUP once it
    wrote what it read, also in plain tmux; sh keeps the tty open, and exits as cat did.
    """
    out = tmp_path / "typed"
    ok("create", "-n", "cat", "-d", str(tmp_path), "--", "sh", "-c", f"cat > {out}")
    outer.run("terminal", "attach", "cat")
    eventually(lambda: "[cat]" in outer.screen().splitlines()[-1])  # the bar of tmux
    outer.tmux("send-keys", "-t", "=outer:", "-l", "hello")
    outer.tmux("send-keys", "-t", "=outer:", "Enter", "C-d")
    line = dead_line(keeper, "Command finished", "status 0")
    assert eventually(lambda: line in outer.screen())
    assert out.read_text(encoding="utf-8") == "hello\n"
    assert ok("list")[1].split()[:3] == ["cat", "ended", "(finished)"]
    outer.tmux("send-keys", "-t", "=outer:", "C-d")  # now it closes
    eventually(outer.out.exists)
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


def test_create_attaches_to_a_command_that_ends_at_once(
    keeper: TmuxKeeper, outer: Outer, tmp_path: Path
) -> None:
    """E.g. a typo: its message shows, as it would in a terminal emulator."""
    outer.run("terminal", "create", "-d", str(tmp_path), "-n", "typo", "--", "mkae-hephaistos")
    line = dead_line(keeper, "Command exited with status 127", "status 127")
    assert eventually(lambda: line in outer.screen())
    assert shown(keeper, outer, "typo", "mkae-hephaistos")


@pytest.mark.parametrize("keys", ["exit 3", "C-d"])
def test_a_shell_that_exits_ends_the_attach(outer: Outer, tmp_path: Path, keys: str) -> None:
    """As a tab of a terminal emulator closes: tmux says it exited, and the CLI ends."""
    ok("create", "-n", "sh", "-d", str(tmp_path), "--detached")
    outer.run("terminal", "attach", "sh")
    eventually(lambda: "[sh]" in outer.screen().splitlines()[-1])  # the bar of tmux
    eventually(lambda: "$" in outer.screen())  # its prompt: keys typed before may be lost
    if keys == "C-d":
        outer.tmux("send-keys", "-t", "=outer:", "C-d")  # reaches the shell: it is not dead
    else:
        outer.tmux("send-keys", "-t", "=outer:", "-l", keys)
        outer.tmux("send-keys", "-t", "=outer:", "Enter")
    eventually(outer.out.exists)
    assert eventually(lambda: "[exited]" in outer.screen())  # drawn after it ended, maybe
    assert ok("list") == ["name  status  repository  directory  program  attached  active"]


def test_close_names_what_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """`terminal close` waits up to `terminals.kill_after_seconds`, then names `terminal kill`."""
    # Activated here: CliRunner calls the app, not `main.run`, which would read the environment.
    shown_soon = dataclasses.replace(config.DEFAULTS.terminals, kill_after_seconds=0.5)
    config.activate(dataclasses.replace(config.DEFAULTS, terminals=shown_soon))
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "python3", "-c", stubborn)

    def pid() -> int | None:
        return json.loads("\n".join(ok("show", "api", "--json")))["tpgid"]

    found = eventually(pid)
    assert found is not None
    reaped.append(found)
    said = "Closed terminal api; 'python3' is still running in it;"
    assert ok("close", "api") == [f"{said} `hephaistos terminal kill api` kills it"]
    assert ok("list")[1].split()[1:5] == ["closing", "('python3'", "is", "still"]
    shown = fields_of(ok("show", "api")[1:])
    assert shown["status"] == "closing ('python3' is still running)"
    assert shown["next"] == "`hephaistos terminal kill api` kills what is still running in it"
    with monkeypatch.context() as unkillable:  # e.g. a process of root in its scope
        unkillable.setattr(TmuxKeeper, "kill_leftovers", kill_nothing)
        assert failed("kill", "api") == (
            "terminal api is closing, and 'python3' is still running in it,"
            " which could not be killed"
        )
    assert ok("kill", "api") == ["Killed terminal api"]
    assert len(ok("list")) == 1


def test_a_lost_one_says_what_is_still_running(
    keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped
) -> None:
    """What ignored SIGHUP as its server ended: `close` leaves it closing, `kill` ends it."""
    shown_at_once = dataclasses.replace(config.DEFAULTS.terminals, kill_after_seconds=0)
    config.activate(dataclasses.replace(config.DEFAULTS, terminals=shown_at_once))
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "python3", "-c", stubborn)

    def pid() -> int | None:
        return json.loads("\n".join(ok("show", "api", "--json")))["tpgid"]

    found = eventually(pid)
    assert found is not None
    reaped.append(found)
    kill_server(keeper)
    shown = fields_of(ok("show", "api"))
    assert shown["status"] == "lost (tmux server exited; 'python3' is still running)"
    assert shown["next"] == (
        "`hephaistos terminal kill api` kills what is still running in it;"
        " then `hephaistos terminal attach api` restores it, as a new shell"
    )
    said = "Closed lost terminal api; 'python3' is still running in it;"
    assert ok("close", "api") == [f"{said} `hephaistos terminal kill api` kills it"]
    assert ok("list")[1].split()[1:3] == ["closing", "('python3'"]
    assert ok("kill", "api") == ["Killed terminal api"]
    assert len(ok("list")) == 1


def test_kill_kills_what_a_lost_one_left_and_keeps_it(
    keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped
) -> None:
    """What ignored SIGHUP as its server ended: killed, the Terminal stays lost, to be restored."""
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "python3", "-c", stubborn)

    def pid() -> int | None:
        return json.loads("\n".join(ok("show", "api", "--json")))["tpgid"]

    found = eventually(pid)
    assert found is not None
    reaped.append(found)
    kill_server(keeper)
    killed = "Killed the processes left in lost terminal api;"
    assert ok("kill", "api") == [f"{killed} `hephaistos terminal attach api` restores it"]
    shown = fields_of(ok("show", "api"))
    assert shown["status"] == "lost (tmux server exited)"
    assert shown["next"] == (
        "`hephaistos terminal attach api` restores it, as a new shell;"
        " `hephaistos terminal close api` removes it"
    )


def test_one_that_closed_by_itself_says_what_is_still_running(
    keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped
) -> None:
    """E.g. its session killed by hand: ended, its programs at once; `kill` ends them."""
    stubborn = "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"
    ok("create", "-n", "api", "-d", str(tmp_path), "--", "python3", "-c", stubborn)

    def pid() -> int | None:
        return json.loads("\n".join(ok("show", "api", "--json")))["tpgid"]

    found = eventually(pid)
    assert found is not None
    reaped.append(found)
    command = [keeper.binary, "-L", keeper.socket, "kill-session", "-t", "=api"]
    subprocess.run(command, check=True)
    shown = fields_of(ok("show", "api"))
    assert shown["status"] == "ended (session closed; 'python3' is still running)"
    assert shown["next"] == (
        "`hephaistos terminal kill api` kills what is still running in it, and removes it"
    )
    assert ok("kill", "api") == ["Removed ended terminal api"]
    assert len(ok("list")) == 1
