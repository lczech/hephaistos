# ruff: noqa: T201, C901, PLR0912 - prints as systemctl does; one branch per command
"""Stands in for `systemctl --user` and `loginctl` in tests, as a script of either name.

Keeps its state in FAKE_SYSTEMD (a directory): `calls` lists each call, `state.json` whether our
unit is enabled and the pid it runs. It starts `ExecStart` of the unit in $HOME's
~/.config/systemd/user, with this environment, and stops it with SIGTERM. With
FAKE_SYSTEMD_UNAVAILABLE set, systemctl fails as without a user session; with
FAKE_SYSTEMD_SHOW_FAILS, only its `show` fails, as a manager stuck under load may.
"""

import getpass
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from hephaistos.core.utils import processes

UNIT = "hephaistos.service"
STATE = Path(os.environ["FAKE_SYSTEMD"])
READ_ONLY = frozenset({"show-environment", "daemon-reload", "show"})
UNIT_FILE = Path.home() / ".config" / "systemd" / "user" / UNIT


def _state() -> dict[str, object]:
    try:
        return json.loads((STATE / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"enabled": False, "pid": None, "status": None}


def _save(state: dict[str, object]) -> None:
    """Replaces the state at once: the Daemon calls too, so another call may be reading it."""
    temporary = STATE / f"state.{os.getpid()}.json"
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(STATE / "state.json")


def _alive(pid: object) -> bool:
    """Whether a process runs, not counting zombies (it was started by an earlier call)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, IndexError):  # gone, even while reading
        return False
    return isinstance(pid, int) and fields[0] != "Z"


def _start(state: dict[str, object]) -> None:
    if _alive(state["pid"]):
        return
    line = next(
        line
        for line in UNIT_FILE.read_text(encoding="utf-8").splitlines()
        if line.startswith("ExecStart=")
    )
    command = shlex.split(line.removeprefix("ExecStart=").replace("%%", "%"))
    log = (STATE / "daemon.log").open("a", encoding="utf-8")
    process = subprocess.Popen(command, stdout=log, stderr=log, start_new_session=True)
    state["pid"] = process.pid


def _stop(state: dict[str, object]) -> None:
    """SIGTERM for the Daemon started, held by a pidfd once it is found to be that one: of this
    FAKE_SYSTEMD, so that no other process that took its ID gets it (pidfd_open(2))."""
    pid = state["pid"]
    if _alive(pid):
        assert isinstance(pid, int)
        try:
            held = os.pidfd_open(pid)
        except ProcessLookupError:  # ended meanwhile
            held = None
        if held is not None:
            try:
                if processes.has_variable(pid, "FAKE_SYSTEMD", str(STATE)):
                    signal.pidfd_send_signal(held, signal.SIGTERM)
                    while _alive(pid):
                        time.sleep(0.02)
            finally:
                os.close(held)
    state["pid"] = None


def systemctl(args: list[str]) -> int:
    if args == ["--version"]:  # needs no user session
        print("systemd 255 (fake)")
        return 0
    if os.environ.get("FAKE_SYSTEMD_UNAVAILABLE"):
        print("Failed to connect to bus: No medium found", file=sys.stderr)
        return 1
    assert args[0] == "--user", args
    command, *rest = args[1:]
    state = _state()
    match command:
        case "show-environment" | "daemon-reload":
            pass
        case "show" if os.environ.get("FAKE_SYSTEMD_SHOW_FAILS"):
            print("Failed to get properties: Connection timed out", file=sys.stderr)
            return 1
        case "show":
            running = _alive(state["pid"])
            print(f"LoadState={'loaded' if UNIT_FILE.exists() else 'not-found'}")
            print(f"UnitFileState={'enabled' if state['enabled'] else 'disabled'}")
            print(f"ActiveState={'active' if running else 'inactive'}")
            print("ExecMainStatus=0")
            print(f"MainPID={state['pid'] if running else 0}")
        case "enable":
            state["enabled"] = True
            if "--now" in rest:
                _start(state)
        case "disable":
            state["enabled"] = False
            if "--now" in rest:
                _stop(state)
        case "start":
            _start(state)
        case "stop":
            _stop(state)
        case "restart":
            _stop(state)
            _start(state)
        case _:
            print(f"unknown command {command}", file=sys.stderr)
            return 1
    if command not in READ_ONLY:  # else it might save over what another call saved meanwhile
        _save(state)
    return 0


def loginctl(args: list[str]) -> int:
    assert args == ["enable-linger"], args
    linger = Path(os.environ["FAKE_LINGER_DIR"])
    linger.mkdir(parents=True, exist_ok=True)
    (linger / getpass.getuser()).touch()
    return 0


if __name__ == "__main__":
    name, args = Path(sys.argv[0]).name, sys.argv[1:]
    with (STATE / "calls").open("a", encoding="utf-8") as calls:
        calls.write(shlex.join([name, *args]) + "\n")
    sys.exit(systemctl(args) if name == "systemctl" else loginctl(args))
