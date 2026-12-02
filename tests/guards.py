"""What keeps the tests away from the real files and Daemon of the user, and from other Machines:
the checks of `conftest.py`."""

import contextlib
import ipaddress
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from multiprocessing import resource_tracker
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, cast, override

import pytest

from hephaistos.core import config
from hephaistos.core.terminals.tmux import DEFAULT_SOCKET, TmuxKeeper, socket_name
from hephaistos.core.utils import processes
from hephaistos.core.utils.paths import DATABASE_NAME, HOME_VARIABLE, PATH_VARIABLES, Paths
from hephaistos.core.utils.text import NotUTF8Error
from hephaistos.daemon import unit
from hephaistos.desktop import entry

#: The variables that lead to the files of the user, which each test sets.
HOMES = ("HOME", HOME_VARIABLE)
#: Those that lead there where set to an absolute path; else the Core takes those under HOME.
XDG = PATH_VARIABLES[1:]
DATABASE = "the database"
DESKTOP_ENTRY = "the desktop entry"


def homes(env: Mapping[str, str]) -> dict[str, str | None]:
    """The values of HOMES and XDG in `env`, and the database and desktop entry that the Core
    would use with it."""
    found: dict[str, str | None] = {name: env.get(name) for name in HOMES}
    found |= {name: value for name in XDG if (value := env.get(name)) and Path(value).is_absolute()}
    # The Core refuses directories that are not UTF-8, so it reaches no database there.
    with contextlib.suppress(NotUTF8Error):
        found[DATABASE] = str(Paths.from_environment(env).database)
    found[DESKTOP_ENTRY] = str(entry.Files.from_environment(env).entry)
    return found


#: Those as the tests found them, once conftest.py imported this: the real ones.
REAL = {name: Path(value).resolve() for name, value in homes(os.environ).items() if value}


def unguarded(base: Path, env: Mapping[str, str] = os.environ) -> list[str]:
    """Why `env` may lead a test to the real files: unless HOME, HEPHAISTOS_HOME, the XDG
    directories set, the database and the desktop entry are in `base`, the temporary directory of
    pytest, and none is the real one.

    A relative path counts from the current directory; where that is gone, it leads nowhere.
    """
    found: list[str] = []
    for name, value in homes(env).items():
        if value is None:
            found.append(f"{name} is not set: a test could reach the real files")
            continue
        try:
            path = Path(value).resolve()
        except FileNotFoundError:  # relative, in a current directory that is gone
            continue
        if path == REAL.get(name):
            found.append(f"{name} is {value}, the real one")
        elif not path.is_relative_to(base):
            found.append(
                f"{name} is {value}, not in {base}, the temporary directory of pytest:"
                " a test could reach the real files"
            )
    return found


#: The tools of the user that the tests reach in a stand-in that fails: their services.
FAILING = ("systemctl", "loginctl")


def failing_tools() -> Path:
    """The directory of the FAILING stand-ins, first on PATH in each test (`guarded`)."""
    found = Path(os.environ["PATH"].split(os.pathsep)[0])
    assert all((found / name).exists() for name in FAILING)
    return found


@dataclass(frozen=True)
class Places:
    """Where the files of hephaistos are, which the audit hook keeps from the tests: real paths;
    the sockets of the real tmux servers, also real paths, and the ports of the real Daemon,
    which no test reaches."""

    directories: tuple[str, ...]  # nothing in them is written
    files: frozenset[str]  # nor are these
    databases: frozenset[str]  # nor even opened, also to read
    sockets: frozenset[str] = frozenset()
    ports: frozenset[int] = frozenset()
    #: The file of each of `databases` that exists, by device and inode (`_identity`).
    database_files: frozenset[tuple[int, int]] = frozenset()


def _real(path: Path) -> str:
    return os.path.realpath(path)


def _identity(path: str | bytes) -> tuple[int, int] | None:
    """The device and inode of the file that the path `path` leads to; None where none."""
    try:
        found = Path(os.fsdecode(path)).stat()
    except (OSError, ValueError):  # e.g. gone, or a null byte in it
        return None
    return found.st_dev, found.st_ino


