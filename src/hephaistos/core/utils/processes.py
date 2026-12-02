"""Processes of this Machine, as the OS shows them."""

import collections
import contextlib
import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Collection, Generator, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from hephaistos.core.utils import logs, redaction

log = logging.getLogger(__name__)

PS = "ps"
TIMEOUT = 10.0  # seconds; ps only reads the kernel, so only a hung one takes long
# A process executing another program (execve) shows no environment until the program has one
# (`environ_read` in fs/proc/base.c), and /proc tells it from one whose environment is empty for
# good by nothing else: `env_start` and `env_end` in its stat may be equal meanwhile too. So one
# showing none is read again, for this long after a first look, after which it has none: as
# `env -i` leaves it, never of a Terminal. One executing for longer, e.g. loading from a hung
# network filesystem, is missed so, which is rare enough to be left; looked into after CI read
# an empty environment so (2026-11-30).
SETTLING = 0.1  # seconds
_WARNED: set[tuple[str, str]] = set()  # each ps command and how it failed, warned of once


def _warn_once(ps: str, how: str, message: str, *args: object) -> None:
    if (ps, how) not in _WARNED:
        _WARNED.add((ps, how))
        log.warning(message, *args)


class CommandError(Exception):
    """A command that did not start, did not end within its timeout, or printed what is not UTF-8.

    Says why, as Python does.
    `missing` where its program is not there, `timed_out` where it did not end in time.
    """

    def __init__(self, error: OSError | subprocess.SubprocessError | ValueError | str) -> None:
        """From what `subprocess` raised, or why we did not start the command."""
        super().__init__(str(error))
        self.missing = isinstance(error, FileNotFoundError)
        self.timed_out = isinstance(error, subprocess.TimeoutExpired)


STOP_GRACE = 5.0  # s: how long a process group has to end once asked (SIGTERM)
# s: how long once killed (SIGKILL): the kernel ends a process at once, unless it is stuck in a
# call, e.g. to a hung filesystem, which waiting longer rarely helps.
KILL_WAIT = 1.0


class Groups:
    """The process groups that this process started (`started`) and that still run.

    In memory, for this process only: its threads add and remove them under a lock, held only
    for that, never while a command starts, which may take long, e.g. its program on a hung
    filesystem; one that a signal handler of the main thread may take again (`RLock`), e.g.
    for `kill_all`. Once closed (`stop_all`, `kill_all`), no command starts any more, as this
    process is ending.
    """

    def __init__(self) -> None:
        """None yet."""
        self._lock = threading.RLock()
        self._running: set[subprocess.Popen[Any]] = set()
        # Those being stopped, by how many stops at once, e.g. a timeout and `stop_all`: also
        # once their context ended, as what their leader left may still run.
        self._ending: collections.Counter[subprocess.Popen[Any]] = collections.Counter()
        # Those that a stop left running, which another stop then does not wait for again.
        self._abandoned: weakref.WeakSet[subprocess.Popen[Any]] = weakref.WeakSet()
        self._closed = False
        self._killed = False

    def start(self, start: Callable[[], subprocess.Popen[Any]]) -> subprocess.Popen[Any]:
        """The process that `start` starts, leading its group, kept until `discard`.

        Raises CommandError once closed; also once it started, where the registry closed while
        it did, as the stop that closed it did not see it, after stopping it, or killing it
        after `kill_all`.
        """
        with self._lock:
            if self._closed:
                raise CommandError("this process is stopping")
        process = start()
        with self._lock:
            if not self._closed:
                self._running.add(process)
                return process
            killed = self._killed
        if killed:
            _signal([process], signal.SIGKILL)
        else:
            stop(process)
        _close_streams(process)
        raise CommandError("this process is stopping")

    def discard(self, process: subprocess.Popen[Any]) -> None:
        """Forgets `process`."""
        with self._lock:
            self._running.discard(process)

    @property
    def running(self) -> list[subprocess.Popen[Any]]:
        """The leaders of the groups kept."""
        with self._lock:
            return list(self._running)

    @contextlib.contextmanager
    def ending(self, processes: Collection[subprocess.Popen[Any]]) -> Generator[None]:
        """Keeps `processes` while they are being stopped, for `close` to find them."""
        with self._lock:
            self._ending.update(processes)
        try:
            yield
        finally:
            self._ended(processes)

    @contextlib.contextmanager
    def closing(self) -> Generator[list[subprocess.Popen[Any]]]:
        """Starts no command any more; the groups kept, and those being stopped.

        Kept as being stopped from the same step until the context ends, so that `close` finds
        them all meanwhile, also those whose context ends meanwhile.
        """
        with self._lock:
            self._closed = True
            processes = list(self._running | set(self._ending))
            self._ending.update(processes)
        try:
            yield processes
        finally:
            self._ended(processes)

    def _ended(self, processes: Collection[subprocess.Popen[Any]]) -> None:
        with self._lock:
            self._ending.subtract(processes)
            self._ending = +self._ending  # without those no longer being stopped

    def abandon(self, processes: Iterable[subprocess.Popen[Any]]) -> None:
        """Keeps that a stop left `processes` running, as it gave up waiting for them."""
        with self._lock:
            self._abandoned.update(processes)

    def abandoned(self, process: subprocess.Popen[Any]) -> bool:
        """Whether a stop left `process` running already."""
        with self._lock:
            return process in self._abandoned

    def close(self, *, killed: bool = False) -> list[subprocess.Popen[Any]]:
        """Starts no command any more; the groups kept, and those being stopped.

        With `killed`, kills those that started meanwhile.
        """
        with self._lock:
            self._closed = True
            self._killed = self._killed or killed
            return list(self._running | set(self._ending))


