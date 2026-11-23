import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from hephaistos.core.utils import processes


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
