"""tmux as the Keeper: one session with one pane per Terminal, on a socket of our own.

Every call runs the tmux client with our socket (`-L`) and our generated config (`-f`), so the
tmux of the user and `~/.tmux.conf` never come into it. Where the systemd user manager answers,
the server starts in a scope of its own, with the environment of that manager, and the process
of each Terminal in another one; see `scopes`.
"""

import dataclasses
import errno
import hashlib
import json
import logging
import os
import pwd
import re
import shutil
import socket
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from functools import cached_property
from pathlib import Path
from typing import cast

from hephaistos.core import config
from hephaistos.core.terminals.keeper import (
    TERMINAL_VARIABLE,
    AttachedElsewhereError,
    KeeperError,
    LeftoversUnknownError,
    Listing,
    NameTakenError,
    NoSuchSessionError,
    ProgramRunningError,
    Session,
)
from hephaistos.core.terminals.tmux_stream import (
    DEAD,
    ENDED_OPTION,
    TITLE,
    TmuxStream,
    ending,
    tmux_time,
)
from hephaistos.core.utils import logs, processes
from hephaistos.core.utils import scopes as scopes_module
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import (
    HOME_VARIABLE,
    Paths,
    paths_text,
    stat_or_none,
    write_atomically,
)
from hephaistos.core.utils.scopes import UserManager
from hephaistos.core.utils.text import escaped, is_utf8

log = logging.getLogger(__name__)

MINIMUM = (3, 2)  # 3.2a in practice: subscriptions, flow control and extended keys need it
MINIMUM_TEXT = "3.2a"
#: The first that reaps the process of each pane also when built with utempter; see `config_text`.
REAPS = (3, 6)
#: The first whose line in a dead pane we can extend, by `remain-on-exit-format`.
HINTS = (3, 3)
#: The first that starts a session made detached at the size given (`new-session -d -x -y`):
#: 3.2a starts it at `default-size` whatever they say.
SIZED = (3, 3)
TIMEOUT = 10.0  # seconds for one tmux command; tmux is local, so only a hung one takes long
DEFAULT_SOCKET = "hephaistos"
CONFIG_NAME = "tmux.conf"  # in the state directory

#: What tmux sets in each Terminal, removed there so that tmux stays out of sight.
HIDDEN = ("TMUX", "TMUX_PANE")
#: The D-Bus session bus, as the server sees it where we make the scopes: none. A tmux built with
#: systemd support asks the user manager over that bus for a scope for each pane, which stays,
#: empty, until logout where the program of the pane ends at once; ours do the job, and
#: `systemd-run` reaches the manager without that bus. Each Terminal gets the real one again.
NO_BUS = "unix:path=/nonexistent/hephaistos/bus"
BUS_VARIABLE = "DBUS_SESSION_BUS_ADDRESS"
#: With systemd, each Terminal runs in `<socket>-terminal-<ID>.scope` (`terminal_unit`): named by
#: the socket of its Keeper, which is unique to its HEPHAISTOS_HOME (`socket_name`).
TERMINAL_UNIT = "terminal"
#: An ID as `str(uuid.UUID)` writes it, in a glob of systemctl (fnmatch(3), systemctl(1)): so that
#: a glob of the scopes of one socket matches none of another, whose name may begin as the first.
_ID_GLOB = "-".join("[0-9a-f]" * length for length in (8, 4, 4, 4, 12))
#: What we start a program with, each running until it executes the program: what tmux gives as
#: the program of a pane while it starts, and of a dead pane. Not that of the Terminal: the
#: Keeper gives what the pane started instead, from `STARTED_OPTION`.
WRAPPERS = frozenset({"env", "systemd-run"})

#: Our options: on a session, the ID of its Terminal; on its pane, the name of the program it
#: started, e.g. `bash`; on the pane of a command, a marker that it is one, which keeps it once
#: ended; on the server, the config marker, and one for the job that reaps. That on a pane kept
#: once ended is `ENDED_OPTION`, which the stream reads too.
ID_OPTION = "@hephaistos_id"
STARTED_OPTION = "@hephaistos_started"
COMMAND_OPTION = "@hephaistos_command"
CONFIG_OPTION = "@hephaistos_config"
REAPING_OPTION = "@hephaistos_reaping"  # on the server, once its job that reaps runs

#: What a terminal emulator passes on to a new tab: the `update-environment` defaults of tmux,
#: with the Wayland display and the D-Bus session bus. A new Terminal takes them from its creator.
UPDATED_VARIABLES = (
    "DISPLAY",
    "KRB5CCNAME",
    "SSH_ASKPASS",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "SSH_CONNECTION",
    "WINDOWID",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
)

#: The fields of one pane in `list-panes`. tmux prints paths as they are, tabs and newlines
#: included; since 3.3 or so, it writes other control characters as octal escapes, e.g. `\037`,
#: leaving backslashes alone. So no separator is impossible: fields are separated by a tab, a
#: Unit Separator and a tab, and panes ended by a Record Separator and a newline, escaped or
#: not; a path holding those exactly would change the number of fields, which is checked.
_FIELDS = (
    "#{session_id}",
    f"#{{{ID_OPTION}}}",
    "#{session_name}",
    "#{session_path}",
    "#{pane_current_path}",
    "#{pane_current_command}",
    f"#{{{STARTED_OPTION}}}",  # what it gives while it starts, or once ended, see `WRAPPERS`
    "#{pane_pid}",
    "#{session_attached}",
    "#{session_created}",
    "#{session_activity}",
    "#{pane_dead}",
    f"#{{{ENDED_OPTION}}}",
    "#{pane_dead_status}",  # empty if a signal ended it
    "#{pane_dead_signal}",  # since 3.3; empty before
    "#{pane_dead_time}",  # since 3.3; empty before
    "#{?pane_start_command,1,0}",  # whether started with a command, e.g. by `split-window vim`
    f"#{{{CONFIG_OPTION}}}",
    "#{history_limit}",  # of the pane: `history-limit` as it was made; from tmux 3.7, as set since
    TITLE,  # without control characters, which tmux drops from a title as a program sets it
)
_SEPARATOR = "\t\x1f\t"
_END = "\x1e\n"
_FORMAT = _SEPARATOR.join(_FIELDS) + _END.rstrip("\n")
_ESCAPED = {"\t\\037\t": _SEPARATOR, "\\036\n": _END}  # as newer tmux prints them
_MALFORMED = "cannot parse how tmux lists its session"


