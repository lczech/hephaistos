"""The Watcher's worker: a process at low priority that runs the passes, and so git.

It lowers its own CPU and I/O priority once, before starting any thread, so that its threads and
every git they run inherit it at no further cost. It leads its own process group: Ctrl+C in a
terminal does not reach it. Each git runs in a group of its own (`processes.started`), which
the signal of the Daemon to the group of the worker misses: so the worker stops them itself on
SIGTERM, before it ends, and kills them at once on SIGINT. Its main thread only runs those
handlers, the passes running in a thread of their own (`_off_the_main_thread`).
"""

import asyncio
import contextlib
import logging
import multiprocessing
import os
import select
import signal
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess

from hephaistos.core import config
from hephaistos.core.observers import clones as observer
from hephaistos.core.observers import terminals
from hephaistos.core.utils import logs, processes
from hephaistos.core.utils.errors import DatabaseBusyError, HephaistosError
from hephaistos.core.utils.paths import Paths

NICENESS = 19  # the lowest CPU priority
# Seconds a worker gets to end before it is killed: time for it to kill the gits that did not
# stop once asked, and to see them end (`processes.stop_all`), and one more.
STOP_WAIT = processes.STOP_GRACE + processes.KILL_WAIT + 1.0
BUSY_RETRY_DELAYS = (1.0, 2.0, 4.0)  # seconds before each retry of a pass on a busy database
_READY = "ready"  # the worker to the Daemon, once
_OBSERVE = "observe"  # the Daemon to the worker, for each pass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Done:
    """What a pass observed."""

    events: int  # recorded
    observed: int  # Clones
    worktrees: int
    updated: int  # Checkouts whose State changed
    skipped: int  # Clones moved, unregistered or observed by another process meanwhile
    terminals: int = 0  # open; 0 also where they could not be observed
    problems: tuple[str, ...] = ()  # what this pass could not observe, e.g. Terminals


@dataclass(frozen=True)
class PassFailed:
    """Why a pass failed."""

    message: str
    details: str | None = None  # the traceback of an unexpected error


class WorkerDiedError(Exception):
    """The worker ended while it was needed; the message says how."""


def _lower_priority() -> None:
    """Lowers this process's CPU and I/O priority, for the threads and processes it starts."""
    os.setpriority(os.PRIO_PROCESS, 0, NICENESS)
    # The lowest best-effort I/O priority: the idle class could starve a pass a GUI waits for.
    command = ["ionice", "-c2", "-n7", "-p", str(os.getpid())]  # from the PATH, like git
    try:
        result = processes.run(command, timeout=config.settings().git.timeout)
    except processes.CommandError as error:
        log.warning("git runs at normal I/O priority: ionice failed: %s", error)
        return
    if result.returncode != 0:
        why = processes.failure_text(result)
        log.warning("git runs at normal I/O priority: ionice failed: %s", why)


def _retried[T](observe: Callable[[], T]) -> T | PassFailed:
    """What `observe` gives, retried while the database is busy; else why it failed."""
    for delay in (*BUSY_RETRY_DELAYS, None):
        try:
            return observe()
        except DatabaseBusyError as error:
            if delay is None:
                return PassFailed(str(error))
            log.warning("the database is busy; retrying in %g s", delay)
            time.sleep(delay)
        except HephaistosError as error:
            return PassFailed(str(error))
        except Exception as error:  # noqa: BLE001 - reported to the Watcher, which logs it
            message = f"unexpected {type(error).__name__}: {error}"
            return PassFailed(message, traceback.format_exc())
    raise AssertionError  # the last delay is None


def _log_failed(what: str, failed: PassFailed, level: int | None = None) -> None:
    """Logs that `what`, e.g. `terminals`, was not observed, if unexpected or at `level`.

    Unexpected, as an error with its traceback; else at `level`, if given, where nothing else
    says it.
    """
    if failed.details is not None:
        log.error("%s not observed: %s\n%s", what, failed.message, failed.details)
    elif level is not None:
        log.log(level, "%s not observed: %s", what, failed.message)


