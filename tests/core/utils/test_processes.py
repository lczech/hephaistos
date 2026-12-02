import contextlib
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hephaistos.core.utils import processes, redaction
from support import RAW, Reaped, Spawn, eventually, process_state, shell_script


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


def test_a_failure_shows_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "k" * 43
    redaction.hide(known)
    told = processes.run(["sh", "-c", f"echo 'refused {known}' >&2; exit 1"], timeout=5)
    assert processes.failure_text(told) == "refused …"


def test_run_refuses_output_not_utf8() -> None:
    """Text it prints is read strictly: such bytes in it are not taken as other text."""
    with pytest.raises(processes.CommandError, match="printf printed what is not UTF-8"):
        processes.run(["printf", "raw-\\377"], timeout=5)
    lenient = processes.run(["printf", "raw-\\377"], timeout=5, errors="surrogateescape")
    assert lenient.stdout == RAW


def test_without_a_terminal_or_gone(detached: int) -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    assert processes.foreground_groups([detached, gone.pid]) == {}
    assert processes.foreground_groups([]) == {}


def test_ps_missing_is_warned_of_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        assert processes.foreground_groups([1], ps="/nonexistent/hephaistos-test/ps") == {}
    missing = "/nonexistent/hephaistos-test/ps not found:"
    said = f"{missing} cannot determine which program runs in each terminal"
    assert [r.getMessage() for r in caplog.records if r.name == processes.log.name] == [said]


def fake_ps(tmp_path: Path, script: str) -> str:
    """A ps that runs `script` in sh, whatever it is asked."""
    return str(shell_script(tmp_path / "ps", script))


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
    assert [r for r in caplog.records if r.name == processes.log.name] == []


def test_ps_failing_is_warned_of_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    ps = fake_ps(tmp_path, "echo 'ps: cannot read /proc' >&2; exit 1")
    for _ in range(2):
        assert processes.foreground_groups([101], ps=ps) == {}
    assert [r.getMessage() for r in caplog.records if r.name == processes.log.name] == [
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
        encoding="utf-8",
        check=True,
    )
    pid = int(started.stdout)
    reaped.append(pid)
    # Its sleep runs once named so and its environment can be read: while it execs, it has the
    # name the kernel keeps of sleep already, but its environment reads empty
    # (`processes.SETTLING`).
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
        text = Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="utf-8")
    except OSError:
        return []
    return [int(each) for each in text.split()]


def _proc_with(tmp_path: Path, environ: bytes, state: str) -> Path:
    """A /proc of one process, 101, `sleep`, with this environment and state."""
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "environ").write_bytes(b"")  # read so on Linux
    process = proc / "101"
    process.mkdir()
    (process / "environ").write_bytes(environ)
    (process / "stat").write_text(f"101 (sleep) {state} 1 101 101", encoding="utf-8")
    (process / "cmdline").write_bytes(b"sleep\0")
    return proc


def _executing(proc: Path, monkeypatch: pytest.MonkeyPatch, reads: list[int]) -> None:
    """Has the environment of process 101 show none at its first read, as while it executes
    its program, and the variable after; each read noted in `reads`."""
    environment = processes._environment  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def read(proc: Path, pid: int) -> bytes | None:
        reads.append(pid)
        if pid == 101 and reads.count(101) == 1:
            return b""
        return environment(proc, pid)

    (proc / "101" / "environ").write_bytes(b"HEPHAISTOS_TERMINAL=t1\0")
    monkeypatch.setattr(processes, "_environment", read)


def test_with_a_variable_reads_again_one_executing_a_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its environment shows none until its program has one (`processes.SETTLING`)."""
    proc = _proc_with(tmp_path, b"", "R")
    reads: list[int] = []
    _executing(proc, monkeypatch, reads)
    found = processes.with_variable("HEPHAISTOS_TERMINAL", "t1", proc=proc)
    assert found == [processes.Process(101, "sleep")]
    assert reads == [101, 101]


def test_has_a_variable_reads_again_one_executing_a_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As `with_variable` finds it, e.g. checked once held (`Held`)."""
    proc = _proc_with(tmp_path, b"", "R")
    _executing(proc, monkeypatch, [])
    assert processes.has_variable(101, "HEPHAISTOS_TERMINAL", "t1", proc=proc)


def test_with_a_variable_leaves_out_one_with_none_for_good(tmp_path: Path) -> None:
    """E.g. started by `env -i`: read again until `SETTLING` passed, then of no Terminal."""
    proc = _proc_with(tmp_path, b"", "S")
    started = time.monotonic()
    assert processes.with_variable("HEPHAISTOS_TERMINAL", "t1", proc=proc) == []
    assert time.monotonic() - started >= processes.SETTLING