@dataclasses.dataclass(frozen=True)
class _Unread:
    """A session of a Terminal that a listing could not read: the ID of the Terminal, and why."""

    terminal_id: uuid.UUID
    why: str


def _not_utf8(session: Session) -> str | None:
    """Why a session is not read: a name or path of it that is not UTF-8; None if all are.

    They are stored, and acted on as they are, e.g. its directory when it is restored: never with
    their bytes replaced, as that may name another.
    """
    for what, text in (
        ("name", session.name),
        ("directory", str(session.directory)),
        ("current directory", str(session.current_directory or "")),
    ):
        if not is_utf8(text):
            return f"its {what} {escaped(text)} is not UTF-8"
    return None


def listable(path: str) -> bool:
    """Whether a session that starts in `path` reads back from our listing.

    Not if the path holds a separator of it, as such or as tmux escapes it: its fields would not
    add up.
    """
    return not any(mark in path for mark in ("\x1e", "\x1f", *_ESCAPED))


# A failed command is told apart by state, never by the message of tmux, which only goes into
# ours (docs/development.md): whether the server answers on its socket, whether a session is
# still listed, whether a name is taken.


def parse_version(text: str) -> tuple[int, int] | None:
    """The version that `tmux -V` names, e.g. `tmux 3.2a` → (3, 2); `next-3.6` counts as 3.6.

    None if it names none, e.g. `tmux master`, or `tmux openbsd-7.5` on OpenBSD.
    """
    match = re.fullmatch(r"tmux (?:next-)?(\d+)\.(\d+)[a-z]?_?", text.strip())
    return (int(match[1]), int(match[2])) if match else None


@dataclasses.dataclass(frozen=True)
class Installation:
    """The tmux that we run."""

    executable: str
    text: str  # as `tmux -V` says it, e.g. `tmux 3.4`

    @property
    def version(self) -> tuple[int, int] | None:
        """Its version; None if it names none, e.g. `tmux master`."""
        return parse_version(self.text)

    @property
    def too_old(self) -> bool:
        """Whether it is older than we need; one that names no version is not."""
        version = self.version
        return version is not None and version < MINIMUM

    @property
    def may_miss_exits(self) -> bool:
        """Whether it may fail to reap the process of a pane: older than 3.6; see `config_text`."""
        version = self.version
        return version is not None and version < REAPS

    @property
    def hints(self) -> bool:
        """Whether we can extend the line it shows in a dead pane: since 3.3; see `config_text`."""
        version = self.version
        return version is None or version >= HINTS


def binary() -> str:
    """The tmux to run: `terminals.tmux.path`, found on the PATH unless it is a path."""
    path = config.settings().terminals.tmux.path
    return shutil.which(path) or path


#: What to do without tmux, or with one too old.
INSTALL_TEXT = f"install tmux {MINIMUM_TEXT} or later, or set terminals.tmux.path to one"


class MissingError(KeeperError):
    """tmux is not installed: there are no Terminals without it."""

    def __init__(self, binary: str) -> None:
        """The error for `binary` not found; `problem` says that without what to do."""
        self.problem = f"tmux is not installed ({binary} not found)"
        super().__init__(f"{self.problem}; {INSTALL_TEXT}")


def installation(binary: str, timeout: float = TIMEOUT) -> Installation:
    """The tmux that `binary` runs; raises KeeperError if it is not there or fails."""
    try:
        result = processes.run([binary, "-V"], timeout=timeout)
    except processes.CommandError as error:
        if error.missing:
            raise MissingError(binary) from None
        if error.timed_out:
            raise KeeperError(f"tmux timed out after {timeout:g} s") from None
        raise KeeperError(f"tmux failed: {error}") from None
    if result.returncode != 0:
        raise KeeperError(f"tmux -V failed: {processes.failure_text(result)}")
    return Installation(binary, result.stdout.strip())


_ESCAPE = re.compile(rb"\\([0-3][0-7]{2}|[abfrv$])")
_C_ESCAPES = {b"a": b"\a", b"b": b"\b", b"f": b"\f", b"r": b"\r", b"v": b"\v", b"$": b"$"}


def _unescaped(match: re.Match[bytes]) -> bytes:
    code = match[1]
    return _C_ESCAPES.get(code) or bytes([int(code, 8)])


def tmux_path(text: str) -> Path:
    r"""A path as tmux prints it, its escapes read where that names an existing path.

    Some builds, e.g. 3.4 on Ubuntu, write control characters and bytes that are not UTF-8 as
    escapes, `\037` or `\b` as in C, and `$` as `\$`, but a backslash as itself (those of
    conda-forge print them as they are): the escapes count where the path so read exists and the
    text as printed does not. Raises OSError where that cannot be told, e.g. PermissionError in a
    directory we cannot search.
    """
    printed = Path(text)
    if "\\" not in text:
        return printed
    decoded = Path(os.fsdecode(_ESCAPE.sub(_unescaped, os.fsencode(text))))
    found = decoded != printed and stat_or_none(decoded) is not None
    return decoded if found and stat_or_none(printed) is None else printed


def scope_of(pid: int | None) -> str | None:
    """The systemd scope a process runs in, from its cgroup (v2); None if in none, or ended."""
    if pid is None:
        return None
    try:
        text = paths_text(Path(f"/proc/{pid}/cgroup"))
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("0::"):
            unit = line.rsplit("/", 1)[-1]
            return unit if unit.endswith(".scope") else None
    return None


def terminal_unit(socket: str, terminal_id: uuid.UUID) -> str:
    """The scope a Terminal on `socket` runs in with systemd, without `.scope`.

    `hephaistos-terminal-<ID>` for the default socket, of the default home.
    """
    return f"{socket}-{TERMINAL_UNIT}-{terminal_id}"


def terminal_scopes(socket: str) -> str:
    """A glob of systemctl that matches the scopes of Terminals on `socket`, and only those.

    What `socket` holds of the glob's own characters (`*`, `?`, `[`) matches only itself, as the
    setting takes any name.
    """
    literal = re.sub(r"[*?[]", r"[\g<0>]", socket)
    return f"{literal}-{TERMINAL_UNIT}-{_ID_GLOB}.scope"