def observed(paths: Paths) -> Done | PassFailed:
    """Observes Clones, then Terminals, of this Machine, each retried while the database is busy.

    Either that cannot be observed is a problem of the pass, which the other still makes; the pass
    fails where neither can, as that of the Clones, and that of the Terminals is logged.
    """
    result = _retried(lambda: observer.observe(paths))
    found = _retried(lambda: terminals.observe(paths))
    if isinstance(result, PassFailed) and isinstance(found, PassFailed):
        _log_failed("terminals", found, logging.WARNING)
        return result
    problems: tuple[str, ...] = ()
    if isinstance(result, PassFailed):
        _log_failed("clones", result)
        problems += (f"clones not observed: {result.message}",)
        result = observer.Result([], 0, 0, 0, 0)
    if isinstance(found, PassFailed):
        _log_failed("terminals", found)
        problems += (f"terminals not observed: {found.message}",)
        open_terminals = 0
    else:
        if found.error is not None:
            problems += (f"terminals not observed: {found.error}",)
        problems += found.problems
        open_terminals = 0 if found.changes is None else found.changes.open
    return Done(
        len(result.events),
        result.observed,
        result.worktrees,
        result.updated,
        result.skipped,
        open_terminals,
        result.problems + problems,
    )


#: Whether the first SIGTERM came: a plain flag, as the handler may run again within itself,
#: where the lock of an Event, taken but not yet released, would never be released.
_stopping = False
_STOPPED = threading.Event()  # set once the gits of the worker ended; read by the handler only


def _on_sigterm(number: int, _: object) -> None:
    """Stops the gits of the worker, then ends it, as SIGTERM would have ended it.

    In a thread, so that the main thread goes on running handlers meanwhile, e.g. that of SIGINT.
    A SIGTERM while they stop changes nothing: one may come from the Daemon and one from
    systemd, which signals every process of the unit. The next SIGTERM may run it again between
    any two steps of its own, so it marks the first without a lock, which the next would wait for
    in vain while this one holds it. Starting the thread takes only a reentrant lock of
    `threading` and one of the thread itself.
    """
    global _stopping  # noqa: PLW0603 - the state of the process, as its signal handlers are
    if _STOPPED.is_set():  # from the thread, once it stopped them; reading takes no lock
        signal.signal(number, signal.SIG_DFL)
        signal.raise_signal(number)
    elif not _stopping:
        _stopping = True
        threading.Thread(target=_stopped, args=(number,), name="stopping", daemon=True).start()


def _stopped(number: int) -> None:
    processes.stop_all()
    _STOPPED.set()
    signal.raise_signal(number)  # the main thread, woken, runs the handler again, which ends it


def _on_sigint(number: int, _: object) -> None:
    """Kills the gits of the worker, and ends it at once, as SIGINT would have ended it.

    What the Daemon asks at its second signal, whatever the worker got before.
    """
    processes.kill_all()
    signal.signal(number, signal.SIG_DFL)
    signal.raise_signal(number)


def _off_the_main_thread(work: Callable[[], None]) -> None:
    """Runs `work` in a thread, the main thread waiting meanwhile for signals and its end only.

    Linux gives a signal sent to this process to any of its threads, but Python runs the handler
    in the main thread, which a signal caught by another does not interrupt, e.g. waiting for a
    lock: so the main thread waits only on file descriptors, among them the wakeup fd, to which
    the signal writes in whichever thread catches it (`signal.set_wakeup_fd`). An exception of
    `work` is raised here.
    """
    woken, waking = os.pipe()
    os.set_blocking(waking, False)  # as `set_wakeup_fd` requires
    ended, ending = os.pipe()
    failed: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as error:  # noqa: BLE001 - raised in the main thread
            failed.append(error)
        finally:
            os.close(ending)  # `ended` reads its end

    # Read for its readiness only, not its bytes: a full pipe still wakes, so no warning of one.
    previous = signal.set_wakeup_fd(waking, warn_on_full_buffer=False)
    try:
        threading.Thread(target=run, name="serving").start()
        ready: list[int] = []
        while ended not in ready:
            ready, _, _ = select.select([woken, ended], [], [])
            if woken in ready:
                os.read(woken, 4096)  # the numbers of the signals, whose handlers ran meanwhile
    finally:
        signal.set_wakeup_fd(previous)
        for descriptor in (woken, waking, ended):
            os.close(descriptor)
    if failed:
        raise failed[0]


