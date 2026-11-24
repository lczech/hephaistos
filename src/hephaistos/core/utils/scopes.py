"""systemd scopes: running a process in a cgroup of its own, apart from what started it.

systemd stops a unit by killing its whole cgroup, and systemd-oomd kills whole cgroups under
memory pressure; a process stays in the cgroup of the process that forked it, however it
detaches. `systemd-run --user --scope` moves a command into a new scope of the user manager, then
becomes the command, keeping its process ID.

From systemd 258, systemd-run expands `$VARIABLE` in the command of a scope too, as in a unit's
`ExecStart=`; `--expand-environment=no`, from systemd 254, passes it on as it is, for its shell.

Where that command ends while its scope starts, e.g. killed at once, systemd 255 can keep the
scope active, empty, until logout; nothing joins such a scope again, so `stop_empty` stops it.
"""

import codecs
import logging
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

TIMEOUT = 5.0  # seconds for systemctl to answer; the user manager is local
CGROUPS = Path("/sys/fs/cgroup")  # cgroup v2
LITERAL_SINCE = 254  # the systemd that has `--expand-environment`
#: How `detect` failed last, None once it answers: each way of failing is logged once for as long
#: as it lasts, though each new Keeper asks again, e.g. each second while a Terminal closes in a
#: Daemon where the user manager never answers.
_failed: str | None = None


class UnansweredError(Exception):
    """systemctl failed, e.g. did not answer in time, which may pass: what it would show is unknown.

    What failed is logged.
    """


@dataclass(frozen=True)
class Scopes:
    """The systemd user manager, reachable: its environment, and a way into scopes of it."""

    systemd_run: str  # its path
    environment: Mapping[str, str]  # that of the manager, as the apps of a desktop session get it
    systemctl: str = "systemctl"  # its path
    literal: bool = False  # systemd-run takes `--expand-environment=no`

    def command(self, command: Sequence[str], *, unit: str | None, description: str) -> list[str]:
        """`command`, run in a new scope: named `unit` (`<unit>.scope`), else one systemd names."""
        named = [f"--unit={unit}"] if unit else []
        literal = ["--expand-environment=no"] if self.literal else []  # a `$` is for the command
        return [
            self.systemd_run,
            "--user",
            "--scope",
            "--quiet",
            "--collect",  # gone once it ends, even after a failure
            *literal,
            *named,
            f"--description={description}",
            "--",
            *command,
        ]

    def stop_empty(self, pattern: str) -> list[str]:
        """Stops the active scopes named as `pattern` (a glob) that hold no process; their names.

        One `systemctl show` lists the units in memory that match, as systemctl(1) expands a
        pattern, so that no layout of the cgroups of systemd is assumed, which systemd does not
        count as part of its API; each in a block of its own, the blocks separated by a blank
        line, as systemctl prints them (systemd 255), the man page saying nothing of it. A scope
        holds none where its `TasksCurrent`, which the pids controller counts, is 0 (`_empty`).
        Best effort: what fails is logged. A scope that is still starting, empty for a moment, is
        spared.
        """
        shown = _systemctl(
            self.systemctl,
            "show",
            "--property=Id,ActiveState,TasksCurrent,ControlGroup",
            "--",
            pattern,
        )
        if shown is None:
            return []
        empty = [
            _property(block, "Id")
            for block in shown.split("\n\n")
            if block.strip() and _property(block, "ActiveState") == "active" and _empty(block)
        ]
        if empty and _systemctl(self.systemctl, "stop", "--", *empty) is not None:
            log.info("stopped empty scopes: %s", " ".join(empty))
            return empty
        return []

    def cgroup(self, unit: str) -> Path | None:
        """The cgroup of `unit`, by its `ControlGroup`; None where it has none, e.g. ended.

        systemd names the cgroup of a unit by that property: how it lays out its cgroups is no
        API of it (systemd.io/CGROUP_DELEGATION). It shows none for a unit it does not know, e.g.
        a scope collected once empty (`--collect`). Raises UnansweredError where systemctl fails.
        """
        shown = _systemctl(self.systemctl, "show", "--property=ControlGroup", "--value", "--", unit)
        if shown is None:
            raise UnansweredError(unit)
        path = shown.strip()
        if not path:
            return None
        found = CGROUPS / path.lstrip("/")
        return found if found.is_dir() else None

    def kill(self, unit: str) -> None:
        """SIGKILL for every process of `unit`; best effort, what fails is logged."""
        _systemctl(self.systemctl, "kill", "--signal=SIGKILL", "--", unit)


def processes(cgroup: Path) -> list[int]:
    """The processes in a cgroup and the cgroups below it, by their `cgroup.procs`.

    Reading them is open to any program (systemd.io/CGROUP_DELEGATION); a zombie is not listed
    (cgroup v2 of Linux). None where the cgroup is gone meanwhile.
    """
    pids: set[int] = set()
    for listed in cgroup.glob("**/cgroup.procs"):  # its own too
        pids.update(int(line) for line in _read(listed).split() if line.isdecimal())
    return sorted(pids)