#: Those of this process; tests replace it for each test.
GROUPS = Groups()


@contextlib.contextmanager
def started(command: Sequence[str], **options: Any) -> Generator[subprocess.Popen[Any]]:  # noqa: ANN401 - those of Popen
    """Starts `command` as `subprocess.Popen` does with `options`, in a session of its own.

    Never through a shell. A session of its own gives it a process group of its own, which what
    it starts joins, and no terminal, on which a prompt would stop it until its timeout.
    Kept in GROUPS while in the context. On any exception, e.g. KeyboardInterrupt, which no
    longer reaches it from the terminal, or a timeout, the group is stopped (`stop`), also once
    its leader ended; on leaving the context otherwise, a group whose leader still runs is
    stopped, but what a leader that ended by itself left in its group is left alone, as a
    program may mean it to run on. Raises CommandError where it does not start, or where this
    process is ending (`stop_all`).
    """
    try:
        process = GROUPS.start(
            lambda: subprocess.Popen(command, start_new_session=True, **options)  # noqa: S603 - arguments are a list, never passed through a shell
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise CommandError(error) from None
    try:
        try:
            yield process
        except BaseException:
            stop(process)
            raise
        if process.poll() is None:
            stop(process)
    finally:
        GROUPS.discard(process)
        _close_streams(process)


def _close_streams(process: subprocess.Popen[Any]) -> None:
    """Closes the pipes of `process`, as Popen does on leaving its context.

    Popen then waits without end; one left running by `stop` is reaped later by `subprocess`.
    """
    for stream in (process.stdout, process.stderr, process.stdin):
        if stream is not None:
            with contextlib.suppress(BrokenPipeError):
                stream.close()


def stop(process: subprocess.Popen[Any], grace: float | None = None) -> None:
    """Stops the group that `process` leads (`started`), as `stop_all` does."""
    _end([process], grace)


def stop_all(grace: float | None = None) -> None:
    """Stops the groups of this process that still run, as it ends; starts no command after.

    Asked first (SIGTERM), on which git removes its lock files; up to `grace` seconds, by default
    STOP_GRACE, for each whole group to end, not only its leader; then killed (SIGKILL), and up
    to KILL_WAIT. A process stuck in a call to a hung filesystem ends only once that call
    returns: it is left, with a warning, so that the caller goes on; a later stop does not wait
    for it again.
    """
    with GROUPS.closing() as processes:
        _end(processes, grace)


def kill_all() -> None:
    """Kills the groups of this process that still run (SIGKILL), without waiting for them.

    For a process about to exit at once; starts no command after, and kills one that started
    meanwhile. One whose start began just before, in a thread that this process exits from
    before it ends, e.g. the main thread interrupted by a signal, escapes: accepted, as that
    takes a second signal within the few milliseconds of a start.
    """
    _signal(GROUPS.close(killed=True), signal.SIGKILL)


def _end(processes: Collection[subprocess.Popen[Any]], grace: float | None) -> None:
    processes = [process for process in processes if not GROUPS.abandoned(process)]
    with GROUPS.ending(processes):
        GROUPS.abandon(_ended(processes, STOP_GRACE if grace is None else grace))


def _ended(
    processes: Collection[subprocess.Popen[Any]], grace: float
) -> list[subprocess.Popen[Any]]:
    """Stops `processes` (`stop_all`); those left running, warned of."""
    left = _waited(_signal(processes, signal.SIGTERM), 0)
    if left:
        left = _waited(left, grace)
    if left:
        left = _waited(_signal(left, signal.SIGKILL), KILL_WAIT)
    for process in left:
        log.warning(
            "%s (process group %d) did not end within %g s of SIGKILL, e.g. in a call to a "
            "hung filesystem: it ends once that call returns",
            process.args,
            process.pid,
            KILL_WAIT,
        )
    return left


def _signal(
    processes: Iterable[subprocess.Popen[Any]], number: signal.Signals
) -> list[subprocess.Popen[Any]]:
    """Sends `number` to the group of each of `processes`; those whose group still runs."""
    sent: list[subprocess.Popen[Any]] = []
    for process in processes:
        try:
            os.killpg(process.pid, number)
        except ProcessLookupError:  # ended already
            continue
        except PermissionError:  # only processes of another user are left, e.g. after `sudo`
            continue
        sent.append(process)
    return sent


def _running(process: subprocess.Popen[Any]) -> bool:
    """Whether the group of `process` still runs: its leader not ended and reaped, or another.

    Once the leader is reaped, a group without members could take the same number as a new
    one, between this look and a signal: accepted, as the IDs of the whole Machine would have
    to wrap around in that moment.
    """
    if process.poll() is None:
        return True
    try:
        os.killpg(process.pid, 0)
    except (ProcessLookupError, PermissionError):  # as in `_signal`
        return False
    return True


def _waited(
    processes: Collection[subprocess.Popen[Any]], timeout: float
) -> list[subprocess.Popen[Any]]:
    """Those of `processes` whose group still runs after up to `timeout` seconds.

    By looking again and again, with a delay that grows to 50 ms, as `Popen.wait` does: no call
    waits for a group, whose processes are not all children of this one.
    """
    deadline = time.monotonic() + timeout
    delay = 0.0005
    while (left := [process for process in processes if _running(process)]) and (
        remaining := deadline - time.monotonic()
    ) > 0:
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)
        processes = left
    return left