def _own_scope(socket: str, session: Session) -> bool:
    """Whether the process of a session on `socket` runs in the scope we start its Terminal in."""
    if not session.alive or session.terminal_id is None:
        return False
    return scope_of(session.pid) == f"{terminal_unit(socket, session.terminal_id)}.scope"


def daemon_pid(status_file: Path) -> int | None:
    """The process of the Daemon, as its status file says while it runs; None if none says so.

    One that crashed leaves its process named, which another may have taken since.
    """
    try:
        found: object = json.loads(status_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    said = cast("dict[str, object]", found)
    pid = said.get("pid")
    running = said.get("stopped_at") is None
    return pid if running and isinstance(pid, int) and pid > 0 else None


def _with_programs(
    socket: str, panes: Mapping[str, Sequence[tuple[Session, bool]]]
) -> dict[str, Session]:
    """The first pane of each session, by key, with what runs in its panes, from one ps for all.

    Each pane comes with whether it was started with a command of its own: one split off so runs
    that command in the foreground of its terminal, as a shell at its prompt would be, so it
    counts as running; in the first pane, which hephaistos starts with one, the State tells a
    shell from a command.
    `tpgid` is that of the first pane; `in_foreground` and `running` count every pane, as
    closing ends them all. A dead pane has no group, as its process is gone: tmux before 3.8
    keeps its ID, which another may have by then. `scoped` is that of the first pane, from its
    cgroup, as a scope of a Terminal on `socket`.
    """
    pids = {pane.pid for each in panes.values() for pane, _ in each if pane.alive and pane.pid}
    groups = processes.foreground_groups(pids)
    found: dict[str, Session] = {}
    for key, each in panes.items():
        first = each[0][0]
        # Of each pane alive: whether its own process is in the foreground; None if unknown.
        waiting: list[bool | None] = []
        running = ""
        for index, (pane, command) in enumerate(each):
            if not pane.alive:
                continue
            group = groups.get(pane.pid) if pane.pid else None
            if index and command:  # a command split off runs while its pane lives
                waiting.append(False)
            else:
                waiting.append(None if group is None else group == pane.pid)
            if waiting[-1] is False and not running:
                running = pane.program
        found[key] = dataclasses.replace(
            first,
            tpgid=groups.get(first.pid) if first.alive and first.pid else None,
            in_foreground=bool(waiting) and all(waiting),
            running=running,
            scoped=_own_scope(socket, first),
        )
    return found


def _at_prompt(session: Session) -> bool:
    """Whether a session listed with what runs is at its prompt, as `kill` asks: or ended."""
    return session.ending is not None or session.in_foreground


def socket_name(setting: str, env: Mapping[str, str] = os.environ) -> str:
    """The name of the socket for the setting `terminals.tmux.socket`.

    `auto` gives `hephaistos`, or with HEPHAISTOS_HOME, a name unique to that directory, so that
    tests and scratch Daemons keep apart from the real Terminals.
    """
    if setting != "auto":
        return setting
    home = env.get(HOME_VARIABLE)
    if not home:
        return DEFAULT_SOCKET
    digest = hashlib.sha256(os.fsencode(Path(home).resolve())).hexdigest()
    return f"{DEFAULT_SOCKET}-{digest[:10]}"


def config_text(history_limit: int, *, reaping: bool = False, hinting: bool = False) -> str:
    """Our tmux config, ending with the marker that names it by its hash.

    The defaults of tmux, with only what the server needs on top; never the config of the user.
    The look and the keys stay those of tmux, but for Ctrl+D in a dead pane and the keys that make
    panes or windows (`ONE_PANE_KEYS`), so that attaching from the CLI is plain tmux; a client in
    control mode, as the GUI uses, shows no status bar and runs no key bindings. The server
    outlives its last session, so that no server means it crashed or was killed.

    A pane whose program ended stays, showing its last screen, unless it is not that of a command
    and its program exited: then the hook closes it at once, as a terminal emulator closes the tab
    of a shell that exited. So the pane of a command stays, and any a signal ended; the hook marks
    those it keeps. tmux runs it once it knows how the program ended, which it may learn only after
    the pane counts as dead: until then, a pane is not taken as ended.

    Ctrl+D closes a dead pane, as it closes a shell, and passes on to any other; with `hinting`,
    tmux 3.3 or later, the line tmux shows in a dead pane ends saying so.

    tmux before 3.6, built with utempter as Ubuntu's and Debian's are, sometimes misses the end of
    the process of a pane (tmux issue 4559), and so never runs the hook: the pane would stay dead,
    blank, until another child of the server ended. With `reaping`, a job of the server sends it
    SIGCHLD twice a second, as tmux 3.6 does itself, until the server ends; one job per server.
    """
    variables = " ".join(UPDATED_VARIABLES)
    body = f"""\
# The tmux config of hephaistos, generated from its settings: changes here are overwritten.
# The defaults of tmux, with only what its server needs on top.
set -g default-terminal xterm-256color
set -as terminal-features ",*:RGB"
set-environment -g COLORTERM truecolor
set -g extended-keys on
set -g focus-events on
set -s escape-time 10
set -s exit-empty off
set -g history-limit {history_limit}
set -g update-environment "{variables}"
set -g remain-on-exit on
set-hook -g pane-died {{ if-shell -F "{_CLOSED}" kill-pane "set-option -p {ENDED_OPTION} 1" }}
bind -n C-d if-shell -F "{DEAD}" kill-pane "send-keys C-d"
"""
    for key in ONE_PANE_KEYS:
        body += f'bind {key} display-message -d {ONE_PANE_SHOWN_MS} "{ONE_PANE_MESSAGE}"\n'
    if hinting:
        body += f'set -g remain-on-exit-format "{_DEAD_LINE}"\n'
    if reaping:  # once per server: sourced again, the config finds the job running
        job = f'set -g {REAPING_OPTION} 1 ; run-shell -b "{_REAPING}"'
        body += f'if-shell -F "#{{{REAPING_OPTION}}}" "" {{ {job} }}\n'
    digest = hashlib.sha256(body.encode()).hexdigest()[:12]
    return f"{body}set -g {CONFIG_OPTION} {digest}\n"


#: The keys of the prefix table that tmux binds to make a pane or a window, which our config binds
#: to `ONE_PANE_MESSAGE` instead, as a Terminal has one pane: `"` and `%` split, `c` makes a
#: window, `!` breaks a pane out into one; from tmux 3.7, `*` makes a pane (`new-pane`); from 3.8,
#: `Tab` and `BTab` make a floating one, and `@` joins a floating one or breaks one out. Those a
#: version does not bind show the message too. The prompt of tmux and its CLI still split; so do
#: the items of the default menus, `<` and `>`, and, from 3.8, which turns the mouse on, its
#: bindings: Ctrl and a drag make a floating pane, a right click opens those menus.
ONE_PANE_KEYS = ("'\"'", "%", "c", "!", "*", "Tab", "BTab", "@")
ONE_PANE_MESSAGE = (
    "one pane per terminal; open another with `hephaistos terminal create` or the GUI"
)
#: How long the message shows, unless a key closes it: `display-time` of tmux, 750 ms, is too
#: short to read a sentence.
ONE_PANE_SHOWN_MS = 4000

#: The line tmux shows in a dead pane, with `hinting`: what ended, how and when, and that Ctrl+D
#: closes it, e.g. `Command exited with status 1 at 2026-11-16 18:03; press Ctrl+D to close it`.
#: Short, as tmux cuts it at the width of the pane; the signal by its number, all tmux gives.
_DEAD_LINE = (
    f"#{{?#{{==:#{{{COMMAND_OPTION}}},1}},Command,Shell}} "
    "#{?#{!=:#{pane_dead_signal},},was killed by signal #{pane_dead_signal},"
    "#{?#{==:#{pane_dead_status},0},finished,exited with status #{pane_dead_status}}}"
    " at #{t/f/%Y-%m-%d %H#:%M:pane_dead_time}; press Ctrl+D to close it"
)

#: What the job that reaps for tmux before 3.6 runs: it ends with the server.
_REAPING = "while kill -s CHLD #{pid} 2>/dev/null; do sleep 0.5; done"

#: Whether the hook closes a pane that died: its program exited, and it is not that of a command.
_CLOSED = f"#{{&&:#{{!=:#{{pane_dead_status}},}},#{{!=:#{{{COMMAND_OPTION}}},1}}}}"


def config_digest(text: str) -> str:
    """The hash that the marker in `text` names."""
    return text.rstrip("\n").rsplit(" ", 1)[-1]


def _literal(text: str) -> str:
    """Text tmux expands as a format, e.g. the name or directory of a new session, kept as it is.

    Each `#` doubled, except in a run of them before `[`, which tmux keeps as it is (a style).
    """
    return _escaped(_HASHES.sub(lambda run: run[0] if run[2] else run[1] * 2, text))


_HASHES = re.compile(r"(#+)(\[?)")


def _escaped(argument: str) -> str:
    """An argument as tmux reads it literally: one ending in `;` would end a command there.

    Every argument holding a name, a path or a value goes through it.
    """
    return f"{argument[:-1]}\\;" if argument.endswith(";") else argument


def login_shell(environment: Mapping[str, str]) -> str:
    """The shell of the user: SHELL in the environment of the creator, else that of the account."""
    return environment.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"


#: Sessions without a name already logged, by socket and ID: once is enough, not each pass.
_UNNAMED: set[tuple[str, str]] = set()


def _id(text: str) -> uuid.UUID | None:
    """The ID of a Terminal as tmux holds it; None if none, or not one.

    Only as we write it, `str(uuid.UUID)`: other spellings `uuid.UUID` reads, e.g. in upper case,
    are not one, so that the text tmux holds and compares names one ID only.
    """
    try:
        found = uuid.UUID(text)
    except ValueError:
        return None
    return found if str(found) == text else None


class TmuxKeeper:
    """Keeps Terminals alive in tmux; see the module docstring."""

    def __init__(  # noqa: PLR0913 - keyword-only, each a setting or a stand-in for tests
        self,
        *,
        binary: str,
        socket: str,
        config_file: Path,
        history_limit: int,
        detect_user_manager: Callable[[], UserManager | None] = scopes_module.detect,
        timeout: float = TIMEOUT,
        daemon_status: Path | None = None,
    ) -> None:
        """A Keeper running `binary` on `socket`, its config written to `config_file`.

        `daemon_status` is the status file of the Daemon of its Machine, which names its process.
        """
        self.binary = binary
        self.socket = socket
        self.config_file = config_file
        self.history_limit = history_limit
        self.config = config_text(history_limit)  # until `check` knows the version of tmux
        self.timeout = timeout
        self._detect_user_manager = detect_user_manager
        self._user_manager_unanswered = False  # the user manager did not answer in time
        self.daemon_status = daemon_status
        self._checked = False
        self.version: tuple[int, int] | None = None  # once `check` found it

    @classmethod
    def from_settings(cls, paths: Paths, env: Mapping[str, str] = os.environ) -> "TmuxKeeper":
        """The Keeper as the settings of this Machine describe it."""
        settings = config.settings().terminals
        return cls(
            binary=binary(),
            socket=socket_name(settings.tmux.socket, env),
            config_file=paths.state_dir / CONFIG_NAME,
            history_limit=settings.history_limit,
            daemon_status=paths.daemon_status,
        )

    @cached_property
    def user_manager(self) -> UserManager | None:
        """The systemd user manager, asked once, when first needed; None where it does not answer.

        Also where it did not answer in time, which may pass: then `_user_manager_unanswered`, and
        a new Keeper asks again.
        """
        try:
            return self._detect_user_manager()
        except scopes_module.UnansweredError:
            self._user_manager_unanswered = True
            return None

    # Running tmux.

    def _options(self) -> list[str]:
        """What every tmux command of ours starts with: UTF-8, our socket and our config."""
        # -u: UTF-8 whatever the locale, else tmux prints `_` for each other character.
        return ["-u", "-L", self.socket, "-f", str(self.config_file)]

    def _client(
        self, *args: str, env: Mapping[str, str] | None = None, scoped: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Runs a tmux command on our socket; `scoped`, in a scope, with the systemd environment."""
        command = [self.binary, *self._options(), *args]
        if scoped and self.user_manager:
            command = self.user_manager.command(
                command, unit=None, description="hephaistos tmux server"
            )
            # The directory of the socket is that of the caller, whatever the environment of the
            # manager says.
            keep = {name: os.environ[name] for name in ("TMUX_TMPDIR",) if name in os.environ}
            env = {**self.user_manager.environment, **keep, BUS_VARIABLE: NO_BUS}
        if scoped:
            # The server is of no Terminal, though started in one: else it, and the job that
            # reaps, would count as left running in that Terminal once closed (`leftovers`).
            env = {
                name: value
                for name, value in (os.environ if env is None else env).items()
                if name != TERMINAL_VARIABLE
            }
        try:
            result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
                command, capture_output=True, check=False, timeout=self.timeout, env=env
            )
        except FileNotFoundError:
            raise MissingError(self.binary) from None
        except subprocess.TimeoutExpired:
            raise KeeperError(f"tmux timed out after {self.timeout:g} s") from None
        except OSError as error:
            if error.errno == errno.E2BIG:  # a fault of the caller, not of tmux, so no KeeperError
                raise HephaistosError(
                    f"the arguments for tmux {args[0]}, e.g. a command or a variable, are too long"
                    " (Argument list too long); shorten them"
                ) from None
            raise KeeperError(f"tmux failed: {error}") from None
        # Decoded here, not in text mode, whose universal newlines would turn a `\r` in a path into
        # `\n`; bytes that are not UTF-8 survive the round trip as surrogates.
        return subprocess.CompletedProcess(
            result.args,
            result.returncode,
            result.stdout.decode(errors="surrogateescape"),
            result.stderr.decode(errors="surrogateescape"),
        )

    def _failed(self, args: Sequence[str], result: subprocess.CompletedProcess[str]) -> KeeperError:
        """The error for a failed tmux command."""
        return KeeperError(f"tmux {args[0]} failed: {processes.failure_text(result)}")

    def _write_config(self) -> None:
        """Writes our config, unless the file holds it already.

        Atomically, as other processes may start a server from it meanwhile.
        """
        try:
            if self.config_file.read_text(encoding="utf-8") == self.config:
                return
        except OSError:
            pass
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        write_atomically(self.config_file, self.config)

    def check(self) -> None:
        """Raises KeeperError unless tmux is here and new enough; writes our config."""
        if self._checked:
            return
        found = installation(self.binary, self.timeout)
        if found.version is None:
            log.warning("unknown tmux version %r: taken as new enough", found.text)
        elif found.too_old:
            raise KeeperError(
                f"{found.text} is too old: terminals need tmux {MINIMUM_TEXT} or later;"
                " install a newer one, e.g. in your home directory, and set terminals.tmux.path"
                " to it"
            )
        self.version = found.version
        self.config = config_text(
            self.history_limit, reaping=found.may_miss_exits, hinting=found.hints
        )
        self._write_config()
        self._checked = True

    # Sessions.

    def _parsed(self, record: str) -> tuple[Session, bool, str] | _Unread | None:
        """The session of a pane, as that pane, whether it started with a command, and a marker.

        The marker is that of the config its server has.

        If malformed, logged, the ID of its Terminal, if it reads, and why it was not read; else
        None. The ID reads whatever a name or path holds, as it comes before them, after the key,
        e.g. `$3`. So for a path whose escapes cannot be told, as it lies in a directory we
        cannot search.
        """
        fields = record.split(_SEPARATOR)
        if len(fields) != len(_FIELDS):
            log.warning("skipped a tmux session that cannot be parsed: %r", record[: logs.QUOTED])
            found = _id(fields[1]) if len(fields) > 1 else None
            return None if found is None else _Unread(found, _MALFORMED)
        (
            key,
            terminal_id,
            name,
            directory,
            current,
            program,
            started,
            pid,
            attached,
            created,
            active,
            dead,
            kept,
            dead_status,
            dead_signal,
            dead_time,
            command,
            marker,
            history_limit,
            title,
        ) = fields
        if not name:  # e.g. one made by hand as `#`, which tmux 3.8 expands to nothing
            if (self.socket, key) not in _UNNAMED:
                _UNNAMED.add((self.socket, key))
                log.warning("left tmux session %s alone: it has no name; rename it to see it", key)
            found = _id(terminal_id)
            return None if found is None else _Unread(found, f"its tmux session {key} has no name")
        parsed_id = _id(terminal_id)
        if terminal_id and parsed_id is None:
            log.warning("tmux session %s has an invalid ID: %r", name, terminal_id)
        try:
            session = Session(
                key=key,
                terminal_id=parsed_id,
                id_text=terminal_id,
                name=name,
                directory=tmux_path(directory),
                current_directory=tmux_path(current) if current else None,
                program=started if program in WRAPPERS else program,
                pid=int(pid) if pid else None,  # a dead pane holds none since 3.8
                attached=int(attached),
                created_at=tmux_time(created),
                active_at=tmux_time(active),
                panes=1,
                history_limit=int(history_limit),
                title=title,
                ending=ending(dead, kept, dead_status, dead_signal, dead_time),
                alive=dead != "1",
            )
        except ValueError:
            log.warning("skipped a tmux session that cannot be parsed: %r", record[: logs.QUOTED])
            return None if parsed_id is None else _Unread(parsed_id, _MALFORMED)
        except OSError as error:  # e.g. a path in a directory we cannot search
            log.warning("skipped a tmux session that cannot be parsed: %r", record[: logs.QUOTED])
            # The path in `error` is one way to read it, so not named.
            why = f"cannot parse its directory from the tmux output: {error.strerror or error}"
            return None if parsed_id is None else _Unread(parsed_id, why)
        if (why := _not_utf8(session)) is not None:
            log.warning("left tmux session %s alone: %s", key, why)
            return None if parsed_id is None else _Unread(parsed_id, why)
        return session, command == "1", marker

    def sessions(self) -> list[Session]:
        """All sessions, each as its first pane, with the number of its panes; see `Keeper`."""
        return self._listing(programs=False).sessions

    def listing(self) -> Listing:
        """All sessions, as `sessions`, with what runs in them; and the IDs of those not read."""
        return self._listing(programs=True)

    def session_of(self, terminal_id: uuid.UUID) -> Session | None:
        """The session of a Terminal, as `sessions` lists it, if tmux lists it alone by its ID.

        None also where several hold the ID: which is that of the Terminal only an observation
        tells, which gives the others IDs of their own.
        """
        found = self._listing(programs=False, only=terminal_id).sessions
        return found[0] if len(found) == 1 else None

    def _listing(self, *, programs: bool, only: uuid.UUID | None = None) -> Listing:
        """All sessions, or that of the Terminal `only`; what runs in them only with `programs`.

        What runs in them takes a ps.
        """
        self.check()
        chosen = [] if only is None else ["-f", f"#{{==:#{{{ID_OPTION}}},{only}}}"]
        result = self._client("list-panes", "-a", *chosen, "-F", _FORMAT)
        if result.returncode != 0:
            if not self.running() or not self._keys():  # no server, or one without sessions
                return Listing([])
            # One with sessions: maybe started since, e.g. by another process; asked again. A
            # retry, as tmux has no command that lists the panes or says that no server runs
            # but by its message, which we never read (development.md, Principles).
            result = self._client("list-panes", "-a", *chosen, "-F", _FORMAT)
            if result.returncode != 0:
                raise self._failed(["list-panes"], result)
        # By key, each with whether it started with a command; more than one if split by hand.
        panes: dict[str, list[tuple[Session, bool]]] = {}
        unreadable: dict[uuid.UUID, str] = {}
        markers: set[str] = set()
        output = result.stdout
        for escape, raw in _ESCAPED.items():
            output = output.replace(escape, raw)
        for record in output.split(_END):
            if not record or (parsed := self._parsed(record)) is None:
                continue
            if isinstance(parsed, _Unread):
                unreadable.setdefault(parsed.terminal_id, parsed.why)
                continue
            session, command, marker = parsed
            markers.add(marker)
            panes.setdefault(session.key, []).append((session, command))
        if markers - {config_digest(self.config)}:
            self._load_config()
        found = (
            _with_programs(self.socket, panes)
            if programs
            else {key: each[0][0] for key, each in panes.items()}
        )
        sessions = [dataclasses.replace(found[key], panes=len(each)) for key, each in panes.items()]
        # A pane read, of a session with another pane that is not, still lists it.
        readable = {session.terminal_id for session in sessions}
        return Listing(
            sessions, {key: why for key, why in unreadable.items() if key not in readable}
        )

    def _load_config(self) -> None:
        """Loads our config into a running server that lacks it, e.g. one started by hand."""
        log.info("loading our tmux config into the server on socket %s", self.socket)
        result = self._client("source-file", _escaped(str(self.config_file)))
        if result.returncode != 0 and self.running():
            raise self._failed(["source-file"], result)

    @property
    def socket_path(self) -> Path:
        """Where tmux puts the socket that `-L` names: `$TMUX_TMPDIR/tmux-<uid>/`, else in /tmp."""
        directory = Path(os.environ.get("TMUX_TMPDIR") or "/tmp")  # noqa: S108 - as tmux does
        return directory / f"tmux-{os.getuid()}" / self.socket

    def running(self) -> bool:
        """Whether a server answers on our socket; a socket left by one that crashed does not."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(self.timeout)
            try:
                probe.connect(str(self.socket_path))
            except (FileNotFoundError, ConnectionRefusedError):
                return False
            except OSError as error:
                where = f"the tmux server at {self.socket_path}"
                raise KeeperError(f"cannot connect to {where}: {error}") from None
        return True

    def _keys(self) -> set[str]:
        """The IDs that tmux gives the sessions, e.g. `$3`; none without a server."""
        result = self._client("list-sessions", "-F", "#{session_id}")
        if result.returncode != 0:
            if not self.running():
                return set()
            raise self._failed(["list-sessions"], result)
        return set(result.stdout.split())

    def _taken(self, name: str, *, by_other_than: str | None = None) -> bool:
        """Whether a session is named `name`, other than the one with the ID `by_other_than`."""
        return any(s.name == name and s.key != by_other_than for s in self.sessions())

    def session(self, name: str, *, programs: bool = False) -> Session:
        """The session named `name`, what runs in it if `programs`; raises NoSuchSessionError."""
        for session in self._listing(programs=programs).sessions:
            if session.name == name:
                return session
        raise NoSuchSessionError(f"no terminal named {name}")

    def create(  # noqa: PLR0913 - `size` keyword-only
        self,
        terminal_id: uuid.UUID,
        name: str,
        directory: Path,
        command: Sequence[str] | None,
        environment: Mapping[str, str],
        *,
        size: tuple[int, int] | None = None,
    ) -> Session:
        """Starts a session; see `Keeper.create`.

        Detached, tmux starts it at `default-size`, 80x24, unless given `size` (from `SIZED`
        on; before, it starts so as before); once attached,
        it takes the size of the client used last (`window-size latest`). A shell whose prompt
        took two rows at 80 columns, started before a wider client attaches, redraws it a row too
        high after the reflow, over the last row of what was shown before it.

        Its ID is set by the same command list, so nobody sees it without one, and so is the
        marker of a command, which keeps its pane once ended, also one that ends at once.

        With systemd, its process runs in a scope of its own, `<socket>-terminal-<id>.scope`;
        the server makes none, as it has no session bus (`NO_BUS`), so the Terminal gets the bus
        of its creator, else that of the manager, else none.
        """
        self.check()
        self._stop_empty_scopes()
        variables = {name: environment[name] for name in UPDATED_VARIABLES if name in environment}
        variables[TERMINAL_VARIABLE] = str(terminal_id)
        # The server may have none, see `NO_BUS`: the bus of the creator, else that of the manager.
        if (
            BUS_VARIABLE not in variables
            and self.user_manager
            and BUS_VARIABLE in self.user_manager.environment
        ):
            variables[BUS_VARIABLE] = self.user_manager.environment[BUS_VARIABLE]
        pairs = [arg for item, value in variables.items() for arg in ("-e", f"{item}={value}")]
        program = list(command) if command else [login_shell(environment), "-l"]
        started = Path(program[0]).name
        # tmux sets these for each program it starts, with no option against it. Without them, a
        # `tmux` typed in the Terminal reaches the tmux of the user, as from any terminal emulator.
        hidden = [*HIDDEN, *([] if BUS_VARIABLE in variables else [BUS_VARIABLE])]
        program = ["env", *(arg for name in hidden for arg in ("-u", name)), *program]
        if self.user_manager:
            program = self.user_manager.command(
                program,
                unit=terminal_unit(self.socket, terminal_id),
                description=f"hephaistos terminal {name}",
            )
        args = [
            "new-session", "-d", "-s", _literal(name), "-c", _literal(str(directory)),
            *([] if size is None else ["-x", str(size[0]), "-y", str(size[1])]),
            *map(_escaped, pairs),
            *map(_escaped, program),
            ";", "set-option", ID_OPTION, str(terminal_id),  # without a target: the new session
            ";", "set-option", "-p", STARTED_OPTION, _escaped(started),  # its pane
            *([";", "set-option", "-p", COMMAND_OPTION, "1"] if command else []),  # its pane
        ]  # fmt: skip
        result = self._client(*args, scoped=not self.running())
        if result.returncode != 0:
            if self._taken(name):
                raise NameTakenError(f"a terminal named {name} exists already")
            raise self._failed(args, result)
        return self.session(name)

    def adopt(self, session: Session, terminal_id: uuid.UUID) -> uuid.UUID | None:
        """Sets the ID of the session; see `Keeper.adopt`.

        tmux compares and sets in one command, so two processes adopting at once agree. The
        session is named by its key, `$3`, single-quoted against tmux expanding `$`. An ID
        set by hand to text that cannot go into the comparison is replaced without one.
        """
        self.check()
        if not re.fullmatch(r"\$\d+", session.key):
            raise KeeperError(f"invalid tmux session key {session.key!r}")
        command = f"set-option -t '{session.key}' {ID_OPTION} {terminal_id}"
        if re.fullmatch(r"[\w-]*", session.id_text):
            condition = f"#{{==:#{{{ID_OPTION}}},{session.id_text}}}"
            setting = ["if-shell", "-F", "-t", session.key, condition, command]
        else:
            setting = ["set-option", "-t", session.key, ID_OPTION, str(terminal_id)]
        shown = f"#{{session_id}} #{{{ID_OPTION}}}"
        result = self._client(*setting, ";", "display-message", "-p", "-t", session.key, shown)
        if result.returncode != 0:
            if session.key not in self._keys():  # gone meanwhile
                return None
            raise self._failed(["if-shell"], result)
        key, _, found = result.stdout.strip().partition(" ")
        if key != session.key:  # gone: tmux showed another session instead
            return None
        return _id(found)

    def rename(self, name: str, new_name: str) -> None:
        r"""Renames a session; see `Keeper.rename`.

        Targeted by its ID, as tmux may print a name otherwise than it takes it, e.g. `a$b` as
        `a\$b` on Ubuntu; so for `kill`.
        """
        self.check()
        key = self.session(name).key
        result = self._client("rename-session", "-t", key, _literal(new_name))
        if result.returncode != 0:
            if key not in self._keys():
                raise NoSuchSessionError(f"no terminal named {name}")
            if self._taken(new_name, by_other_than=key):
                raise NameTakenError(f"a terminal named {new_name} exists already")
            raise self._failed(["rename-session"], result)

    def shows(self, session: Session, tty: str) -> bool:
        """Whether `session` shows the terminal at `tty`; see `Keeper.shows`.

        From its panes to the sessions that clients in them show, and on, by their ttys. Not by
        those of dead panes: tmux keeps the name of a pty it closed, which another may have now.
        """
        self.check()
        live = "#{session_id}\t#{?pane_dead,,#{pane_tty}}"
        panes = self._listed("list-panes", "-a", "-F", live)
        clients = self._listed("list-clients", "-F", "#{session_id}\t#{client_tty}")
        inside, ttys = {session.key}, set[str]()
        while True:
            ttys = {pane for key, pane in panes if key in inside and pane}
            shown = {key for key, client in clients if client in ttys} - inside
            if not shown:
                return tty in ttys
            inside |= shown

    def _listed(self, *args: str) -> list[tuple[str, str]]:
        """The pairs that a listing of tmux prints, one per line; none without a server."""
        result = self._client(*args)
        if result.returncode != 0:
            if not self.running():
                return []
            raise self._failed(args, result)
        return [
            (key, value)
            for line in result.stdout.split("\n")  # not splitlines(), which also splits at \r
            if line
            for key, _, value in [line.partition("\t")]
        ]

    def attach_command(self, session: Session) -> list[str]:
        """Plain `tmux attach-session`, by the ID of the session: tmux, as the user knows it."""
        return [self.binary, *self._options(), "attach-session", "-t", session.key]

    def stream(self, session: Session, size: tuple[int, int]) -> TmuxStream:
        """A client in control mode on `session`; see `Keeper.stream` and `tmux_stream`."""
        self.check()
        return TmuxStream([self.binary, *self._options()], self.version, session, size)

    def kill(
        self,
        session: Session,
        *,
        force: bool = False,
        only_at_prompt: bool = False,
        only_detached: bool = False,
    ) -> None:
        """Ends a session, by its ID (`key`), whatever it is named now; see `Keeper.kill`.

        With `force`, its scope and the processes in the session of its pane get SIGKILL first, as
        far as tmux still names its process: e.g. those a command left running when it ended.
        With `only_at_prompt` or `only_detached`, what runs and the clients attached are read from
        a listing right before ending it; a program started or a client attached in between still
        ends with it. tmux counts clients in control mode among those attached
        (`#{session_attached}`), e.g. the stream of a Terminal View. One not at its prompt where
        nothing was found running is listed once more, as its shell may have ended between tmux
        listing its pane and ps, e.g. closed by another client: gone then, it ended as asked.
        """
        self.check()
        gone = NoSuchSessionError(f"no terminal named {session.name}")
        if only_at_prompt or only_detached:
            session = self._listed_now(session, gone, programs=only_at_prompt)
            if only_at_prompt and not _at_prompt(session) and not session.running:
                session = self._listed_now(session, gone, programs=True)
            if only_detached and session.attached > 0:
                raise AttachedElsewhereError(session.name)
            if only_at_prompt and not _at_prompt(session):
                raise ProgramRunningError(
                    session.name, session.running, session.terminal_id, title=session.title
                )
        if force:
            self._kill_hard(session)
        result = self._client("kill-session", "-t", session.key)
        self._stop_empty_scopes()
        if result.returncode != 0:
            if session.key in self._keys():
                raise self._failed(["kill-session"], result)
            if not force:  # ended meanwhile
                raise gone
            # With `force`: gone with its processes, as it should.

    def _listed_now(self, session: Session, gone: NoSuchSessionError, *, programs: bool) -> Session:
        """`session` as listed now, with what runs in it if `programs`; raises `gone` if gone."""
        listed = [s for s in self._listing(programs=programs).sessions if s.key == session.key]
        if not listed:
            raise gone
        return listed[0]

    def _spared(self) -> set[int]:
        """The processes of no Terminal, nor what they start, besides the one asking: the Daemon.

        Its Watcher asks from a process of its own. Else a Daemon started in a Terminal, e.g. by
        `daemon run`, would keep it closing, and Kill would kill the Daemon.
        """
        pid = None if self.daemon_status is None else daemon_pid(self.daemon_status)
        return set() if pid is None else {pid}

    def _in_scope(self, terminal_id: uuid.UUID, *, scoped: bool) -> tuple[str, list[int]] | None:
        """The scope of a Terminal that ran in one, and the processes in it, none once it is gone.

        None for one that never did. Raises LeftoversUnknownError where systemd cannot be asked
        here, e.g. failing: what is left of it is unknown then, as a process in its scope may have
        removed `TERMINAL_VARIABLE` from its environment.
        """
        if not scoped:
            return None
        unit = f"{terminal_unit(self.socket, terminal_id)}.scope"
        try:
            cgroup = self._user_manager_of(terminal_id).cgroup(unit)
        except scopes_module.UnansweredError:
            # It answered `user_manager`, so this may pass.
            unknown = LeftoversUnknownError(str(terminal_id), "systemctl failed", lasting=False)
            raise unknown from None
        return unit, [] if cgroup is None else scopes_module.processes(cgroup)

    def _user_manager_of(self, terminal_id: uuid.UUID) -> UserManager:
        """The user manager, to ask about the scope of a Terminal; see `Keeper.check_leftovers`.

        Raises LeftoversUnknownError where it does not answer: lasting where `systemctl --user`
        fails, as it cannot connect to a user manager; passing where it did not answer within
        the timeout of `user_manager`, e.g. under load.
        """
        if self.user_manager:
            return self.user_manager
        if self._user_manager_unanswered:
            why = f"systemctl --user timed out after {scopes_module.TIMEOUT:g} s"
            raise LeftoversUnknownError(str(terminal_id), why, lasting=False)
        why = "systemctl --user cannot connect to the user manager"
        raise LeftoversUnknownError(str(terminal_id), why, lasting=True)

    def check_leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> None:
        """Raises LeftoversUnknownError where `leftovers` cannot tell here.

        See `Keeper.check_leftovers`.
        """
        if scoped:
            self._user_manager_of(terminal_id)

    def leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> list[str]:
        """What still runs of a Terminal whose session is gone; see `Keeper.leftovers`.

        For one that ran in a scope, the processes in it, none once it is gone: one started in
        another scope from inside, e.g. by `systemd-run --scope`, is no longer of it; where
        systemd cannot be asked, KeeperError. For one that never did, those whose environment
        names it (`TERMINAL_VARIABLE`), which the Terminal sets for its program: each passes it
        on to what it starts, unless it removes it, which hides what it starts then.
        """
        spared = self._spared()
        scope = self._in_scope(terminal_id, scoped=scoped)
        if scope is not None:
            found = processes.named(processes.apart_from(scope[1], spared))
        else:
            found = processes.with_variable(TERMINAL_VARIABLE, str(terminal_id), spared=spared)
        return list(dict.fromkeys(process.name for process in found))

    def kill_leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> bool:
        """SIGKILL for what `leftovers` finds: in its scope, else each process naming it.

        Each held first, checked to be of it still once held (`processes.Held`), then the sessions
        listed: a session of it holds its ID once listed, as tmux runs the list of commands that
        made it before the command of another client (`cmdq_next` in cmd-queue.c), so that what
        is held is of no session listed then. Not by its scope at once, by systemd, as a scope of
        the same name may start meanwhile. See `Keeper.kill_leftovers`, and `leftovers`.
        """
        spared = self._spared()
        scope = self._in_scope(terminal_id, scoped=scoped)
        if scope is None:
            found = processes.with_variable(TERMINAL_VARIABLE, str(terminal_id), spared=spared)
            pids = [process.pid for process in found]
            value = str(terminal_id)

            def still(pid: int) -> bool:
                return processes.has_variable(pid, TERMINAL_VARIABLE, value)
        else:
            unit, in_scope = scope
            pids = processes.apart_from(in_scope, spared)

            def still(pid: int) -> bool:
                return scope_of(pid) == unit

        with processes.Held(pids, still) as held:
            if not held.pids:
                return True
            listing = self._listing(programs=False)
            if terminal_id in {each.terminal_id for each in listing.sessions} | set(
                listing.unreadable
            ):
                return False
            held.kill()
        return True

    def _stop_empty_scopes(self) -> None:
        """Stops the scopes of Terminals that systemd keeps with no process, see `scopes`.

        E.g. that of one closed as it started; only those of its own socket, so of its own
        HEPHAISTOS_HOME (`terminal_scopes`). Called where a Terminal starts or ends, rare enough
        for the call to systemctl it takes.
        """
        if self.user_manager:
            self.user_manager.stop_empty(terminal_scopes(self.socket))

    def _kill_hard(self, session: Session) -> None:
        """SIGKILL for the processes of a session: in its scope, and in the session of its pane.

        Its scope is the one its process runs in: ours, or, on a server another started, one tmux
        may make, see `NO_BUS`. Never the scope of the server, which holds a session started by
        hand on ours.
        """
        if session.pid is None:
            return
        unit = scope_of(session.pid) if self.user_manager else None
        if unit is not None and self.user_manager and unit != scope_of(self._server_pid()):
            self.user_manager.kill(unit)
        # The process of the pane leads its session (tmux calls setsid), whose members its
        # children are.
        pkill = shutil.which("pkill") or "pkill"
        subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [pkill, "-KILL", "-s", str(session.pid)],
            capture_output=True,
            check=False,
            timeout=self.timeout,
        )

    def _server_pid(self) -> int | None:
        """The process of the server; None if it does not say."""
        result = self._client("display-message", "-p", "#{pid}")
        text = result.stdout.strip()
        return int(text) if result.returncode == 0 and text.isdecimal() else None
