"""What a failed test leaves running, in its report: each process of the run, with the state of
each of its threads and where in the kernel it waits, and the Python stacks of each that is
Python; and the stacks of the threads of pytest, if it runs more than one.

So that a failure seen once, in CI, says where things stood, e.g. which thread waited on which
lock, rather than having to be made again here. Linux only: elsewhere, it adds nothing.
"""

import faulthandler
import io
import os
import signal
import tempfile
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest

import guards
from hephaistos.core.utils import processes
from startup.sitecustomize import DUMP, STACKS, identity

#: The directory of `startup/sitecustomize.py`, which each Python process of the run imports.
STARTUP = Path(__file__).parent / "startup"
#: Seconds a process gets to write its stacks once signalled.
DUMP_WAIT = 2.0

_DIRECTORY = pytest.StashKey[tempfile.TemporaryDirectory[str]]()


def pytest_configure(config: pytest.Config) -> None:
    """Has each Python process of the run ready to dump its stacks (`sitecustomize`)."""
    found = tempfile.TemporaryDirectory(prefix="hephaistos-stacks-")
    config.stash[_DIRECTORY] = found
    os.environ[STACKS] = found.name
    path = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join([str(STARTUP), *([path] if path else [])])


def pytest_unconfigure(config: pytest.Config) -> None:
    """Removes the files of the stacks."""
    if (found := config.stash.get(_DIRECTORY, None)) is not None:
        found.cleanup()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Adds what ran to the report of a phase that failed, as it ends: before the teardown of a
    failed call kills what the test started. What it cannot read, it says, failing nothing."""
    del call
    report = yield
    if report.failed and processes.PROC.joinpath("self", "stat").exists():
        try:
            if left := _left(item.config):
                report.sections.append(("processes of the run", left))
            if len(threading.enumerate()) > 1:
                report.sections.append(("threads of pytest", _own_stacks()))
        except OSError as error:  # e.g. out of file descriptors, as the test may have left it
            report.sections.append(("processes of the run", f"not reported: {error}"))
    return report


def _left(config: pytest.Config) -> str:
    """Each process of the run, as `_described` says."""
    run = os.environ.get(guards.RUN_VARIABLE)
    directory = config.stash.get(_DIRECTORY, None)
    if run is None or directory is None:
        return ""
    try:
        found = sorted(guards.marked(run))
    except OSError as error:
        return f"not found: {error}"
    return "\n\n".join(_described(pid, Path(directory.name)) for pid in found)


def _described(pid: int, dumped: Path) -> str:
    """The command line of `pid`, the state of each thread and the kernel function it waits in,
    and its Python stacks if it dumps them, into a file in `dumped` (`sitecustomize`).

    Signalled through a pidfd, so that the signal reaches no other process taking its ID, and
    only if the file of its stacks names it as it runs now: by start time and the file it
    executes, as one that executes another program no longer dumps them; one that does so
    after that look ignores DUMP. One that ends meanwhile is said to have ended."""
    lines = [str(pid)]
    try:
        lines[0] += f" {guards.command(pid)}"
        with os.fdopen(os.pidfd_open(pid), "rb") as held:
            process = processes.PROC / str(pid)
            for task in sorted(process.joinpath("task").iterdir()):
                # The name of a thread may be any bytes.
                stat = task.joinpath("stat").read_text(encoding="utf-8", errors="replace")
                state = stat.rpartition(")")[2].split()[0]
                name = task.joinpath("comm").read_text(encoding="utf-8", errors="replace").strip()
                waits = task.joinpath("wchan").read_text(encoding="utf-8")
                waits = "-" if waits in ("", "0") else waits  # running, or not waiting
                lines.append(f"  thread {task.name} ({name}): state {state}, waits in {waits}")
            stacks = dumped / identity(process)
            if stacks.exists():
                lines += [
                    "  Python stacks:",
                    *(f"    {line}" for line in _dump(held, process, stacks)),
                ]
    except (ProcessLookupError, FileNotFoundError):
        lines.append("  ended")
    except OSError as error:
        lines.append(f"  not read: {error}")
    return "\n".join(lines)


#: The bit of DUMP in the masks of signals that Linux shows in /proc/<pid>/status.
_BIT = 1 << (DUMP - 1)


def _mask(status: Path, name: str) -> int:
    """The mask of signals `name`, e.g. SigCgt, in the file `status`."""
    # Its Name may be any bytes.
    for line in status.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(f"{name}:"):
            return int(line.split()[1], 16)
    return 0


def _dumping(process: Path) -> bool:
    """Whether DUMP to `process` is still to be handled, or being handled: pending in it or
    a thread, or blocked in a thread, as faulthandler, not chained, blocks it while it dumps."""
    tasks = [task / "status" for task in process.joinpath("task").iterdir()]
    return bool(
        _mask(process / "status", "ShdPnd") & _BIT
        or any((_mask(each, "SigPnd") | _mask(each, "SigBlk")) & _BIT for each in tasks)
    )


def _dump(held: io.BufferedReader, process: Path, stacks: Path) -> list[str]:
    """The stacks that the process held by `held` writes to `stacks` at DUMP, once it handled the
    signal; if it handles DUMP then, and does not block it, else none."""
    if not _mask(process / "status", "SigCgt") & _BIT or _dumping(process):
        return ["(none: it does not handle DUMP as it registered, or blocks it)"]
    stacks.write_text("", encoding="utf-8")  # those of an earlier failure
    signal.pidfd_send_signal(held.fileno(), DUMP)
    until = time.monotonic() + DUMP_WAIT
    while _dumping(process) or not stacks.stat().st_size:
        if time.monotonic() > until:
            written = stacks.read_text(encoding="utf-8").splitlines()
            return [*written, f"(not all written in {DUMP_WAIT} s)"]
        time.sleep(0.01)
    return stacks.read_text(encoding="utf-8").splitlines()


def _own_stacks() -> str:
    """The stacks of the threads of pytest."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as written:
        faulthandler.dump_traceback(written, all_threads=True)
        written.seek(0)
        return written.read()
