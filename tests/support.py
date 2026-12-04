"""Helpers for tests: names that are not UTF-8, git repositories, running the CLI as its entry
point does, free ports, a stand-in for the Watcher, the API's schema, systemd's answers, a
checkout with a Desktop, the texts of tracked files, waiting for a condition, gates that hold a
script until the test lets it go on, signals to the processes of a test, and those it leaves
behind."""

import contextlib
import errno
import functools
import json
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import pytest
from typer.testing import CliRunner

import guards
from hephaistos.cli.main import app, run
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.db.tables import Table
from hephaistos.core.events.kinds import EventKind
from hephaistos.core.registry import clones, records, repositories
from hephaistos.core.registry.clones import Clone
from hephaistos.core.registry.filesystems import Filesystem
from hephaistos.core.state import clones as clone_states
from hephaistos.core.state import terminals as terminal_states
from hephaistos.core.terminals.tmux import TmuxKeeper, installation
from hephaistos.core.utils import logs, processes
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.scopes import UserManager
from hephaistos.daemon.server.app import create_app
from hephaistos.daemon.server.guard import Counts
from hephaistos.daemon.status import Trigger
from hephaistos.daemon.watcher.worker import Done, PassFailed
from hephaistos.desktop import launch

#: A name holding the byte 0xff, which is not UTF-8, as Python decodes it from the system:
#: with a lone surrogate (`os.fsdecode`). For input from outside: file names, git refs, arguments.
RAW = os.fsdecode(b"raw-\xff")


def raw_name(directory: Path) -> str:
    """RAW, once a file of that name can be made in `directory`; skips the test where the
    filesystem refuses names that are not UTF-8, as APFS on macOS does with EILSEQ ("Illegal byte
    sequence", https://bugs.python.org/issue31380). Any other failure fails the test."""
    probe = directory / RAW
    try:
        probe.touch()
    except OSError as error:
        if error.errno != errno.EILSEQ:
            raise
        pytest.skip(f"{directory} takes no names that are not UTF-8: {error.strerror}")
    probe.unlink()
    return RAW


ROOT = Path(__file__).parents[1]  # of the repository
NOT_OURS = {"LICENSE", "uv.lock", "gui/package-lock.json"}  # text that we do not write
#: Starts a process as `subprocess.Popen` does, ended after the test (the fixture `spawned`).
type Spawn = Callable[..., subprocess.Popen[str]]


@functools.cache
def tracked_texts() -> tuple[tuple[str, str], ...]:
    """Each tracked file that is text and ours, by name relative to ROOT, with its text."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, encoding="utf-8", check=True
    ).stdout
    texts: list[tuple[str, str]] = []
    for name in filter(None, listed.split("\0")):
        if name in NOT_OURS or not (ROOT / name).is_file():  # deleted, not yet staged
            continue
        try:
            texts.append((name, (ROOT / name).read_text(encoding="utf-8")))
        except UnicodeDecodeError:  # an image
            continue
    return tuple(texts)


def hostnamectl(answers: Mapping[tuple[str, ...], str]) -> Callable[..., str | None]:
    """A stand-in for `machines.hostnamectl`: these answers, by arguments; None to others."""

    def answer(*args: str) -> str | None:
        return answers.get(args)

    return answer


def free_port() -> int:
    """A port nothing listens on now, for a Server in a test."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeWatcher:
    """Stands in for the Watcher behind a Server: its passes end at once, as `outcome`."""

    def __init__(self) -> None:
        self.outcome: Done | PassFailed = Done(
            events=0, observed=1, worktrees=0, updated=0, skipped=0
        )
        self.triggers: list[Trigger] = []  # of the passes so far

    async def observe(self, trigger: Trigger) -> Done | PassFailed:
        """A pass's outcome."""
        self.triggers.append(trigger)
        return self.outcome


def openapi(paths: Paths) -> dict[str, Any]:
    """The API's OpenAPI schema, as the Server for `paths` describes it."""
    return create_app(paths, Counts(), "0.1.0", FakeWatcher().observe, None).openapi()


def git(path: Path, *args: str) -> str:
    """Runs git in `path` and returns its output, stripped; bytes not UTF-8 as surrogates, as
    `git.run` keeps them."""
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    return result.stdout.strip()


