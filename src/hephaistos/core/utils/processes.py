"""Processes of this Machine, as the OS shows them."""

import logging
import subprocess
from collections.abc import Collection

from hephaistos.core.utils import logs

log = logging.getLogger(__name__)

PS = "ps"
TIMEOUT = 10.0  # seconds; ps only reads the kernel, so only a hung one takes long
_WARNED: set[tuple[str, str]] = set()  # each ps command and how it failed, warned of once


def _warn_once(ps: str, how: str, message: str, *args: object) -> None:
    if (ps, how) not in _WARNED:
        _WARNED.add((ps, how))
        log.warning(message, *args)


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
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            command, capture_output=True, text=True, check=False, timeout=TIMEOUT
        )
    except FileNotFoundError:
        _warn_once(
            ps, "missing", "%s is missing: which program runs in each terminal is unknown", ps
        )
        return {}
    except (OSError, subprocess.TimeoutExpired) as error:
        _warn_once(ps, "failed", "%s failed: %s", ps, error)
        return {}
    # procps exits with 1, saying nothing, where it finds none of them; a message on stderr says
    # it failed, which still leaves what it listed.
    if result.returncode != 0 and (message := result.stderr.strip()):
        why = message[: logs.QUOTED]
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
