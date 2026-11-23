import contextlib
import logging
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hephaistos.core.utils import processes
from support import eventually


@pytest.fixture
def detached() -> Iterator[int]:
    """A process in a session of its own, so without a terminal."""
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield process.pid
    process.kill()
    process.wait()


def test_without_a_terminal_or_gone(detached: int) -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    assert processes.foreground_groups([detached, gone.pid]) == {}
    assert processes.foreground_groups([]) == {}


def test_ps_missing_is_warned_of_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        assert processes.foreground_groups([1], ps="/nonexistent/hephaistos-test/ps") == {}
    assert [record.getMessage() for record in caplog.records] == [
        "/nonexistent/hephaistos-test/ps is missing: which program runs in each terminal is unknown"
    ]


def fake_ps(tmp_path: Path, script: str) -> str:
    """A ps that runs `script` in sh, whatever it is asked."""
    path = tmp_path / "ps"
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return str(path)


def test_reads_what_ps_lists_even_where_it_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Lines that are not a pid and a group, e.g. a message, are skipped; so is one without a
    terminal (`-1`). A status of 1 with nothing on stderr, as procps gives where it finds none of
    them, is no failure."""
    caplog.set_level(logging.WARNING)
    ps = fake_ps(
        tmp_path, r"""printf '  101   101\n  102    -1\nps: junk\n 103 104 105\n'; exit 1"""
    )
    assert processes.foreground_groups([101, 102, 103], ps=ps) == {101: 101}
    assert caplog.records == []


def test_ps_failing_is_warned_of_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    ps = fake_ps(tmp_path, "echo 'ps: cannot read /proc' >&2; exit 1")
    for _ in range(2):
        assert processes.foreground_groups([101], ps=ps) == {}
    assert [record.getMessage() for record in caplog.records] == [
        f"{ps} failed with status 1: 'ps: cannot read /proc'"
    ]


@pytest.fixture
def tagged() -> Iterator[tuple[str, int]]:
    """A value of a variable of our own, and a process whose environment sets it, not a child.

    Its shell exits once it started it, so another process takes it as a child (`_parent`).
    """
    value = f"tag-{os.getpid()}-{time.monotonic_ns()}"
    environment = {**os.environ, "HEPHAISTOS_TEST_TAG": value}
    started = subprocess.run(
        ["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    pid = int(started.stdout)
    yield value, pid
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def test_with_a_variable(tagged: tuple[str, int]) -> None:
    value, pid = tagged
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == [
        processes.Process(pid, "sleep")
    ]
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", f"{value}-other") == []


def test_with_a_variable_leaves_out_this_process_and_its_children() -> None:
    value = f"tag-{os.getpid()}-{time.monotonic_ns()}"
    child = subprocess.Popen(["sleep", "60"], env={**os.environ, "HEPHAISTOS_TEST_TAG": value})
    try:
        assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == []
    finally:
        child.kill()
        child.wait()


def test_kill_with_a_variable(tagged: tuple[str, int]) -> None:
    value, pid = tagged
    assert processes.kill_with_variable("HEPHAISTOS_TEST_TAG", value) == [
        processes.Process(pid, "sleep")
    ]

    def gone() -> bool:
        return not Path(f"/proc/{pid}").exists() or "Z" in _state(pid)

    eventually(gone)
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == []


def _state(pid: int) -> str:
    """The state of a process, e.g. `Z` once a zombie; empty once gone."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return ""


def test_with_a_variable_by_ps(tmp_path: Path) -> None:
    """Where there is no /proc, e.g. macOS: by `ps -E`, the pair a word of what it shows; never
    this process or its children."""
    own = os.getpid()
    ps = fake_ps(
        tmp_path,
        f"""case "$1" in
-E) printf ' 201 1 python3 -c x A=1 HEPHAISTOS_TERMINAL=t1 B=2\\n'
    printf ' 202 1 sh HEPHAISTOS_TERMINAL=t1x\\n'
    printf ' {own} 1 me HEPHAISTOS_TERMINAL=t1\\n'
    printf ' 203 {own} child HEPHAISTOS_TERMINAL=t1\\n'
    printf ' 204 1 sleep HEPHAISTOS_TERMINAL=t1\\n' ;;
*) printf '  201 /usr/bin/python3\\n  204 /bin/sleep\\n' ;;
esac""",
    )
    found = processes.with_variable("HEPHAISTOS_TERMINAL", "t1", proc=tmp_path / "no-proc", ps=ps)
    assert found == [processes.Process(201, "python3"), processes.Process(204, "sleep")]


def test_named_leaves_out_those_gone() -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    assert processes.named([os.getpid(), gone.pid]) == [processes.Process(os.getpid(), _comm())]


def _comm() -> str:
    return Path("/proc/self/comm").read_text().strip()