def commit(path: Path, message: str, *args: str) -> str:
    """Commits what is staged in `path`, even nothing, with `message`; returns the new HEAD."""
    git(path, "commit", "--quiet", "--allow-empty", "--message", message, *args)
    return git(path, "rev-parse", "HEAD")


def create(
    path: Path, *, commits: int = 1, origin: str | None = None, object_format: str = "sha1"
) -> Path:
    """A new repository with empty commits; their messages make its history unique."""
    path.mkdir(parents=True)
    git(path, "init", "--quiet", "--initial-branch=main", f"--object-format={object_format}")
    for number in range(commits):
        git(path, "commit", "--quiet", "--allow-empty", "--message", f"{path} {number}")
    if origin is not None:
        git(path, "remote", "add", "origin", origin)
    return path


def clone(source: Path, path: Path, *, bare: bool = False, depth: int | None = None) -> Path:
    """A clone of `source`, sharing its history, shallow with `depth`; its origin is `source`."""
    options = [*(["--bare"] if bare else []), *([f"--depth={depth}"] if depth else [])]
    url = str(source) if depth is None else source.resolve().as_uri()  # local paths ignore --depth
    git(source.parent, "clone", "--quiet", *options, url, str(path))
    return path


def submodule(source: Path, superproject: Path, name: str) -> Path:
    """`source` added to `superproject` as a submodule at `name`, committed."""
    git(
        superproject,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "--quiet",
        str(source),
        name,
    )
    git(superproject, "commit", "--quiet", "--message", f"add {name}")
    return superproject / name


@functools.cache
def git_version() -> tuple[int, ...]:
    """The version of the git that tests run, e.g. `(2, 43, 0)`."""
    output = subprocess.run(["git", "--version"], check=True, capture_output=True, encoding="utf-8")
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output.stdout)
    assert match is not None, output.stdout
    return tuple(int(part) for part in match.groups())


def needs_git(*version: int) -> pytest.MarkDecorator:
    """Skips a test with an older git; `scripts/test_git_versions.sh` runs newer ones."""
    shown = ".".join(map(str, version))
    return pytest.mark.skipif(git_version() < version, reason=f"needs git {shown}")


def foreign_clone(paths: Paths, repository: str, path: Path) -> Clone:
    """The repository at `path`, registered as a Clone of `repository` on a Filesystem that this
    Machine does not mount, as a Peer would have registered it."""
    filesystem = Filesystem(id=new_id(), name="peer")
    candidate = clones.inspect(path)
    with write_session(paths) as session:
        records.add(
            session, Table.REGISTRY_FILESYSTEMS, EventKind.FILESYSTEM_REGISTERED, filesystem
        )
        clone = Clone(
            id=new_id(),
            repository_id=repositories.by_name(session, repository).id,
            filesystem_id=filesystem.id,
            resolved_path=candidate.resolved_path,
            display_path=candidate.display_path,
        )
        records.add(session, Table.REGISTRY_CLONES, EventKind.CLONE_REGISTERED, clone)
        clone_states.add(session, clone.id, candidate.snapshot)
    return clone


def cli_json(*args: str) -> Any:  # noqa: ANN401 - any JSON value
    """What a command prints with `--json`, parsed; fails the test unless it succeeds."""
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)  # not `output`, which holds stderr too


def cli_fields(*args: str) -> list[list[str]]:
    """What a command prints as [label, value] pairs, e.g. `show`; labels may hold single spaces."""
    output = CliRunner().invoke(app, list(args)).output
    return [re.split(r"\s{2,}", line, maxsplit=1) for line in output.splitlines()]


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str, program: str = "hephaistos") -> object:
    """Runs a command as the entry point does, run as `program`; returns its exit code."""
    monkeypatch.setattr("sys.argv", [program, *args])
    with pytest.raises(SystemExit) as exit_info:
        run()
    return exit_info.value.code