def _inside(path: str, directory: str) -> bool:
    """Whether `path` is below `directory`, both real."""
    return path.startswith(directory + os.sep)


#: The socket of a tmux server started without `-L`, as tmux(1) names it.
TMUX_DEFAULT = "default"
#: The port where the Server of the real Daemon listens by default; the tests start theirs on
#: others.
DAEMON_PORT = config.DEFAULTS.server.port


def _ports(found: list[Paths]) -> frozenset[int]:
    """The ports where the Server of the real Daemon may listen: by default, and as the config
    in each of `found` sets it, with the setting variables of this environment and without,
    as the Daemon may run without them; those that cannot be read are left out."""
    without = {k: v for k, v in os.environ.items() if not k.startswith(config.PREFIX)}
    ports = {DAEMON_PORT}
    for paths in found:
        for env in (os.environ, without):
            try:
                ports.add(config.load(paths.config_dir, env=env).settings.server.port)
            except (config.ConfigError, OSError):
                continue
    return frozenset(ports)


def _keeper(socket: str) -> TmuxKeeper:
    """A Keeper on `socket`, for where it is: one that runs nothing."""
    return TmuxKeeper(binary="tmux", socket=socket, config_file=Path(os.devnull), history_limit=0)


def real_places() -> Places:
    """Those of the user, as the environment of this process says, and `daemon install` and
    `desktop install` would write them.

    The directories of the config, data and state as `Paths` gives them, of all Machines, as setup
    creates them with their parents: under HEPHAISTOS_HOME if set, and the XDG ones, which the
    Daemon of the user may use instead. The directory of the systemd user unit, and the launcher
    entry and its icon. The sockets of tmux, where a Keeper finds them: that of the Daemon by
    default, also as named under HEPHAISTOS_HOME, and the default one of tmux. The ports of the
    real Daemon (`_ports`).
    """
    found = [Paths.from_environment(os.environ)]
    if HOME_VARIABLE in os.environ:
        found.append(
            Paths.from_environment({k: v for k, v in os.environ.items() if k != HOME_VARIABLE})
        )
    launcher = entry.Files.from_environment(os.environ)
    databases = frozenset(_real(paths.database) for paths in found)
    directories = {
        _real(directory)
        for paths in found
        for directory in (paths.config_dir, paths.data_dir.parent, paths.state_dir.parent)
    }
    directories.add(_real(unit.unit_file().parent))
    return Places(
        directories=tuple(
            sorted(f for f in directories if not any(_inside(f, o) for o in directories))
        ),
        files=frozenset({_real(launcher.entry), _real(launcher.icon)}),
        databases=databases,
        sockets=frozenset(
            _real(_keeper(name).socket_path)
            for name in (DEFAULT_SOCKET, socket_name("auto"), TMUX_DEFAULT)
        ),
        ports=_ports(found),
        database_files=frozenset(filter(None, map(_identity, databases))),
    )


#: Those of the user, recorded as conftest.py imports this, before any test changed the
#: environment: what the audit hook keeps, whatever a test makes of this name.
PLACES = real_places()


class RefusedError(Exception):
    """A test reached the real files or Daemon of hephaistos, or another Machine, which the audit
    hook refused.

    Not an OSError, which code under test may catch and pass over.
    """


#: Flags of `open` that write, or create.
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class Named(NamedTuple):
    """Where a path is in the arguments of an audit event, and its `dir_fd`, if any; `entry`
    where the event changes the entry of that path in its directory, not only what it leads to."""

    at: int
    dir_fd: int | None
    entry: bool = False


