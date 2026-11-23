"""Processes of this Machine, as the OS shows them."""

import contextlib
import logging
import os
import re
import signal
import subprocess
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

from hephaistos.core.utils import logs

log = logging.getLogger(__name__)

PS = "ps"
TIMEOUT = 10.0  # seconds; ps only reads the kernel, so only a hung one takes long
_WARNED: set[tuple[str, str]] = set()  # each ps command and how it failed, warned of once


def _warn_once(ps: str, how: str, message: str, *args: object) -> None:
    if (ps, how) not in _WARNED:
        _WARNED.add((ps, how))
        log.warning(message, *args)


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
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            command, capture_output=True, text=True, check=False, timeout=TIMEOUT
        )
    except FileNotFoundError:
        _warn_once(
            ps, "missing", "%s is missing: which program runs in each terminal is unknown", ps
        )
        return {}
    except (OSError, subprocess.TimeoutExpired) as error:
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


#: Where Linux shows each process: its environment, parent and name.
PROC = Path("/proc")


@dataclass(frozen=True)
class Process:
    """A process of this Machine, and the name of its program, e.g. `python3`."""

    pid: int
    name: str


def named(pids: Iterable[int], *, proc: Path = PROC) -> list[Process]:
    """The processes in `pids` with the names of their programs, by pid; those gone left out.

    By `/proc/<pid>/comm`, the name the kernel keeps, at most 15 characters, as `ps -o comm`
    shows it; on Linux only.
    """
    found: list[Process] = []
    for pid in sorted(set(pids)):
        try:
            name = (proc / str(pid) / "comm").read_text(errors="replace").strip()
        except OSError:  # gone meanwhile
            continue
        found.append(Process(pid, name))
    return found


def with_variable(variable: str, value: str, *, proc: Path = PROC, ps: str = PS) -> list[Process]:
    """The processes of this user whose environment sets `variable` to `value`, by pid.

    As each started, or as it set them before it executed its program: a process cannot change
    what the OS shows of its environment after that. Not this process, nor its children, e.g.
    the tmux clients of a Daemon started where `variable` is set. On Linux by `/proc/<pid>/environ`,
    which only the processes of this user show; elsewhere by `ps -E` (macOS, not checked yet).
    A zombie shows no environment, so it is left out.
    """
    if (proc / "self" / "environ").exists():
        return _with_variable_in_proc(variable, value, proc)
    return _with_variable_by_ps(variable, value, ps)


def _parent(proc: Path, pid: int) -> int | None:
    """The parent of a process, from `/proc/<pid>/stat`, whose name ends at the last `)`."""
    try:
        text = (proc / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    fields = text.rpartition(")")[2].split()
    return int(fields[1]) if len(fields) > 1 and fields[1].isdecimal() else None


def _has_variable(proc: Path, pid: int, pair: bytes) -> bool:
    try:
        environment = (proc / str(pid) / "environ").read_bytes()
    except OSError:  # gone, or of another user
        return False
    return pair in environment.split(b"\0")


def _with_variable_in_proc(variable: str, value: str, proc: Path) -> list[Process]:
    pair = os.fsencode(f"{variable}={value}")
    own = os.getpid()
    pids = [
        pid
        for entry in proc.iterdir()
        if entry.name.isdecimal()
        and (pid := int(entry.name)) != own
        and _has_variable(proc, pid, pair)
        and _parent(proc, pid) != own
    ]
    return named(pids, proc=proc)


def _with_variable_by_ps(variable: str, value: str, ps: str) -> list[Process]:
    """By `ps -E`, which BSD and macOS have: it adds the environment to the command shown.

    Not checked on macOS yet. The pair counts as a word of that text, so a value with spaces
    is not found.
    """
    listed = _ps(ps, "-E", "-ww", "-x", "-U", str(os.getuid()), "-o", "pid=,ppid=,command=")
    word = re.compile(rf"(?:^|\s){re.escape(variable)}={re.escape(value)}(?:\s|$)")
    own = os.getpid()
    pids: list[int] = []
    for line in listed.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdecimal() and fields[1].isdecimal():  # noqa: PLR2004 - the three asked for
            pid, parent = int(fields[0]), int(fields[1])
            if own not in (pid, parent) and word.search(fields[2]):
                pids.append(pid)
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
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [ps, *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=TIMEOUT,
        )
    except FileNotFoundError:
        _warn_once(ps, "missing", "%s is missing: processes left in terminals are not found", ps)
        return ""
    except (OSError, subprocess.TimeoutExpired) as error:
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


def kill_with_variable(
    variable: str, value: str, *, proc: Path = PROC, ps: str = PS
) -> list[Process]:
    """SIGKILL for the processes that `with_variable` finds; returns them.

    On Linux each by a pidfd, checked again once open, so that a process that ended since and
    whose ID another took is never hit; elsewhere by its ID.
    """
    found = with_variable(variable, value, proc=proc, ps=ps)
    pair = os.fsencode(f"{variable}={value}")
    for process in found:
        if not hasattr(os, "pidfd_open"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(process.pid, signal.SIGKILL)
            continue
        try:
            descriptor = os.pidfd_open(process.pid)
        except OSError:  # gone meanwhile
            continue
        try:
            if _has_variable(proc, process.pid, pair):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)
    return found
