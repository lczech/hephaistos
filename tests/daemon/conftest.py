import functools
import json
import os
import shlex
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from hephaistos.core.utils import processes
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import unit
from support import SlowGit, executable

#: Set in the process of a SlowGit as it sleeps, to the file that names it.
SLOW_VARIABLE = "PYTEST_SLOW_GIT"


@pytest.fixture
def slow_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SlowGit]:
    """A SlowGit, also for the Daemons that tests start; killed at the end if it still sleeps,
    with its child, each held by a pidfd once found to be that one, by its variable
    (`SLOW_VARIABLE`)."""
    bin_dir = tmp_path / "slow"
    bin_dir.mkdir()
    slow = SlowGit(
        *(tmp_path / name for name in ("hang", "git.pid", "stubborn", "child", "termed"))
    )

    def written(path: Path, value: str) -> str:
        """Writes `value` to `path` at once, for a test to read it whole."""
        return f"echo {value} > {path}.new && mv {path}.new {path}"

    stubborn = (
        f"(trap '' TERM; exec sleep 60) & {written(slow.child, '$!')}\n"
        f"trap 'touch {slow.termed}' TERM\n"
        f"{written(slow.started, '$$')}\n"
        "while :; do sleep 1; done"
    )
    keeps = f"exec env {SLOW_VARIABLE}={slow.started}"  # the variable, to find it by
    executable(
        bin_dir / "git",
        f'#!/bin/sh\n[ -e {slow.hang} ] || exec {shutil.which("git")} "$@"\n'
        "exec >/dev/null 2>&1\n"  # holding no pipe of the Daemon open
        f"[ -e {slow.stubborn} ] && {keeps} sh -c {shlex.quote(stubborn)}\n"
        f"{written(slow.started, '$$')}\n"
        f"{keeps} sleep 60\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield slow
    pids = [
        int(found.read_text(encoding="utf-8"))
        for found in (slow.started, slow.child)
        if found.exists()
    ]
    ours = functools.partial(
        processes.has_variable, variable=SLOW_VARIABLE, value=str(slow.started)
    )
    with processes.Held(pids, ours) as held:
        held.kill()


FAKE = Path(__file__).with_name("fake_systemd.py")


@pytest.fixture
def systemd(paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Fake systemctl and loginctl on the PATH, a fresh home for the unit, and a `hephaistos`
    script to install; yields that script. The fake's state is in $FAKE_SYSTEMD. Its Daemons run
    no Server, which `test_main` tries."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "loginctl"):
        executable(bin_dir / name, f"#!{sys.executable}\n{FAKE.read_text(encoding='utf-8')}")
    run = "from hephaistos.cli.main import run; run()"
    program = executable(
        bin_dir / "hephaistos", f"#!/bin/sh\nexec {sys.executable} -c '{run}' \"$@\"\n"
    )
    state = tmp_path / "systemd"
    state.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SYSTEMD", str(state))
    monkeypatch.setenv("FAKE_LINGER_DIR", str(tmp_path / "linger"))
    monkeypatch.setattr(unit, "LINGER_DIR", tmp_path / "linger")
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("HEPHAISTOS_WATCHER_INTERVAL", "1")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "config.toml").write_text("[server]\nenabled = false\n", encoding="utf-8")
    yield program
    started = state / "state.json"
    if started.exists() and (pid := json.loads(started.read_text(encoding="utf-8"))["pid"]):
        # Held once found to be the Daemon of this fake, by its variable.
        ours = functools.partial(processes.has_variable, variable="FAKE_SYSTEMD", value=str(state))
        with processes.Held([pid], ours) as held:
            held.kill()
