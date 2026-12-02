"""The AppArmor profile that lets the Desktop's Electron use Chromium's sandbox.

Ubuntu (from 24.04) lets only programs with a profile create user namespaces, which the sandbox
needs; without one, Electron aborts at start. Ubuntu ships such profiles for Chrome and VS Code.
"""

import os
import shlex
from pathlib import Path

from hephaistos.core.utils.paths import read_stripped

RESTRICTION = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
NAME = "hephaistos-desktop"
INSTALLED = Path("/etc/apparmor.d") / NAME


def needed() -> bool:
    """Whether this Machine restricts user namespaces to programs with a profile."""
    return read_stripped(RESTRICTION) == "1"


def profile_text(electron: Path) -> str:
    """Our profile for the Electron at this path: allows everything, user namespaces included.

    AppArmor matches a program by its path with symlinks resolved, so the profile names that one:
    it also covers an Electron reached through a link, e.g. a worktree's `gui/` borrowing it.
    """
    electron = Path(os.path.realpath(electron))
    return (
        "# Written by `hephaistos desktop install`: lets the desktop app's Electron use Chromium's"
        " sandbox.\n"
        "abi <abi/4.0>,\n"
        "include <tunables/global>\n\n"
        f'profile {NAME} "{electron}" flags=(unconfined) {{\n'
        "  userns,\n\n"
        f"  include if exists <local/{NAME}>\n"
        "}\n"
    )


def _rules(text: str) -> list[str]:
    """A profile's lines but its comments, which AppArmor ignores: their wording may change."""
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def is_installed(electron: Path) -> bool:
    """Whether our profile is installed for the Electron at this path, as its rules go."""
    try:
        # Only compared: bytes that are not UTF-8, which ours has none of, as `�`.
        installed = INSTALLED.read_bytes().decode(errors="replace")
    except OSError:
        return False
    return _rules(installed) == _rules(profile_text(electron))


def commands(source: Path) -> list[list[str]]:
    """What installs the profile written to `source`, and loads it; as root."""
    return [
        ["install", "-m", "644", str(source), str(INSTALLED)],
        ["apparmor_parser", "-r", str(INSTALLED)],
    ]


def removal_commands() -> list[list[str]]:
    """What unloads the profile and removes it; as root."""
    return [["apparmor_parser", "-R", str(INSTALLED)], ["rm", str(INSTALLED)]]


def script(commands: list[list[str]]) -> str:
    """Commands as one shell line, for one sudo."""
    return " && ".join(shlex.join(command) for command in commands)
