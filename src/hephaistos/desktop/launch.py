"""Starting the Desktop: Electron from the checkout, as the app that `gui/package.json` names."""

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import (
    EXECUTABLE_VARIABLE,
    TOKEN_VARIABLE,
    USER_DATA_VARIABLE,
    Paths,
    private_directory,
    shell_path,
)
from hephaistos.core.utils.text import check_utf8

PACKAGE = Path("gui")  # the GUI's npm package, in the checkout: also Electron's app
ELECTRON = PACKAGE / "node_modules" / "electron" / "dist" / "electron"
MAIN = PACKAGE / "desktop" / "dist" / "main.js"
NPM = f"uv run npm --prefix {PACKAGE}"
SETSID = "setsid"  # util-linux  # uv finds our Node only in the checkout

AS_NODE_VARIABLE = "ELECTRON_RUN_AS_NODE"  # set by editors built on Electron, e.g. VS Code

LOG_LIMIT = 1_000_000  # bytes, beyond which it starts anew
STARTUP = 2.0  # seconds a started Electron gets to fail, e.g. without its sandbox
POLL = 0.1


class DesktopError(HephaistosError):
    """The Desktop cannot start."""


@dataclass(frozen=True)
class Desktop:
    """The Desktop in a checkout."""

    checkout: Path

    @property
    def electron(self) -> Path:
        """Electron's binary, which npm downloads into the checkout."""
        return self.checkout / ELECTRON


def located(checkout: Path | None) -> Desktop:
    """The Desktop in the checkout hephaistos runs from, built or not; raises without one."""
    if checkout is None:
        raise DesktopError(
            "this hephaistos instance does not run from a checkout, so it has no desktop app yet"
        )
    return Desktop(checkout)


def find(checkout: Path | None) -> Desktop:
    """The Desktop in the checkout hephaistos runs from; raises, saying how to make it."""
    desktop = located(checkout)
    # Electron gets it as an argument, which Node decodes with `�` for bytes that are not UTF-8.
    remedy = "move it to a directory whose path is UTF-8"
    check_utf8(str(desktop.checkout), "the checkout of hephaistos", remedy)
    where = f"cd {shell_path(desktop.checkout)} && "
    if not desktop.electron.is_file():
        raise DesktopError(
            f"Electron is not installed: `{where}{NPM} ci && {NPM} run fetch-electron`"
        )
    if not (desktop.checkout / MAIN).is_file():
        raise DesktopError(f"the desktop app is not built: `{where}{NPM} run build`")
    return desktop


def environment(env: Mapping[str, str], paths: Paths, executable: Path) -> dict[str, str]:
    """The Desktop's environment: this one, plus what its main process needs to know.

    Its paths are UTF-8 (`Paths.from_environment`), as Node decodes them with `�` for other bytes;
    raises NotUTF8Error for an `executable` that is not.
    """
    check_utf8(str(executable), "the path of hephaistos", "install it at one that is UTF-8")
    kept = {name: value for name, value in env.items() if name != AS_NODE_VARIABLE}
    return kept | {
        EXECUTABLE_VARIABLE: str(executable),
        USER_DATA_VARIABLE: str(private_directory(paths.desktop_user_data)),
        TOKEN_VARIABLE: str(paths.token),
    }


def _log(paths: Paths) -> Path:
    """Where Electron's output goes; a long one starts anew, the running Desktop keeps its own."""
    private_directory(paths.state_dir)
    log = paths.desktop_log
    try:
        long = log.stat().st_size > LOG_LIMIT
    except FileNotFoundError:  # none yet, or removed meanwhile
        long = False
    if long:
        log.unlink(missing_ok=True)
    return log


def _ending(log: Path, lines: int = 5) -> str:
    """The last lines of the log, to show why Electron ended."""
    try:
        text = log.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def open_desktop(
    desktop: Desktop, paths: Paths, executable: Path, env: Mapping[str, str]
) -> int | None:
    """Starts the Desktop, apart from this process; returns its pid.

    Returns None if a Desktop was open already, which comes to the front instead.
    Raises DesktopError if Electron ends with an error within STARTUP seconds.
    """
    log = _log(paths)
    output = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        # In a session of its own, it outlives this command and its terminal. Through the
        # setsid command, as some Python builds lack posix_spawn's setsid; not leading a
        # process group, the spawned process becomes Electron, keeping its pid.
        pid = os.posix_spawnp(
            SETSID,
            [SETSID, str(desktop.electron), str(desktop.checkout / PACKAGE)],
            environment(env, paths, executable),
            file_actions=[
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                (os.POSIX_SPAWN_DUP2, output, 1),
                (os.POSIX_SPAWN_DUP2, output, 2),
            ],
        )
    finally:
        os.close(output)
    deadline = time.monotonic() + STARTUP
    while time.monotonic() < deadline:
        ended, status = os.waitpid(pid, os.WNOHANG)
        if ended:
            code = os.waitstatus_to_exitcode(status)
            if code == 0:
                return None
            raise DesktopError(
                f"the desktop app exited on start (exit code {code}); in {shell_path(log)}:\n"
                + _ending(log)
            )
        time.sleep(POLL)
    return pid