#: The audit events that change a path, from https://docs.python.org/3/library/audit_events.html,
#: with where in their arguments each such path is. `open` writes only by its flags;
#: `os.rename` is also that of `os.replace`, `os.remove` that of `os.unlink`. Those that copy or
#: move (`shutil.copyfile`, `shutil.move`) open, rename or remove, each an event below;
#: `os.mkfifo` and `os.mknod` raise none.
CHANGES: Mapping[str, tuple[Named, ...]] = MappingProxyType(
    {
        "os.mkdir": (Named(0, 2),),
        "os.remove": (Named(0, 1, entry=True),),
        "os.rmdir": (Named(0, 1, entry=True),),
        "os.rename": (Named(0, 2, entry=True), Named(1, 3, entry=True)),
        # A link to a real file would let it be written elsewhere.
        "os.link": (Named(0, 2), Named(1, 3, entry=True)),
        # One to a real path is resolved where written through.
        "os.symlink": (Named(1, 2, entry=True),),
        "os.chmod": (Named(0, 2),),
        "os.chown": (Named(0, 3),),
        "os.utime": (Named(0, 3),),
        "os.truncate": (Named(0, None),),
        "os.chflags": (Named(0, None),),
        "os.setxattr": (Named(0, None),),
        "os.removexattr": (Named(0, None),),
        "shutil.rmtree": (Named(0, 1, entry=True),),
    }
)

#: The audit events that reach a socket at an address: the second of their arguments.
SENDING = frozenset({"socket.connect", "socket.sendto", "socket.sendmsg"})
WATCHED = frozenset({"open", "sqlite3.connect", *CHANGES, *SENDING})


def _where(path: object, dir_fd: object = None, *, entry: bool = False) -> str | None:
    """The real path `path` names, relative to `dir_fd` if given; None where unknown. As an
    `entry`, that of the entry itself in its real directory: a symlink, not what it leads to.

    A file descriptor names what was opened before, so checked then. A `dir_fd` is resolved
    where `/proc` shows it, on Linux: e.g. `shutil.rmtree` removes in a directory by one, after its
    own event named that directory.
    """
    if isinstance(path, int) or not isinstance(path, str | bytes | os.PathLike):
        return None
    name = Path(os.fsdecode(os.fspath(path)))
    if not name.is_absolute() and isinstance(dir_fd, int) and dir_fd >= 0:
        try:
            name = Path(f"/proc/self/fd/{dir_fd}").readlink() / name
        except OSError:
            return None
    try:
        if entry and name.name not in ("", ".", ".."):
            return str(Path(os.path.realpath(name.parent)) / name.name)
        return os.path.realpath(name)
    except OSError:  # relative, in a current directory that is gone
        return None


#: What `sqlite3.connect` opens in no file.
IN_MEMORY = frozenset({"", ":memory:"})


def _database(name: object) -> str | None:
    """The path that `sqlite3.connect` opens, also as bytes, or as a `file:` URI; None for a
    database in memory."""
    if isinstance(name, bytes):
        name = os.fsdecode(name)
    if isinstance(name, str) and name.startswith("file:"):
        name = urllib.parse.unquote(urllib.parse.urlsplit(name).path)
    return None if name in IN_MEMORY else _where(name)


def _written(path: str | None, places: Places, *, entry: bool = False) -> str | None:
    """What `path` is of `places`, which no test writes, e.g. `a real file`; None if neither.
    As an `entry`, also a directory above them, which moving or removing would take along."""
    if path is None:
        return None
    if path in places.files or path in places.databases:
        return "a real file of hephaistos"
    if any(path == directory or _inside(path, directory) for directory in places.directories):
        return "in a real directory of hephaistos"
    if entry and any(
        _inside(place, path) for place in (*places.directories, *places.files, *places.databases)
    ):
        return "above the real files of hephaistos"
    return None


def _opened(path: object, flags: object, places: Places, writes: int) -> tuple[str, str] | None:
    """What `open` reaches of `places`: by `writes`, flags that write, else the database.

    The database by the file it leads to, also through a symlink of another name: by a stat,
    cheaper than resolving the path, as most events are opens to read. One made after PLACES,
    by its name alone.
    """
    if isinstance(flags, int) and flags & writes:
        found = _where(path)
        return None if (what := _written(found, places)) is None else (str(found), what)
    if not isinstance(path, str | bytes):
        return None
    if _identity(path) in places.database_files or (
        os.fsdecode(path).endswith(DATABASE_NAME) and _where(path) in places.databases
    ):
        return str(_where(path)), "the real database of hephaistos"
    return None


