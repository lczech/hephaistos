"""Processes of this Machine, as the OS shows them."""

import contextlib
import logging
import os
import re
import select
import signal
import subprocess
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from hephaistos.core.utils import logs

log = logging.getLogger(__name__)

PS = "ps"
TIMEOUT = 10.0  # seconds; ps only reads the kernel, so only a hung one takes long
_WARNED: set[tuple[str, str]] = set()  # each ps command and how it failed, warned of once


def _warn_once(ps: str, how: str, message: str, *args: object) -> None:
    if (ps, how) not in _WARNED:
        _WARNED.add((ps, how))
        log.warning(message, *args)


class CommandError(Exception):
    """A command that did not start, or did not end within its timeout; says why, as Python does.

    `missing` where its program is not there, `timed_out` where it did not end in time.
    """

    def __init__(self, error: OSError | subprocess.SubprocessError) -> None:
        """From what `subprocess.run` raised."""
        super().__init__(str(error))
        self.missing = isinstance(error, FileNotFoundError)
        self.timed_out = isinstance(error, subprocess.TimeoutExpired)


def run(
    command: Sequence[str], *, timeout: float, errors: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs `command`, never through a shell, its output read as text, by `errors` if given.

    Its exit code is not checked (`failure_text`); raises CommandError where it does not start,
    or does not end within `timeout` seconds, after which it is killed.
    """
    try:
        return subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            command, capture_output=True, text=True, errors=errors, check=False, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise CommandError(error) from None


def failure_text(result: subprocess.CompletedProcess[str]) -> str:
    """Why a command failed: what it wrote on stderr, else its exit code, as `exit code 1`."""
    return result.stderr.strip() or f"exit code {result.returncode}"


def foreground_groups(pids: Collection[int], *, ps: str = PS) -> dict[int, int]:
    """The process group in the foreground of the terminal of each process in `pids`, by pid.

    One `ps` for all, by its `tpgid`, which procps on Linux and the ps of BSD and macOS both
    give. A process gone meanwhile, or without a terminal, is left out; all are where ps is
    missing or fails, which is logged once for each way.
    """
    if not pids:
        return {}
    listed = ",".join(str(pid) for pid in sorted(set(pids)))
    command = [ps, "-o", "pid=,tpgid=", "-p", listed]
    try:
        result = run(command, timeout=TIMEOUT)
    except CommandError as error:
        if error.missing:
            _warn_once(
                ps, "missing", "%s is missing: which program runs in each terminal is unknown", ps
            )
        else:
            _warn_once(ps, "failed", "%s failed: %s", ps, error)
        return {}
    # procps exits with 1, saying nothing, where it finds none of them; a message on stderr says
    # it failed, which still leaves what it listed.
    if result.returncode != 0 and (message := result.stderr.strip()):
        why = message[: logs.QUOTED]
        _warn_once(ps, "status", "%s failed with status %d: %r", ps, result.returncode, why)
    groups: dict[int, int] = {}
    for line in result.stdout.splitlines():
        try:
            pid, group = (int(field) for field in line.split())
        except ValueError:  # not two numbers
            continue
        if pid in pids and group > 0:  # `-1` for one without a terminal
            groups[pid] = group
    return groups


#: Where Linux shows each process: its environment, parent, cgroup and program.
PROC = Path("/proc")


@dataclass(frozen=True)
class Process:
    """A process of this Machine, and the name of its program, e.g. `python3`."""

    pid: int
    name: str


def program_name(argument: str) -> str:
    """The name of a program as tmux gives it from the first argument of its process.

    As `parse_window_name` of tmux: without quotes, `exec `, leading spaces and dashes (`-bash`
    of a login shell), what follows a space, and what ends it that is neither a letter, a digit
    nor punctuation of ASCII; a path, by its last part.
    """
    name = argument.removeprefix('"').partition('"')[0].removeprefix("exec ")
    name = name.lstrip(" -").partition(" ")[0]
    while len(name) > 1 and not _graphic(name[-1]):
        name = name[:-1]
    return Path(name).name if name.startswith("/") else name


def _graphic(character: str) -> bool:
    """Whether `character` is a letter, a digit or punctuation of ASCII, as `isgraph` of C."""
    return character.isascii() and character.isprintable() and character != " "


def _name(proc: Path, pid: int) -> str | None:
    """The name of the program of a process, as tmux names that of a pane; None once gone.

    By its first argument (`/proc/<pid>/cmdline`), as tmux reads it (`osdep_get_name`), so that a
    script started by its `#!` line is named by its interpreter, e.g. `python3`, as tmux shows
    it; by the name the kernel keeps (`/proc/<pid>/comm`, at most 15 characters) where it has
    none, e.g. a kernel thread, or one that cleared its arguments.
    """
    directory = proc / str(pid)
    try:
        first = (directory / "cmdline").read_bytes().partition(b"\0")[0]
        if first:
            return program_name(first.decode(errors="replace"))
        return (directory / "comm").read_text(errors="replace").strip()
    except OSError:  # gone meanwhile
        return None


def named(pids: Iterable[int], *, proc: Path = PROC) -> list[Process]:
    """The processes in `pids` with the names of their programs, by pid; those gone left out.

    Named as tmux names the program of a pane; on Linux only.
    """
    return [
        Process(pid, name) for pid in sorted(set(pids)) if (name := _name(proc, pid)) is not None
    ]


def _parent(proc: Path, pid: int) -> int | None:
    """The parent of a process, from `/proc/<pid>/stat`, whose name ends at the last `)`."""
    try:
        text = (proc / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    fields = text.rpartition(")")[2].split()
    return int(fields[1]) if len(fields) > 1 and fields[1].isdecimal() else None


def _spared(pid: int, spared: Collection[int], parent: Callable[[int], int | None]) -> bool:
    """Whether a process is one of `spared`, or descends from one, by the `parent` of each."""
    seen: set[int] = set()
    current: int | None = pid
    while current is not None and current > 0 and current not in seen:
        if current in spared:
            return True
        seen.add(current)
        current = parent(current)
    return False


def _with_own(spared: Collection[int]) -> set[int]:
    return {os.getpid(), *spared}


def apart_from(pids: Iterable[int], spared: Collection[int], *, proc: Path = PROC) -> list[int]:
    """The processes in `pids`, by pid, but this process, those in `spared`, and what they started.

    What they started counts while it is their descendant: one whose parent ended, e.g. a job
    left by a shell that exited, belongs to the process that took it as its child. On Linux only.
    """
    never = _with_own(spared)
    return [
        pid
        for pid in sorted(set(pids))
        if not _spared(pid, never, lambda each: _parent(proc, each))
    ]


def with_variable(
    variable: str,
    value: str,
    *,
    spared: Collection[int] = (),
    proc: Path = PROC,
    ps: str = PS,
) -> list[Process]:
    """The processes of this user whose environment sets `variable` to `value`, by pid.

    As the OS shows their environment: as each started, or as it set it before it executed its
    program; a process may still overwrite that memory, e.g. to change its title, or replace it
    (`PR_SET_MM_ENV_START`), which hides it from this look.
    Not this process, those in `spared`, nor their descendants (`apart_from`), e.g. the tmux
    clients of a Daemon started where `variable` is set. On Linux by `/proc/<pid>/environ`, which
    only the processes of this user show; elsewhere by `ps -E` (macOS, not checked yet).
    A zombie shows no environment, so it is left out.
    """
    if (proc / "self" / "environ").exists():
        return _with_variable_in_proc(variable, value, _with_own(spared), proc)
    return _with_variable_by_ps(variable, value, _with_own(spared), ps)


def _has_variable(proc: Path, pid: int, pair: bytes) -> bool:
    try:
        environment = (proc / str(pid) / "environ").read_bytes()
    except OSError:  # gone, or of another user
        return False
    return pair in environment.split(b"\0")


def _with_variable_in_proc(
    variable: str, value: str, spared: Collection[int], proc: Path
) -> list[Process]:
    pair = os.fsencode(f"{variable}={value}")
    pids = [
        pid
        for entry in proc.iterdir()
        if entry.name.isdecimal()
        and _has_variable(proc, pid := int(entry.name), pair)
        and not _spared(pid, spared, lambda each: _parent(proc, each))
    ]
    return named(pids, proc=proc)


def _with_variable_by_ps(
    variable: str, value: str, spared: Collection[int], ps: str
) -> list[Process]:
    """By `ps -E`, which BSD and macOS have: it adds the environment to the command shown.

    Not checked on macOS yet. The pair counts as a word of that text, so a value with spaces
    is not found. A process descends from one in `spared` by the parents of the processes it
    lists, those of this user.
    """
    listed = _ps(ps, "-E", "-ww", "-x", "-U", str(os.getuid()), "-o", "pid=,ppid=,command=")
    word = re.compile(rf"(?:^|\s){re.escape(variable)}={re.escape(value)}(?:\s|$)")
    parents: dict[int, int] = {}
    setting: list[int] = []
    for line in listed.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdecimal() and fields[1].isdecimal():  # noqa: PLR2004 - the three asked for
            pid = int(fields[0])
            parents[pid] = int(fields[1])
            if word.search(fields[2]):
                setting.append(pid)
    pids = [pid for pid in setting if not _spared(pid, spared, parents.get)]
    if not pids:
        return []
    names = _ps(ps, "-o", "pid=,comm=", "-p", ",".join(map(str, sorted(pids))))
    found: list[Process] = []
    for line in names.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        if pid_text.isdecimal() and int(pid_text) in pids:
            found.append(Process(int(pid_text), Path(command.strip()).name))
    return sorted(found, key=lambda each: each.pid)


def _ps(ps: str, *args: str) -> str:
    """What ps prints; empty where it is missing or fails, which is logged once for each way."""
    try:
        result = run([ps, *args], timeout=TIMEOUT, errors="replace")
    except CommandError as error:
        if error.missing:
            _warn_once(
                ps, "missing", "%s is missing: processes left in terminals are not found", ps
            )
        else:
            _warn_once(ps, "failed", "%s failed: %s", ps, error)
        return ""
    if result.returncode != 0 and (message := result.stderr.strip()):
        _warn_once(
            ps,
            "status",
            "%s failed with status %d: %r",
            ps,
            result.returncode,
            message[: logs.QUOTED],
        )
    return result.stdout


class Held:
    """Processes held as they were when found, in a context, so that `kill` reaches no other.

    Those in `pids` for which `still` holds once held, e.g. still in a scope. On Linux by a pidfd
    each (pidfd_open(2)), so that a signal never reaches a process that started since with the ID
    of one that ended; elsewhere by its ID, unchecked, as nothing holds it then. One gone already
    is left out; so is one that ended while `still` looked, as it may have looked at a process
    that took its ID since.
    """

    def __init__(self, pids: Iterable[int], still: Callable[[int], bool]) -> None:
        """Holds each process in `pids` for which `still` holds once held."""
        self._held: dict[int, int | None] = {}  # each pid, and its pidfd if any
        try:
            for pid in pids:
                try:
                    descriptor = os.pidfd_open(pid) if hasattr(os, "pidfd_open") else None
                except OSError:  # gone meanwhile
                    continue
                if descriptor is None or (still(pid) and not ended(descriptor)):
                    self._held[pid] = descriptor
                else:
                    os.close(descriptor)
        except BaseException:
            self.close()
            raise

    @property
    def pids(self) -> list[int]:
        """The processes held, by pid."""
        return list(self._held)

    def kill(self) -> None:
        """SIGKILL for each process held; best effort: one gone, or of another user, is left."""
        for pid, descriptor in self._held.items():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if descriptor is None:
                    os.kill(pid, signal.SIGKILL)
                else:
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)

    def close(self) -> None:
        """Lets the processes go: none is held any more."""
        for descriptor in self._held.values():
            if descriptor is not None:
                os.close(descriptor)
        self._held = {}

    def __enter__(self) -> Self:
        """The processes held, until the context ends."""
        return self

    def __exit__(self, *_: object) -> None:
        """Lets them go."""
        self.close()


def ended(pidfd: int) -> bool:
    """Whether the process held by `pidfd` ended: it is readable then (pidfd_open(2))."""
    polled = select.poll()
    polled.register(pidfd, select.POLLIN)
    return bool(polled.poll(0))


def has_variable(pid: int, variable: str, value: str, *, proc: Path = PROC) -> bool:
    """Whether the environment of a process sets `variable` to `value`, as `with_variable` finds.

    On Linux only; False for one gone, or of another user.
    """
    return _has_variable(proc, pid, os.fsencode(f"{variable}={value}"))
