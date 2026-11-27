import logging
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hephaistos.core.utils import processes
from support import Reaped, Spawn, eventually


@pytest.fixture
def detached() -> Iterator[int]:
    """A process in a session of its own, so without a terminal."""
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield process.pid
    process.kill()
    process.wait()


def test_run_says_why_a_command_did_not_run_or_failed(tmp_path: Path) -> None:
    with pytest.raises(processes.CommandError) as missing:
        processes.run([str(tmp_path / "none")], timeout=5)
    assert (missing.value.missing, missing.value.timed_out) == (True, False)
    with pytest.raises(processes.CommandError) as slow:
        processes.run(["sleep", "5"], timeout=0.1)
    assert (slow.value.missing, slow.value.timed_out) == (False, True)
    said = processes.run(["sh", "-c", "echo nope >&2; exit 3"], timeout=5)
    assert processes.failure_text(said) == "nope"
    silent = processes.run(["sh", "-c", "exit 3"], timeout=5)
    assert processes.failure_text(silent) == "exit code 3"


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
def tagged(reaped: Reaped) -> tuple[str, int]:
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
    reaped.append(pid)
    # Its sleep runs once named so and its environment can be read: while it execs, it has the
    # name the kernel keeps of sleep already, but its environment reads empty (`support._readable`).
    eventually(lambda: processes.named([pid]) == [processes.Process(pid, "sleep")])
    eventually(lambda: has_tag(pid, value))
    return value, pid


def test_with_a_variable(tagged: tuple[str, int]) -> None:
    value, pid = tagged
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == [
        processes.Process(pid, "sleep")
    ]
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", f"{value}-other") == []


def test_with_a_variable_leaves_out_this_process_and_its_descendants(
    spawned: Spawn, reaped: Reaped
) -> None:
    value = f"tag-{os.getpid()}-{time.monotonic_ns()}"
    # Its shell waits for sleep, which is not its last command: a grandchild.
    child = spawned(["sh", "-c", "sleep 60; :"], env={**os.environ, "HEPHAISTOS_TEST_TAG": value})
    reaped.extend(eventually(lambda: _children(child.pid)))
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == []


def _children(pid: int) -> list[int]:
    """The children of a process, by `/proc/<pid>/task/<pid>/children`."""
    try:
        text = Path(f"/proc/{pid}/task/{pid}/children").read_text()
    except OSError:
        return []
    return [int(each) for each in text.split()]


def test_with_a_variable_leaves_out_those_spared(tagged: tuple[str, int]) -> None:
    """E.g. the Daemon, asked about by a process of its Watcher."""
    value, pid = tagged
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value, spared=[pid]) == []


def test_apart_from(tagged: tuple[str, int], spawned: Spawn) -> None:
    """Not this process, those spared, nor their descendants."""
    _, pid = tagged
    child = spawned(["sleep", "60"])
    assert processes.apart_from([os.getpid(), child.pid, pid], ()) == [pid]
    assert processes.apart_from([pid, pid], [os.getppid()]) == [pid]  # not a descendant
    assert processes.apart_from([pid], [pid]) == []


def test_held_and_killed(tagged: tuple[str, int]) -> None:
    """Those for which the check holds once held, e.g. their variable."""
    value, pid = tagged
    with processes.Held([pid], lambda _: False) as held:
        assert held.pids == []
        held.kill()
    assert _state(pid) not in ("", "Z")
    with processes.Held([pid], lambda each: has_tag(each, value)) as held:
        assert held.pids == [pid]
        held.kill()

    def gone() -> bool:
        return not Path(f"/proc/{pid}").exists() or "Z" in _state(pid)

    eventually(gone)
    assert processes.with_variable("HEPHAISTOS_TEST_TAG", value) == []
    with processes.Held([pid], lambda each: has_tag(each, value)) as held:
        assert held.pids == []  # gone


def test_held_not_where_it_ended_while_checked(spawned: Spawn) -> None:
    """The check reads the process by its ID, which another may have taken once it ended."""
    child = spawned(["sleep", "60"])

    def ends(pid: int) -> bool:
        del pid
        child.kill()
        child.wait()  # reaped: its ID is free
        return True  # as for a process that took its ID

    with processes.Held([child.pid], ends) as held:
        assert held.pids == []


def has_tag(pid: int, value: str) -> bool:
    return processes.has_variable(pid, "HEPHAISTOS_TEST_TAG", value)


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
    printf ' 205 203 grandchild HEPHAISTOS_TERMINAL=t1\\n'
    printf ' 204 1 sleep HEPHAISTOS_TERMINAL=t1\\n'
    printf ' 206 204 its child HEPHAISTOS_TERMINAL=t1\\n' ;;
*) printf '  201 /usr/bin/python3\\n  204 /bin/sleep\\n' ;;
esac""",
    )
    found = processes.with_variable("HEPHAISTOS_TERMINAL", "t1", proc=tmp_path / "no-proc", ps=ps)
    assert found == [processes.Process(201, "python3"), processes.Process(204, "sleep")]
    spared = processes.with_variable(
        "HEPHAISTOS_TERMINAL", "t1", spared=[204], proc=tmp_path / "no-proc", ps=ps
    )
    assert spared == [processes.Process(201, "python3")]


def test_named_leaves_out_those_gone() -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    first = Path("/proc/self/cmdline").read_bytes().partition(b"\0")[0].decode()
    own = processes.program_name(first)  # as started, e.g. `python3`
    assert processes.named([os.getpid(), gone.pid]) == [processes.Process(os.getpid(), own)]


def test_named_as_tmux_names_programs(tmp_path: Path, spawned: Spawn) -> None:
    """By the first argument, so a script by its interpreter, not by the name the kernel keeps,
    15 characters of its file."""
    script = tmp_path / "a-very-long-training-script.py"
    running = tmp_path / "running"
    script.write_text(
        "#!/usr/bin/python3\nimport pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).touch()\ntime.sleep(60)\n"
    )
    script.chmod(0o755)
    started = spawned([str(script), str(running)])
    # Once the script runs: during the exec, the kernel may show its new name before its
    # arguments, which `named` then falls back from.
    eventually(running.exists)
    assert processes.named([started.pid]) == [processes.Process(started.pid, "python3")]


@pytest.mark.parametrize(
    ("argument", "name"),
    [
        ("/usr/bin/python3", "python3"),
        ("-bash", "bash"),  # a login shell
        ("exec vim", "vim"),
        ('"my tool" --flag', "my"),
        ("sleep 60", "sleep"),  # one that wrote its arguments over its first
        ("./run.sh", "./run.sh"),
        ("vim\x01", "vim"),  # neither a letter, a digit nor punctuation
    ],
)
def test_program_names(argument: str, name: str) -> None:
    """As `parse_window_name` of tmux."""
    assert processes.program_name(argument) == name