def _systemctl(systemctl: str, *args: str) -> str | None:
    """What `systemctl --user` prints, or None where it fails, logged."""
    try:
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [systemctl, "--user", *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=False,
            timeout=TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("systemctl %s failed: %s", args[0], error)
        return None
    if result.returncode != 0:
        log.warning("systemctl %s failed: %s", args[0], result.stderr.strip())
        return None
    return result.stdout


def _property(block: str, name: str) -> str:
    """The value of a property in what `systemctl show` prints for one unit."""
    return next(
        (line.partition("=")[2] for line in block.splitlines() if line.startswith(f"{name}=")), ""
    )


def _empty(block: str) -> bool:
    """Whether the unit `systemctl show` printed in `block` holds no process.

    By `TasksCurrent`; where systemd counts none (`[not set]`), as the pids controller is not
    enabled for the unit, by `populated 0` in the `cgroup.events` of its `ControlGroup`, as
    cgroup v2 documents it. Not where it has neither, e.g. as it has no cgroup.
    """
    tasks = _property(block, "TasksCurrent")
    if tasks.isdecimal():
        return int(tasks) == 0
    path = _property(block, "ControlGroup")
    if not path:
        return False
    return "populated 0" in _read(CGROUPS / path.lstrip("/") / "cgroup.events").splitlines()


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:  # gone meanwhile
        return ""


def parse_environment(text: str) -> dict[str, str]:
    """Variables from `systemctl show-environment`; lines it cannot read are skipped.

    It writes `NAME=value`, or `NAME=$'…'` with C escapes where a value has special characters.
    """
    variables: dict[str, str] = {}
    for line in text.splitlines():
        name, equals, value = line.partition("=")
        if not equals or not name:
            continue
        if len(value) >= len("$''") and value.startswith("$'") and value.endswith("'"):
            try:
                raw = codecs.escape_decode(value[2:-1].encode())[0]
            except ValueError:
                log.warning(
                    "skipped the systemd variable %s, which has an escape we cannot read", name
                )
                continue
            value = raw.decode(errors="surrogateescape")
        variables[name] = value
    return variables


def detect() -> Scopes | None:
    """The systemd user manager, if it answers here and systemd-run exists; else None.

    None where systemctl fails, e.g. on clusters, in containers or in an SSH session without a
    user manager, which it cannot connect to: that lasts. Raises UnansweredError where it did
    not answer within TIMEOUT, e.g. under heavy load, which may pass. A failure is logged once
    for each kind in a row, not each time it is asked, and its end once.
    """
    systemctl, systemd_run = shutil.which("systemctl"), shutil.which("systemd-run")
    if systemctl is None or systemd_run is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=False,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # Its manager is there but stuck, e.g. under heavy load: worth knowing, unlike its absence.
        _failing(
            "timeout",
            logging.WARNING,
            "no systemd scopes: systemctl did not answer within %g s",
            TIMEOUT,
        )
        raise UnansweredError("show-environment") from None
    except (OSError, subprocess.SubprocessError) as error:
        _failing("error", logging.INFO, "no systemd scopes: systemctl failed: %s", error)
        return None
    if result.returncode != 0:
        why = result.stderr.strip() or f"exit code {result.returncode}"
        _failing("status", logging.INFO, "no systemd scopes: %s", why)
        return None
    _answered()
    environment = parse_environment(result.stdout)
    return Scopes(
        systemd_run, environment, systemctl, literal=_version(systemd_run) >= LITERAL_SINCE
    )


def _failing(kind: str, level: int, message: str, *args: object) -> None:
    """Logs that `detect` failed so, e.g. `timeout`, unless the last failure logged was of it."""
    global _failed  # noqa: PLW0603 - one manager per process, asked by each new Keeper
    if kind != _failed:
        log.log(level, message, *args)
    _failed = kind


def _answered() -> None:
    """Logs that the user manager answers again, if a failure was logged."""
    global _failed  # noqa: PLW0603 - as in `_failing`
    if _failed is not None:
        log.info("systemd scopes again: the user manager answers")
    _failed = None


def _version(systemd_run: str) -> int:
    """The version of systemd that `systemd_run` is of, e.g. 255; 0 if it does not say."""
    try:
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [systemd_run, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.info("systemd-run --version failed: %s", error)
        return 0
    # The first line is e.g. `systemd 255 (255.4-1ubuntu8.18)`.
    match = re.match(r"systemd (\d+)", result.stdout)
    if match is None:
        log.info("systemd-run --version says no version: %r", result.stdout[:100])
        return 0
    return int(match.group(1))