def test_with_a_variable_reads_a_zombie_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zombie shows no environment for good."""
    proc = _proc_with(tmp_path, b"", "Z")
    reads: list[int] = []
    environment = processes._environment  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def read(proc: Path, pid: int) -> bytes | None:
        reads.append(pid)
        return environment(proc, pid)

    monkeypatch.setattr(processes, "_environment", read)
    assert processes.with_variable("HEPHAISTOS_TERMINAL", "t1", proc=proc) == []
    assert reads == [101]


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
    assert process_state(pid) not in ("", "Z")
    with processes.Held([pid], lambda each: has_tag(each, value)) as held:
        assert held.pids == [pid]
        held.kill()

    def gone() -> bool:
        return not Path(f"/proc/{pid}").exists() or "Z" in process_state(pid)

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


def _pidfds() -> set[int]:
    """The pidfds this process holds open."""
    found: set[int] = set()
    for entry in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(OSError):  # closed meanwhile, e.g. that of the listing
            if str(entry.readlink()) == "anon_inode:[pidfd]":
                found.add(int(entry.name))
    return found


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="pidfds are of Linux")
def test_held_lets_go_of_a_process_whose_check_failed() -> None:
    """Its pidfd is closed, as of those held before it."""

    def failing(pid: int) -> bool:
        raise OSError(pid)

    before = _pidfds()
    with pytest.raises(OSError):  # noqa: PT011 - any, as `failing` raises it
        processes.Held([os.getpid()], failing)
    left = _pidfds() - before
    for descriptor in left:
        os.close(descriptor)
    assert left == set()


def has_tag(pid: int, value: str) -> bool:
    return processes.has_variable(pid, "HEPHAISTOS_TEST_TAG", value)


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
        "pathlib.Path(sys.argv[1]).touch()\ntime.sleep(60)\n",
        encoding="utf-8",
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


#: A shell that ignores SIGTERM, as does the `sleep` it starts in its group, whose pid it writes
#: to `child`, then waits for: so neither ends until killed.
STAYS = "trap '' TERM; sleep 30 & echo $! > child; wait"
#: A shell that ends on SIGTERM, leaving a child in its group that ignores it, its pid in `child`.
LEAVES = "sh -c \"trap '' TERM; echo \\$\\$ > child; exec sleep 30\" & wait"


def _child(directory: Path, reaped: Reaped) -> int:
    """The pid that a command of these tests wrote to `child`, held to be killed after the test."""
    pid = eventually(
        lambda: (directory / "child").exists() and (directory / "child").read_text(encoding="utf-8")
    )
    child = int(pid)
    reaped.append(child)
    return child


def _ended(pid: int) -> bool:
    """Whether the process `pid` ended, within a few seconds: a zombie, or gone once reaped."""
    return eventually(lambda: process_state(pid) in {"", "Z"})


def test_started_in_a_session_and_group_of_its_own() -> None:
    with processes.started(["sleep", "30"]) as process:
        assert os.getsid(process.pid) == process.pid
        assert os.getpgid(process.pid) == process.pid
        assert processes.GROUPS.running == [process]
    assert not processes.GROUPS.running
    assert process.returncode == -signal.SIGTERM  # still running as the context ended


def test_a_command_past_its_timeout_is_stopped_with_its_group(
    tmp_path: Path, reaped: Reaped, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    monkeypatch.chdir(tmp_path)
    started = time.monotonic()
    with pytest.raises(processes.CommandError) as slow:
        processes.run(["sh", "-c", STAYS], timeout=0.5)
    assert slow.value.timed_out
    assert time.monotonic() - started < 5
    assert _ended(_child(tmp_path, reaped))


def test_stopping_asks_first(tmp_path: Path) -> None:
    stops = "trap 'touch stopped; exit 1' TERM; touch ready; sleep 30 & wait"
    with processes.started(["sh", "-c", stops], cwd=tmp_path) as process:
        eventually((tmp_path / "ready").exists)  # the trap set
        started = time.monotonic()
        processes.stop(process, grace=10)
        assert time.monotonic() - started < 5  # not waiting out the grace
    assert (tmp_path / "stopped").exists()
    assert process.returncode == 1


def test_what_ignores_sigterm_is_killed_once_the_grace_ends(tmp_path: Path, reaped: Reaped) -> None:
    with processes.started(["sh", "-c", STAYS], cwd=tmp_path) as process:
        child = _child(tmp_path, reaped)
        started = time.monotonic()
        processes.stop(process, grace=0.5)
        assert 0.5 <= time.monotonic() - started < 5
        assert process.returncode == -signal.SIGKILL
    assert _ended(child)


def test_what_a_leader_stopped_leaves_in_its_group_is_killed(
    tmp_path: Path, reaped: Reaped
) -> None:
    """The leader ends on SIGTERM, as git does; its child, ignoring it, is killed after the
    grace rather than left running."""
    with processes.started(["sh", "-c", LEAVES], cwd=tmp_path) as process:
        child = _child(tmp_path, reaped)
        started = time.monotonic()
        processes.stop(process, grace=0.5)
        assert 0.5 <= time.monotonic() - started < 5
        assert process.returncode == -signal.SIGTERM
    assert _ended(child)


def test_an_exception_stops_the_group(tmp_path: Path, reaped: Reaped) -> None:
    """E.g. Ctrl+C, which reaches this process but no longer the group, without a terminal."""
    children: list[int] = []

    def interrupted() -> None:
        with processes.started(["sh", "-c", LEAVES], cwd=tmp_path):
            children.append(_child(tmp_path, reaped))
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        interrupted()
    assert _ended(children[0])
    assert not processes.GROUPS.running


def test_what_a_leader_that_ended_by_itself_left_runs_on(tmp_path: Path, reaped: Reaped) -> None:
    """A program may mean what it starts to outlive it, e.g. a daemon of its own."""
    with processes.started(["sh", "-c", "sleep 30 & echo $! > child"], cwd=tmp_path) as process:
        process.wait()
        child = _child(tmp_path, reaped)
    assert process_state(child) not in {"", "Z"}
    assert not processes.GROUPS.running


def test_stop_all_stops_each_group_and_then_starts_none(tmp_path: Path, reaped: Reaped) -> None:
    children: list[int] = []
    with contextlib.ExitStack() as stack:
        for name in ("one", "two"):
            directory = tmp_path / name
            directory.mkdir()
            stack.enter_context(processes.started(["sh", "-c", STAYS], cwd=directory))
            children.append(_child(directory, reaped))
        started = time.monotonic()
        processes.stop_all(grace=0.5)
        assert time.monotonic() - started < 2  # together, not one grace after the other
    assert all(_ended(child) for child in children)
    with pytest.raises(processes.CommandError, match="this process is stopping"):
        processes.run(["true"], timeout=5)


def test_stop_all_ends_a_command_run_by_another_thread() -> None:
    results: list[subprocess.CompletedProcess[str]] = []
    thread = threading.Thread(
        target=lambda: results.append(processes.run(["sleep", "30"], timeout=60))
    )
    thread.start()
    eventually(lambda: processes.GROUPS.running)  # for it to start
    processes.stop_all()
    thread.join(5)
    assert not thread.is_alive()
    assert [result.returncode for result in results] == [-signal.SIGTERM]


def test_kill_all_kills_at_once_without_waiting(tmp_path: Path, reaped: Reaped) -> None:
    with processes.started(["sh", "-c", STAYS], cwd=tmp_path) as process:
        child = _child(tmp_path, reaped)
        started = time.monotonic()
        processes.kill_all()
        assert time.monotonic() - started < 2  # without waiting, but for a loaded Machine
        assert process.wait(5) == -signal.SIGKILL
    assert _ended(child)


def test_a_group_that_does_not_end_is_left_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """As one stuck in a call to a hung filesystem, which not even SIGKILL ends until then;
    another stop does not wait for it again."""
    monkeypatch.setattr(processes, "_running", lambda _process: True)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(processes, "KILL_WAIT", 0.3)
    stops: list[object] = []
    ended = processes._ended  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def counted(*args: Any, **kwargs: Any) -> list[subprocess.Popen[Any]]:  # noqa: ANN401 - as _ended
        stops.append(args)
        return ended(*args, **kwargs)

    monkeypatch.setattr(processes, "_ended", counted)
    with processes.started(["sleep", "30"]) as process:
        started = time.monotonic()
        processes.stop(process, grace=0.2)
        assert 0.5 <= time.monotonic() - started < 5
        assert "did not end within 0.3 s of SIGKILL" in caplog.text
        processes.stop(process, grace=0.2)
        processes.stop_all(grace=0.2)
        assert stops == [([process], 0.2), ([], 0.2), ([], 0.2)]  # not waited for again
    assert process.wait(5) == -signal.SIGTERM  # it did end


def test_a_command_that_does_not_start(tmp_path: Path) -> None:
    with pytest.raises(processes.CommandError) as missing:
        processes.started([str(tmp_path / "none")]).__enter__()
    assert missing.value.missing
    assert not processes.GROUPS.running


@pytest.mark.parametrize("ending", [processes.stop_all, processes.kill_all])
def test_a_command_being_started_is_not_missed_by_stopping(
    monkeypatch: pytest.MonkeyPatch, ending: Callable[[], None]
) -> None:
    """Stopping while a thread starts a command: the stop does not wait for the start, which
    may take long, e.g. its program on a hung filesystem; the start, once done, ends it."""
    popen = subprocess.Popen
    created = threading.Event()
    release = threading.Event()
    started: list[subprocess.Popen[Any]] = []
    raised: list[BaseException] = []

    def paused(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:  # noqa: ANN401 - of Popen
        process = popen(*args, **kwargs)
        started.append(process)
        created.set()
        assert release.wait(10)
        return process

    def run() -> None:
        try:
            with processes.started(["sleep", "30"]):
                pass
        except processes.CommandError as error:
            raised.append(error)

    monkeypatch.setattr(subprocess, "Popen", paused)
    starting = threading.Thread(target=run)
    starting.start()
    try:
        assert created.wait(10)
        stopping = time.monotonic()
        ending()
        assert time.monotonic() - stopping < processes.STOP_GRACE  # not waiting for the start
        release.set()
        starting.join(15)
        assert [str(error) for error in raised] == ["this process is stopping"]
        assert started[0].wait(10) in {-signal.SIGTERM, -signal.SIGKILL}
    finally:
        release.set()
        starting.join(15)
    assert not starting.is_alive()


def test_kill_all_reaches_a_group_whose_stop_has_not_yet_signalled_it(
    tmp_path: Path, reaped: Reaped, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between `stop_all` taking the groups and signalling them, a leader ends by itself, its
    child, holding no pipe, running on; a second signal must still find that child."""
    leaves = "sh -c \"trap '' TERM; echo \\$\\$ > child; exec sleep 30\" >/dev/null 2>&1"
    taken = threading.Event()
    go_on = threading.Event()
    end = processes._end  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def paused(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 - as _end
        """At its start: the groups taken, not yet marked by `_end` as being stopped."""
        taken.set()
        assert go_on.wait(10)
        end(*args, **kwargs)

    monkeypatch.setattr(processes, "_end", paused)
    command = ["sh", "-c", f"{leaves} & read _"]
    with processes.started(command, cwd=tmp_path, stdin=subprocess.PIPE) as process:
        child = _child(tmp_path, reaped)
        stopping = threading.Thread(target=processes.stop_all, kwargs={"grace": 30})
        stopping.start()
        assert taken.wait(10)
        assert process.stdin is not None
        process.stdin.close()
        process.wait(5)  # its leader ended by itself, at the end of its input
    assert not processes.GROUPS.running  # its context ended
    try:
        processes.kill_all()
        assert _ended(child)
    finally:
        go_on.set()
        stopping.join(35)


def test_an_exception_stops_the_group_also_once_its_leader_ended(
    tmp_path: Path, reaped: Reaped
) -> None:
    """Given up on, what the leader left goes with it, unlike once it ended by itself."""
    children: list[int] = []

    def interrupted() -> None:
        command = ["sh", "-c", "sleep 30 & echo $! > child"]
        with processes.started(command, cwd=tmp_path) as process:
            process.wait(5)
            children.append(_child(tmp_path, reaped))
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        interrupted()
    assert _ended(children[0])


def test_kill_all_reaches_a_group_still_being_stopped_once_its_context_ended(
    tmp_path: Path, reaped: Reaped
) -> None:
    """The leader ends on SIGTERM, its context with it; its child, ignoring SIGTERM and holding
    no pipe, waits for the grace of `stop_all`, which a second signal cuts short."""
    leaves = "sh -c \"trap '' TERM; echo \\$\\$ > child; exec sleep 30\" >/dev/null 2>&1 & wait"
    results: list[subprocess.CompletedProcess[str]] = []
    running = threading.Thread(
        target=lambda: results.append(processes.run(["sh", "-c", leaves], timeout=60))
    )
    with contextlib.chdir(tmp_path):
        running.start()
        child = _child(tmp_path, reaped)
    stopping = threading.Thread(target=processes.stop_all, kwargs={"grace": 30})
    stopping.start()
    try:
        running.join(5)
        assert [result.returncode for result in results] == [-signal.SIGTERM]
        assert not processes.GROUPS.running  # its context ended
        started = time.monotonic()
        processes.kill_all()
        assert _ended(child)
        assert time.monotonic() - started < 5
    finally:
        stopping.join(35)
    assert not stopping.is_alive()


def test_a_signal_is_named_as_this_machine_names_it() -> None:
    assert [processes.signal_name(number) for number in (15, 9, None, 99)] == [
        "SIGTERM",
        "SIGKILL",
        None,
        None,
    ]