def run(
    command: Sequence[str], *, timeout: float, errors: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs `command`, its output read as UTF-8, by `errors` if given, as `started` starts it.

    UTF-8 whatever the locale: systemctl, for one, prints the environment in the bytes it holds,
    which `scopes` takes for UTF-8 as it undoes their escapes.
    Its exit code is not checked (`failure_text`); raises CommandError where it does not start,
    or does not end within `timeout` seconds, after which it is stopped (`stop`).
    """
    with started(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors=errors,
    ) as process:
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise CommandError(error) from None  # stopped by `started`
        except UnicodeDecodeError as error:  # strict, unless `errors` says otherwise
            raise CommandError(f"{command[0]} printed what is not UTF-8: {error}") from None
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def signal_name(number: int | None) -> str | None:
    """The name of a signal on this Machine, e.g. `SIGTERM`; None for none, or a number unnamed."""
    if number is None:
        return None
    try:
        return signal.Signals(number).name
    except ValueError:
        return None


def failure_text(result: subprocess.CompletedProcess[str]) -> str:
    """Why a command failed: what it wrote on stderr, redacted, or its exit code: `exit code 1`."""
    return redaction.redacted(result.stderr.strip()) or f"exit code {result.returncode}"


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
            why = "%s not found: cannot determine which program runs in each terminal"
            _warn_once(ps, "missing", why, ps)
        else:
            _warn_once(ps, "failed", "%s failed: %s", ps, error)
        return {}
    # procps exits with 1, saying nothing, where it finds none of them; a message on stderr says
    # it failed, which still leaves what it listed.
    if result.returncode != 0 and (message := result.stderr.strip()):
        why = logs.excerpt(message)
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
        return (directory / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:  # gone meanwhile
        return None


def named(pids: Iterable[int], *, proc: Path = PROC) -> list[Process]:
    """The processes in `pids` with the names of their programs, by pid; those gone left out.

    Named as tmux names the program of a pane; on Linux only.
    """
    return [
        Process(pid, name) for pid in sorted(set(pids)) if (name := _name(proc, pid)) is not None
    ]


def _stat(proc: Path, pid: int) -> list[str] | None:
    """The fields of `/proc/<pid>/stat` from the state on, after the name; None once gone.

    The name ends at the last `)`, as it may hold one itself.
    """
    try:
        text = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text.rpartition(")")[2].split()


def _parent(proc: Path, pid: int) -> int | None:
    """The parent of a process, from `/proc/<pid>/stat`."""
    fields = _stat(proc, pid) or []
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
    One executing another program shows none for a moment, so is read again (`SETTLING`).
    Not this process, those in `spared`, nor their descendants (`apart_from`), e.g. the tmux
    clients of a Daemon started where `variable` is set. On Linux by `/proc/<pid>/environ`, which
    only the processes of this user show; elsewhere by `ps -E` (macOS, not checked yet).
    A zombie shows no environment, so it is left out.
    """
    if (proc / "self" / "environ").exists():
        return _with_variable_in_proc(variable, value, _with_own(spared), proc)
    return _with_variable_by_ps(variable, value, _with_own(spared), ps)


def _environment(proc: Path, pid: int) -> bytes | None:
    """The environment of a process as /proc shows it; None once gone, or of another user."""
    try:
        return (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return None


def _with_variable_in_proc(
    variable: str, value: str, spared: Collection[int], proc: Path
) -> list[Process]:
    pids = [int(entry.name) for entry in proc.iterdir() if entry.name.isdecimal()]
    found = _setting(proc, pids, os.fsencode(f"{variable}={value}"))
    return named(
        [pid for pid in found if not _spared(pid, spared, lambda each: _parent(proc, each))],
        proc=proc,
    )


def _setting(proc: Path, pids: Iterable[int], pair: bytes) -> list[int]:
    """Those of `pids` whose environment holds `pair`.

    Those showing none are read again, for `SETTLING` after the first look, as they may be
    executing a program.
    """
    found: list[int] = []
    unsettled = list(pids)
    deadline: float | None = None
    while True:
        showing_none: list[int] = []
        for pid in unsettled:
            environment = _environment(proc, pid)
            if environment == b"" and _state(proc, pid) not in {"Z", None}:
                showing_none.append(pid)
            elif environment and pair in environment.split(b"\0"):
                found.append(pid)
        deadline = deadline or time.monotonic() + SETTLING
        if not showing_none or time.monotonic() >= deadline:
            return found
        unsettled = showing_none
        time.sleep(SETTLING / 10)


def _state(proc: Path, pid: int) -> str | None:
    """The state of a process, from `/proc/<pid>/stat`, e.g. `Z` for a zombie; None once gone."""
    fields = _stat(proc, pid)
    return fields[0] if fields else None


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
                ps, "missing", "%s not found: cannot find the processes left in terminals", ps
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
            logs.excerpt(message),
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
                if descriptor is None:
                    self._held[pid] = None
                    continue
                try:
                    kept = still(pid) and not ended(descriptor)
                except BaseException:
                    os.close(descriptor)  # not yet in `_held`, which `close` closes
                    raise
                if kept:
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
    return bool(_setting(proc, [pid], os.fsencode(f"{variable}={value}")))