def logged(paths: Paths) -> list[dict[str, object]]:
    """The records in the log files."""
    return [
        json.loads(line)
        for _, path in logs.day_files(paths.state_dir)
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


@dataclass(frozen=True)
class SlowGit:
    """A git on the PATH that is the real one until `hang` exists, then writes its pid to
    `started` and sleeps.

    While `stubborn` exists too, it does not end on SIGTERM, as git waiting for what it started
    does, but creates `termed`; it starts a `sleep` that ignores SIGTERM, whose pid it writes
    to `child` first.
    """

    hang: Path
    started: Path
    stubborn: Path
    child: Path
    termed: Path


def desktop_checkout(tmp_path: Path, electron: str | None, *, built: bool = True) -> Path:
    """A checkout whose Electron is a shell script running `electron`, if any."""
    checkout = tmp_path / "checkout"
    (checkout / launch.PACKAGE).mkdir(parents=True)
    if electron is not None:
        binary = checkout / launch.ELECTRON
        binary.parent.mkdir(parents=True)
        shell_script(binary, electron)
    if built:
        (checkout / launch.MAIN).parent.mkdir(parents=True)
        (checkout / launch.MAIN).touch()
    (checkout / "assets").mkdir()
    (checkout / "assets" / "icon.svg").write_text("<svg/>", encoding="utf-8")
    return checkout


def eventually[T](check: Callable[[], T | None], timeout: float = 20.0) -> T:
    """The first true result of `check()`, asked every 20 ms, e.g. for what another process
    does; fails the test after `timeout` seconds.

    That bound costs nothing where `check` comes true, as it returns at once, so it is long:
    another process may take seconds on a loaded machine, e.g. with the suite run beside.
    """
    deadline = time.monotonic() + timeout
    while not (result := check()):
        if time.monotonic() > deadline:
            pytest.fail(f"not so within {timeout:g} s: {check}")
        time.sleep(0.02)
    return result


class Gate:
    """A FIFO at which a script waits, `read _ < path`, until the test opens it: so what the
    script does next comes after a step of the test however loaded the machine, never after a
    time it could miss."""

    def __init__(self, path: Path) -> None:
        os.mkfifo(path)
        self.path = path
        self.quoted = shlex.quote(str(path))  # for a script

    def open(self) -> None:
        """Lets the script go on; waits until the script opens the FIFO too, if it did not yet."""
        with self.path.open("w", encoding="utf-8") as fifo:
            fifo.write("\n")


def slow_user_manager(gate: Gate) -> UserManager:
    """A user manager whose `systemd-run` is a stand-in, beside `gate`, that starts the program of
    a Terminal, in a scope it names (`--unit`), only once `gate` opens, and the tmux server at
    once: as slow as systemd can be, so that the observation after creating a Terminal comes
    before. For one Terminal; never the systemd of the user."""
    wrapper = gate.path.parent / "slow-systemd-run"
    script = (
        f'while [ "$1" != -- ]; do case "$1" in --unit=*) read _ < {gate.quoted};; esac; shift;'
        ' done; shift; exec "$@"'
    )
    shell_script(wrapper, script)
    return UserManager(str(wrapper), dict(os.environ))


#: A client of tmux that never answers, e.g. as its server is stopped, writing its process ID to
#: the file `$PID` once it runs; with `$TRAP` set, it ignores SIGTERM as well.
SILENT = (
    'if [ -n "$TRAP" ]; then trap "" TERM; fi; echo $$ > "$PID.new"; mv "$PID.new" "$PID";'
    " exec sleep 600"
)


def silent_client(pid_file: Path, *, ignoring_sigterm: bool = False) -> list[str]:
    """A command that stands in for tmux in control mode and never answers (`SILENT`)."""
    trap = "1" if ignoring_sigterm else ""
    return ["env", f"PID={pid_file}", f"TRAP={trap}", "sh", "-c", SILENT, "sh"]


#: A Python program that sleeps the seconds given to `format`; run by `ignoring_sighup`, it
#: ignores what closing sends.
STUBBORN = "import time; time.sleep({})"


def ignoring_sighup(*command: str) -> list[str]:
    """`command` with SIGHUP ignored from its start: a shell ignores it, then execs it, and an
    ignored signal stays so through exec. A program that ignored it itself could die of SIGHUP
    after tmux already shows it running. A test waits for the program by its name: the shell may
    not have ignored SIGHUP yet."""
    return ["sh", "-c", 'trap "" HUP; exec "$@"', "sh", *command]


def stubborn_command(seconds: float = 600) -> list[str]:
    """A command that ignores SIGHUP and runs `seconds`, as `python3`."""
    return ignoring_sighup("python3", "-c", STUBBORN.format(seconds))


def running(pid_file: Path) -> bool:
    """Whether the child named in `pid_file` runs; one not reaped stays, a zombie."""
    return Path(f"/proc/{pid_file.read_text(encoding='utf-8').strip()}").exists()


def kill_nothing(_: object, terminal_id: uuid.UUID, *, scoped: bool) -> bool:
    """Stands in for `TmuxKeeper.kill_leftovers` where nothing can be killed, e.g. a process of
    root."""
    del terminal_id, scoped
    return True


#: Seconds a process killed by SIGKILL gets to end: the kernel ends it at once, but a loaded
#: Machine may take a while.
KILLED_END = 5.0


def _names_run(held: int, pid: int, run: str) -> tuple[bool] | None:
    """Whether the environment of the process `pid`, which the pidfd `held` holds, names the run
    `run` (`guards.RUN_VARIABLE`), in a tuple; None while that cannot be told, as it execs.

    It reads empty from the moment the new program replaced the old until the kernel set up the
    arguments and environment of the new; a process that tmux or a shell just started execs so,
    often more than once, e.g. a wrapper, then the program: so it is judged by what one read
    gives. It counts only if it still runs once read: its ID is its own until it ended and was
    reaped.
    """
    if processes.ended(held):
        return (False,)
    try:
        environment = (processes.PROC / str(pid) / "environ").read_bytes()
    except OSError:  # gone, or of another user
        return (False,)
    if not environment:
        return None
    pair = os.fsencode(f"{guards.RUN_VARIABLE}={run}")
    return (pair in environment.split(b"\0") and not processes.ended(held),)


def _of_the_test(held: int, pid: int, run: str) -> bool:
    """Whether the process `pid`, which the pidfd `held` holds, is of a test: a child of this
    process, or one whose environment names the run `run`, once that can be told (`_names_run`).
    """
    try:  # a child, not reaped: WNOWAIT leaves it so
        os.waitid(os.P_PIDFD, held, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return eventually(lambda: _names_run(held, pid, run))[0]
    return True


def _hold(pid: int, run: str | None = None) -> int | None:
    """A pidfd (pidfd_open(2)) for the process `pid` of a test of the run `run`, this one by
    default (`_of_the_test`); None for one that ended, or another, e.g. one that took its ID."""
    try:
        held = os.pidfd_open(pid)
    except ProcessLookupError:
        return None
    if _of_the_test(held, pid, os.environ[guards.RUN_VARIABLE] if run is None else run):
        return held
    os.close(held)
    return None


@contextlib.contextmanager
def held(pid: int) -> Generator[int]:
    """A pidfd for the process `pid` of this test, closed afterwards, so that no signal sent by
    it reaches another (`_hold`); fails the test where `pid` names none of it."""
    found = _hold(pid)
    if found is None:
        pytest.fail(f"process {pid} ended, or is not one of this test")
    try:
        yield found
    finally:
        os.close(found)


def signal_own(pid: int, number: int) -> None:
    """Sends the signal `number` to the process `pid` of this test, which it holds first (`held`):
    never by its ID, which another may have taken."""
    with held(pid) as found:
        signal.pidfd_send_signal(found, number)


class Reaped:
    """The processes a test leaves behind, killed once it ended, whatever it did (`__exit__`).

    Each held by a pidfd from the moment it is added, once found to be of the test (`_hold`), so
    that no signal reaches a process that took its ID since it ended; on Linux. Killed, then
    waited for: reaped where it is a child of this process, which no Popen waits for, else until
    it ended.
    """

    def __init__(self) -> None:
        """None held yet."""
        self._held: dict[int, int] = {}  # each pid, and its pidfd
        self._ending = contextlib.ExitStack()

    def append(self, pid: int, *, run: str | None = None) -> None:
        """Holds `pid`, a process of a test of the run `run`, this one by default, to kill once
        the test ended; nothing for one that ended already, or another (`_hold`)."""
        if pid in self._held or (held := _hold(pid, run)) is None:
            return
        self._held[pid] = held
        self._ending.callback(self._end, held)  # each, whatever the others raise

    def extend(self, pids: Iterable[int]) -> None:
        """Holds each of `pids`, as `append`."""
        for pid in pids:
            self.append(pid)

    def kill(self, pid: int) -> None:
        """SIGKILL for `pid`, which this holds; nothing for one that ended."""
        with contextlib.suppress(ProcessLookupError):
            signal.pidfd_send_signal(self._held[pid], signal.SIGKILL)

    @staticmethod
    def _end(held: int) -> None:
        try:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(held, signal.SIGKILL)
            try:
                os.waitid(os.P_PIDFD, held, os.WEXITED)
            except ChildProcessError:  # not a child: readable once it ended (pidfd_open(2))
                ended = select.poll()
                ended.register(held, select.POLLIN)
                assert ended.poll(KILLED_END * 1000), (
                    f"killed, but not ended within {KILLED_END:g} s"
                )
        finally:
            os.close(held)

    def __enter__(self) -> Self:
        """Holds what is added, until the context ends."""
        return self

    def __exit__(self, *_: object) -> None:
        """Kills each process held, and waits for it."""
        self._ending.close()


def executable(path: Path, text: str) -> Path:
    """A program at `path` that is `text`, its `#!` line first; returns `path`."""
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def shell_script(path: Path, commands: str) -> Path:
    """A program at `path` that runs `commands` in sh; returns `path`."""
    return executable(path, f"#!/bin/sh\n{commands}\n")


def process_state(pid: int) -> str:
    """The state of a process as /proc shows it, e.g. `S`, or `Z` for a zombie; empty once gone."""
    try:
        # The name before the state may be any bytes, as `processes._stat` reads it.
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return text.rpartition(")")[2].split()[0]
    except (OSError, IndexError):  # gone, also while read
        return ""


def says_signals(keeper: TmuxKeeper) -> bool:
    """Whether this tmux says which signal ended a pane, and when: 3.3 and later."""
    version = installation(keeper.binary).version
    return version is None or version >= (3, 3)


def tmux(
    keeper: TmuxKeeper, *args: str, config: str | None = "/dev/null", utf8: bool = False
) -> str:
    """Runs tmux on the socket of `keeper` as a user would, with `config` (None: that of tmux,
    `-f` left out) and `-u` if `utf8`; returns its output, failing the test unless it succeeds."""
    options = [*(["-u"] if utf8 else []), "-L", keeper.socket, *(["-f", config] if config else [])]
    result = subprocess.run(
        [keeper.binary, *options, *args],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    assert result.returncode == 0, f"tmux {args[0]} failed: {result.stderr}"
    return result.stdout


def kill_server(keeper: TmuxKeeper) -> bool:
    """Ends the tmux server of `keeper`, if one runs, leaving its socket as tmux does; returns
    whether one ran."""
    command = [keeper.binary, "-L", keeper.socket, "kill-server"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def keeper_like(
    keeper: TmuxKeeper,
    *,
    binary: str | None = None,
    history_limit: int | None = None,
    detect_user_manager: Callable[[], UserManager | None] = lambda: None,
    timeout: float | None = None,
) -> TmuxKeeper:
    """Another Keeper on the socket and config file of `keeper`, without systemd unless
    `detect_user_manager` finds it; the rest as `keeper`, but for what is given."""
    return TmuxKeeper(
        binary=binary or keeper.binary,
        socket=keeper.socket,
        config_file=keeper.config_file,
        history_limit=keeper.history_limit if history_limit is None else history_limit,
        detect_user_manager=detect_user_manager,
        timeout=keeper.timeout if timeout is None else timeout,
    )


def stored(paths: Paths) -> dict[str, terminal_states.TerminalState]:
    """The Terminals of this Machine as stored, by name."""
    with read_session(paths) as session:
        return {state.name: state for state in terminal_states.on_this_machine(session)}


def everything(keeper: TmuxKeeper, name: str) -> str:
    """What the pane of a Terminal shows, its scrollback included."""
    return tmux(keeper, "capture-pane", "-p", "-J", "-S", "-", "-t", f"={name}:")


def prompted(keeper: TmuxKeeper, name: str) -> None:
    """Waits for the prompt of its shell: keys typed while its profile runs may be lost."""
    eventually(lambda: everything(keeper, name).rstrip().endswith("$"))