def _connected(name: object, places: Places) -> tuple[str, str] | None:
    """What `sqlite3.connect` reaches of `places`: any database in a real directory."""
    found = _database(name)
    if found in places.databases:
        return str(found), "the real database of hephaistos"
    return None if (what := _written(found, places)) is None else (str(found), what)


def _local(host: object) -> bool:
    """Whether `host` is this Machine: a loopback address, `localhost`, or none, which reaches
    this Machine too. Not a name to resolve, which a test does not need."""
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return False
    if host == "" or host.lower().rstrip(".") == "localhost":
        return True
    try:
        found = ipaddress.ip_address(host)
    except ValueError:  # a name
        return False
    if isinstance(found, ipaddress.IPv6Address) and found.ipv4_mapped is not None:
        found = found.ipv4_mapped
    return found.is_loopback or found.is_unspecified


def _sent(sock: object, address: object, places: Places) -> tuple[str, str] | None:
    """What a socket reaches at `address` that no test does: another Machine, the port of the
    real Daemon on this one, or the socket of a real tmux server."""
    family = getattr(sock, "family", None)
    if family == socket.AF_UNIX:
        # An abstract address, which starts with a null byte (unix(7)), names no file.
        if (
            isinstance(address, str | bytes)
            and address[:1] not in ("\0", b"\0")
            and (path := _where(address)) in places.sockets
        ):
            return path, "a real tmux server"
        return None
    if family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return None  # e.g. sent on a socket connected before
    host, at = cast("tuple[object, ...]", address)[:2]
    shown = f"[{host}]:{at}" if family == socket.AF_INET6 else f"{host}:{at}"
    if not _local(host):
        return shown, "another machine"
    if at in places.ports:
        return shown, "the port of the real daemon of hephaistos"
    return None


def _refusal(
    event: str,
    args: tuple[object, ...],
    places: Places,
    *,
    changes: Mapping[str, tuple[Named, ...]] = CHANGES,
    writes: int = WRITES,
) -> tuple[str, str] | None:
    """The path that the audit event `event` of WATCHED reaches of `places`, and what it is
    there; None where it reaches none.

    By the rules as this module defines them, which a test that rebinds their names leaves so.
    """
    if event == "open":
        return _opened(args[0], args[2], places, writes)
    if event == "sqlite3.connect":
        return _connected(args[0], places)
    if (named_paths := changes.get(event)) is None:  # one of SENDING
        return _sent(args[0], args[1], places)
    for named in named_paths:
        dir_fd = None if named.dir_fd is None else args[named.dir_fd]
        # The entry first, then where it leads: removing a symlink to a real file is refused too.
        for as_entry in (True, False) if named.entry else (False,):
            found = _where(args[named.at], dir_fd, entry=as_entry)
            if (what := _written(found, places, entry=as_entry)) is not None:
                return str(found), what
    return None


def _guard(places: Places) -> Callable[[], list[str]]:
    """Adds the audit hook that keeps the tests from `places`; returns what takes the refusals
    it recorded since last asked.

    The hook refuses, raising RefusedError, what changes the real files of hephaistos or a
    directory above them, any open of the real database, any SQLite database in a real
    directory, and what reaches another Machine, the port of the real Daemon or a real tmux server
    (`_refusal`). It holds `places`, its rules and what it refused, so
    that no test changes them by a name of this module. An audit hook (`sys.addaudithook`), which
    no test can remove, called in every thread for every event: so it returns at once for those
    it does not watch. Not in subprocesses, which the checks of conftest.py look at by their
    environment.
    """
    refusals: list[str] = []  # until a check of conftest.py reports them: also those caught
    watched, refusal = WATCHED, _refusal

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event not in watched or (found := refusal(event, args, places)) is None:
            return
        path, what = found
        message = f"{event} {path}: {what}, which no test reaches"
        refusals.append(message)
        raise RefusedError(message)

    def refused() -> list[str]:
        found = refusals[:]
        del refusals[: len(found)]
        return found

    sys.addaudithook(audit)
    return refused


#: What the audit hook refused since last asked; once, as conftest.py imports this.
refused = _guard(PLACES)