def _serve(
    connection: Connection, paths: Paths, settings: config.Settings, logged: logs.Setup | None
) -> None:
    """The worker process: runs a pass for each request, until the Daemon closes the pipe."""
    os.setpgid(0, 0)
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigint)
    config.activate(settings)
    if logged is not None:
        logs.start(logged)
    _lower_priority()
    connection.send(_READY)

    def passes() -> None:
        while True:
            try:
                connection.recv()
            except EOFError:
                return
            connection.send(observed(paths))

    _off_the_main_thread(passes)


class Worker:
    """The Daemon's handle on a worker process."""

    def __init__(self, process: BaseProcess, connection: Connection) -> None:
        """Wraps a started worker; see `started`."""
        self._process = process
        self._connection = connection
        # Reads each reply, which `Connection.recv` reads whole, waiting for each part of it.
        self._reading = ThreadPoolExecutor(1, thread_name_prefix="watcher replies")

    @classmethod
    async def started(cls, paths: Paths) -> "Worker":
        """A new worker, with the active settings, logging as the Daemon does, ready for passes."""
        context = multiprocessing.get_context("spawn")  # forking a process with threads is not safe
        ours, theirs = context.Pipe()
        process = context.Process(
            target=_serve,
            args=(theirs, paths, config.settings(), logs.active()),
            name="hephaistos watcher",
            daemon=True,
        )
        process.start()
        theirs.close()
        worker = cls(process, ours)
        try:
            await worker._received()  # _READY
        except BaseException:
            await asyncio.to_thread(worker.stop)  # up to `STOP_WAIT`, the event loop going on
            raise
        return worker

    @property
    def pid(self) -> int | None:
        """The worker's process ID."""
        return self._process.pid

    async def run_pass(self) -> Done | PassFailed:
        """Has the worker run a pass; raises WorkerDiedError if it ends meanwhile."""
        try:
            self._connection.send(_OBSERVE)
        except OSError:
            raise WorkerDiedError(await asyncio.to_thread(self._ending)) from None
        reply = await self._received()
        if not isinstance(reply, Done | PassFailed):
            raise TypeError(reply)
        return reply

    async def _received(self) -> object:
        """The next reply of the worker, read in a thread: the Daemon goes on meanwhile.

        Cancelled, the read goes on until the worker replies or ends; `stop` waits for it.
        """
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._reading, self._connection.recv)
        except (EOFError, OSError):
            raise WorkerDiedError(await asyncio.to_thread(self._ending)) from None

    def _ending(self) -> str:
        """How the worker ended, once it has; waits up to `STOP_WAIT`."""
        self._process.join(STOP_WAIT)
        code = self._process.exitcode
        if code is None:
            return "it stopped responding"
        if code < 0:
            name = processes.signal_name(-code)
            return f"killed by signal {-code}" + (f" ({name})" if name else "")
        return f"exit code {code}"

    def _signal_group(self, number: signal.Signals) -> None:
        """Sends a signal to the worker and the processes it started, or just to it."""
        if self._process.exitcode is not None or self._process.pid is None:
            return
        try:
            os.killpg(self._process.pid, number)
        except (ProcessLookupError, PermissionError):  # not leading its group yet
            with contextlib.suppress(ProcessLookupError):
                os.kill(self._process.pid, number)

    def stop(self) -> None:
        """Ends the worker and any git it runs, killing the worker if it does not end in time."""
        self._signal_group(signal.SIGTERM)
        self._process.join(STOP_WAIT)
        if self._process.exitcode is None:
            self.kill()
        # A read cut short ends as the worker did, at the end of the pipe; only then is the
        # pipe closed, so that the read cannot reach a file that takes its descriptor.
        self._reading.shutdown()
        self._connection.close()

    def interrupt(self) -> None:
        """Sends SIGINT to the worker, without waiting for it.

        The worker then kills its gits and ends at once (`_on_sigint`).
        """
        if self._process.exitcode is None and self._process.pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self._process.pid, signal.SIGINT)

    def kill(self) -> None:
        """Kills the worker, and what runs in its group, at once.

        Not its gits, each in a group of its own, which then run on until they end.
        """
        self._signal_group(signal.SIGKILL)
        self._process.join(processes.KILL_WAIT)