def fail(report: pytest.TestReport, why: str) -> None:
    """Makes `report` fail, saying `why`; next to its own failure if it failed already."""
    if report.failed:
        report.sections.append(("guards", why))
        return
    report.outcome = "failed"
    report.longrepr = why
    if hasattr(report, "wasxfail"):
        del report.wasxfail


#: Set in the environment of pytest for each run, so that each process a test starts inherits it,
#: unless given an environment of its own. Not HEPHAISTOS_…, which `config show` counts as an
#: unknown setting.
RUN_VARIABLE = "PYTEST_HEPHAISTOS_RUN"
#: Seconds the processes a run leaves get to end, as one killed last may not have ended yet.
LEFTOVERS_END = 5.0


#: What each process a test starts takes from the environment of the test, whatever else its
#: environment holds: where the files are, and the name of the run.
TESTED = (*HOMES, *XDG, RUN_VARIABLE)


class Tested(Mapping[str, str]):
    """An environment of its own, e.g. that of the systemd user manager, with the variables of
    TESTED as this process has them as each is read, so as the test has them as it starts a
    process; those it does not set are left out."""

    def __init__(self, base: Mapping[str, str]) -> None:
        """`base`, without the variables of TESTED."""
        self._base = {name: value for name, value in base.items() if name not in TESTED}

    @override
    def __getitem__(self, name: str) -> str:
        """The value of `name`: of this process, for those of TESTED."""
        return os.environ[name] if name in TESTED else self._base[name]

    @override
    def __iter__(self) -> Iterator[str]:
        """The names set."""
        yield from self._base
        yield from (name for name in TESTED if name in os.environ)

    @override
    def __len__(self) -> int:
        """How many are set."""
        return len(self._base) + sum(name in os.environ for name in TESTED)


def start_run() -> str:
    """Names this run in the environment of pytest; returns the name."""
    run = str(uuid.uuid4())
    os.environ[RUN_VARIABLE] = run
    return run


def command(pid: int) -> str:
    """The command line of a process, as Linux shows it, else ps; empty once it is gone."""
    try:
        arguments = (processes.PROC / str(pid) / "cmdline").read_bytes().split(b"\0")[:-1]
    except FileNotFoundError:
        pass
    else:
        return shlex.join(os.fsdecode(argument) for argument in arguments)
    ps = [processes.PS, "-o", "command=", "-p", str(pid)]
    # Bytes not UTF-8 as surrogates, as `os.fsdecode` above keeps them.
    found = subprocess.run(
        ps, capture_output=True, encoding="utf-8", errors="surrogateescape", check=False
    )
    return found.stdout.strip()


def _resource_tracker() -> int | None:
    """The process of the resource tracker of multiprocessing, if it started: a child of this
    one, which ends with it. By the ID that multiprocessing keeps of it, which it does not
    document: none of its API names it."""
    tracker = resource_tracker._resource_tracker  # noqa: SLF001  # pyright: ignore[reportPrivateUsage] - see above
    found = getattr(tracker, "_pid", None)
    return found if isinstance(found, int) else None


def marked(run: str) -> list[int]:
    """The processes whose environment names the run `run`, by pid, but this process and the
    resource tracker of multiprocessing: on Linux, also those this process started, which
    `processes.with_variable` spares; elsewhere, only the others."""
    if not (processes.PROC / "self" / "environ").exists():
        return [process.pid for process in processes.with_variable(RUN_VARIABLE, run)]
    spared = {os.getpid(), _resource_tracker()}
    return [
        pid
        for entry in processes.PROC.iterdir()
        if entry.name.isdecimal()
        and (pid := int(entry.name)) not in spared
        and processes.has_variable(pid, RUN_VARIABLE, run)
    ]


def leftovers(run: str) -> list[str]:
    """The processes left by the run `run`, by their IDs and command lines: those whose
    environment names it, once LEFTOVERS_END passed (`marked`).

    Also those that this process started, which run on as no test ended them.
    """
    until = time.monotonic() + LEFTOVERS_END
    while (found := marked(run)) and time.monotonic() < until:
        time.sleep(0.1)
    return [f"{pid} {command(pid)}" for pid in sorted(found)]
