"""What users do to Terminals: create, attach, rename and kill them, for the CLI and the Server.

Each observes first, so that it acts on what the Keeper holds now, then acts on the Keeper
outside any transaction, then observes again: State always comes from the one comparison
(`observers/terminals.py`). A Terminal whose session is gone, lost or ended so, has none to act
on, so its row alone changes.
"""

import contextlib
import os
import shlex
import stat
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hephaistos.core import config
from hephaistos.core.db.sessions import ReadSession, read_session, write_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.state import terminals as state
from hephaistos.core.state.terminals import NAMES, TerminalState, TerminalStatus
from hephaistos.core.terminals.keeper import (
    AttachedElsewhereError,
    Keeper,
    KeeperError,
    LeftoversUnknownError,
    NameTakenError,
    NoSuchSessionError,
    ProgramRunningError,
    Session,
)
from hephaistos.core.terminals.tmux import TmuxKeeper, listable, login_shell
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.paths import Paths, absolute, short_path, stat_or_none
from hephaistos.core.utils.text import check_utf8, escaped, is_utf8
from hephaistos.core.utils.times import local_time_text

MAX_TRIES = 100  # default names tried while others take them meanwhile


def _taken_text(name: str, status: TerminalStatus = TerminalStatus.OPEN) -> str:
    """Why `name` cannot be given: a Terminal of that status has it; one ended or lost may go."""
    if status is TerminalStatus.OPEN:
        return f"a terminal named {escaped(name)} exists; choose another name"
    article = "an" if status is TerminalStatus.ENDED else "a"
    which = f"{article} {status} terminal named {escaped(name)}"
    done = {TerminalStatus.ENDED: "close", TerminalStatus.CLOSING: "kill"}.get(status, "remove")
    run = shlex.join(["hephaistos", "terminal", "kill" if done == "kill" else "close", name])
    return f"{which} exists; run `{run}` to {done} it, or choose another name"


def _shell_closed_text(name: str, environment: Mapping[str, str], when: str = "") -> str:
    """Why a Terminal of a shell is gone `when`, e.g. ` before attaching`, and what to check."""
    shell = escaped(login_shell(environment))
    return (
        f"terminal {escaped(name)} closed{when}: its shell, {shell}, exited;"
        " check SHELL, or the profile of that shell"
    )


def _observed(
    paths: Paths, keeper: Keeper, command: Mapping[uuid.UUID, tuple[str, ...]] | None = None
) -> None:
    """Observes; raises KeeperError if the Keeper cannot be asked, saying why."""
    result = observer.observe(paths, keeper, command=command)
    if result.error is not None:
        raise KeeperError(result.error)


def _directory(directory: Path) -> Path:
    """`directory` absolute, symlinks resolved; raises HephaistosError unless one we can enter."""
    resolved = absolute(directory).resolve()
    try:
        info = stat_or_none(resolved)
    except OSError as error:  # e.g. PermissionError, in a directory that cannot be searched
        raise HephaistosError(f"{short_path(resolved)}: {error.strerror}") from None
    if info is None:
        raise HephaistosError(f"{short_path(resolved)}: No such file or directory")
    if not stat.S_ISDIR(info.st_mode):
        raise HephaistosError(f"{short_path(resolved)}: Not a directory")
    if not os.access(resolved, os.X_OK):
        raise HephaistosError(f"{short_path(resolved)}: Permission denied")
    if not is_utf8(str(resolved)):
        path = short_path(resolved)
        raise HephaistosError(f"{path} is not UTF-8, as terminals need; choose another directory")
    if not listable(str(resolved)):  # tmux would hold a session we cannot read back
        path = short_path(resolved)
        raise HephaistosError(
            f"{path} contains an ASCII separator (\\x1e or \\x1f), which terminals cannot start in;"
            " choose another directory"
        )
    return resolved


def _check_command(command: Sequence[str]) -> None:
    """Raises NotUTF8Error for an argument that is not UTF-8: a command is stored, and shown."""
    for argument in command:
        check_utf8(argument, "argument", "pass it in an environment variable instead")


def create(  # noqa: PLR0913 - all but the first two keyword-only
    paths: Paths,
    directory: Path,
    *,
    name: str | None = None,
    command: Sequence[str] | None = None,
    keeper: Keeper | None = None,
    environment: Mapping[str, str] = os.environ,
    size: tuple[int, int] | None = None,
) -> TerminalState:
    """Starts a Terminal in `directory`: `command`, else the login shell of the creator.

    Named `name`, else by the directory, the next free number; another process taking that
    name meanwhile moves it on to the next. `environment` is that of the creator; `size` that
    of the terminal about to attach to it, if any (`Keeper.create`).

    Returns it as observed right after: open, or ended if its command ended already, e.g. a typo,
    whose screen then shows why. One closed already, as its shell exited, is refused: nothing is
    left of it.
    """
    target = _directory(directory)
    if name is not None:
        NAMES.check(name)
    _check_command(command or ())
    keeper = keeper or TmuxKeeper.from_settings(paths)
    _observed(paths, keeper)
    refused: set[str] = set()
    for _ in range(MAX_TRIES):
        with read_session(paths) as session:
            existing = {terminal.name: terminal for terminal in state.on_this_machine(session)}
            chosen = name or state.default_name(session, target, refused)
        if name is not None and (taken := existing.get(name)):
            raise HephaistosError(_taken_text(name, taken.status))
        terminal_id = new_id()
        try:
            keeper.create(terminal_id, chosen, target, command, environment, size=size)
        except NameTakenError:
            if name is not None:  # e.g. a session started by hand, not observed yet
                raise HephaistosError(_taken_text(name)) from None
            refused.add(chosen)
            continue
        except NoSuchSessionError:
            pass  # gone already: found missing below
        hint = {terminal_id: tuple(command)} if command else None
        _observed(paths, keeper, command=hint)
        with read_session(paths) as session:
            created = state.by_id(session, terminal_id)
        if created is None or created.session_gone:
            if created is not None or not keeper.running():
                lost = f"terminal {escaped(chosen)} was lost right after it started"
                raise KeeperError(f"{lost}: the tmux server exited; create it again")
            if command is None:
                raise HephaistosError(_shell_closed_text(chosen, environment))
            # A command stays once ended: someone closed it.
            raise HephaistosError(f"terminal {escaped(chosen)} closed meanwhile")
        return created
    raise HephaistosError(
        f"no free name for a terminal in {short_path(target)} after {MAX_TRIES} tries"
    )


def _looked_up(session: ReadSession, terminal: str | uuid.UUID) -> TerminalState:
    """A Terminal by its name, or by its ID, e.g. for the Server, as names change."""
    if isinstance(terminal, str):
        return state.by_name(session, terminal)
    found = state.by_id(session, terminal)
    if found is None:
        raise state.NoSuchTerminalError(str(terminal))
    return found


def rename(
    paths: Paths, terminal: str | uuid.UUID, new_name: str, *, keeper: Keeper | None = None
) -> TerminalState:
    """Renames a Terminal, by name or ID; refused if `new_name` is invalid or taken."""
    NAMES.check(new_name)
    keeper = keeper or TmuxKeeper.from_settings(paths)
    _observed(paths, keeper)
    with read_session(paths) as session:
        found = _looked_up(session, terminal)
        others = {other.name: other for other in state.on_this_machine(session)}
    name = found.name
    if new_name == name:
        return found
    if taken := others.get(new_name):
        raise HephaistosError(_taken_text(new_name, taken.status))
    if found.session_gone or found.status is TerminalStatus.CLOSING:
        with write_session(paths) as session:
            state.rename_lost(session, found, new_name)
    else:
        try:
            keeper.rename(name, new_name)
        except NameTakenError:
            raise HephaistosError(_taken_text(new_name)) from None
        except NoSuchSessionError:
            _observed(paths, keeper)
            raise state.NoSuchTerminalError(name) from None
    _observed(paths, keeper)
    with read_session(paths) as session:
        renamed = state.by_id(session, found.id)
    if renamed is None:
        raise state.NoSuchTerminalError(new_name)
    return renamed


def _time_text(value: datetime) -> str:
    """A time for a line in a Terminal, local, to the minute: `2026-11-16 18:03`."""
    return local_time_text(value, "minutes")


def _enterable(directory: Path) -> bool:
    return directory.is_dir() and os.access(directory, os.X_OK)


def restored_in(lost: TerminalState) -> tuple[Path, str]:
    """Where a lost Terminal starts again, and what its hint says of it, if anything.

    In its last current directory, else where it started; where both are gone, in the nearest
    parent of the last that exists, but the root, else in the home directory.
    """
    wanted = lost.current_directory or lost.directory
    if _enterable(wanted):
        return wanted, ""
    if _enterable(lost.directory):
        start, where = lost.directory, short_path(lost.directory)
    elif parent := next((p for p in wanted.parents if p.parent != p and _enterable(p)), None):
        start, where = parent, short_path(parent)
    else:
        start, where = Path.home(), "the home directory"
    return start, f"; {short_path(wanted)} no longer exists, so it starts in {where}"


#: What a restored Terminal runs first: the dim line of its hint, then the login shell.
_RESTORING = 'printf "\\033[2m%s\\033[0m\\n" "$1"; exec "$2" -l'


def _restore(
    paths: Paths,
    keeper: Keeper,
    lost: TerminalState,
    environment: Mapping[str, str],
    size: tuple[int, int] | None,
) -> None:
    """Starts a lost Terminal again, with its ID and name, as a shell, where `restored_in` says.

    A dim line in it says so: that it is a new shell, why it was lost, when that was noticed and
    when it was last active, and what it ran, which does not start again: it may have been
    anything, e.g. a deployment; and where its directory is gone, where it starts instead.
    """
    directory, moved = restored_in(lost)
    because = lost.gone_because
    why = "its tmux session ended" if because is None else state.GONE_TEXTS[because]
    noticed = "" if lost.noticed_at is None else f"noticed {_time_text(lost.noticed_at)}; "
    hint = (
        f"hephaistos restored this terminal as a new shell, because {why}"
        f" ({noticed}last active {_time_text(lost.active_at)}); earlier output was lost"
    )
    if lost.command is not None:
        hint += f"; it ran {escaped(shlex.join(lost.command))}, which is not restarted"
    hint += moved
    shell = login_shell(environment)
    command = ["sh", "-c", _RESTORING, "sh", hint, shell]
    try:
        made = keeper.create(lost.id, lost.name, directory, command, environment, size=size)
    except NameTakenError:
        if any(session.terminal_id == lost.id for session in keeper.sessions()):
            return  # restored meanwhile by another process, e.g. a second attach
        # A session started by hand meanwhile, not observed yet.
        raise HephaistosError(_taken_text(lost.name)) from None
    except NoSuchSessionError:
        raise HephaistosError(
            _shell_closed_text(lost.name, environment, " as it was restored")
        ) from None
    with write_session(paths) as session:
        still = state.restored(session, lost)
    # An observation between the two, e.g. of the Watcher, adds the row back from the session
    # made, which carries the ID: a close meanwhile then goes unseen, and the new shell stays,
    # listed as open. Rare; a record of the IDs closed would prevent it, as in `state.update`.
    if not still:  # closed by another process meanwhile: what it asked for stands
        _end_made(keeper, made, lost)


def _end_made(keeper: Keeper, made: Session, lost: TerminalState) -> None:
    """Ends the session that a restore made of a Terminal closed meanwhile, and says so."""
    with contextlib.suppress(NoSuchSessionError):  # ended by that close already
        keeper.kill(made)
    raise HephaistosError(_closed_meanwhile_text(lost.name))


def _closed_meanwhile_text(name: str) -> str:
    return f"terminal {escaped(name)} closed meanwhile"


def _attach_command(
    keeper: Keeper, found: TerminalState, tty: str | None, *, gone: str | None = None
) -> list[str]:
    """The command that attaches to `found`; refused at a `tty` that it shows.

    E.g. at its own pane, or at a pane of another Terminal attached in it: its output would loop
    back into it.
    """
    listed = [session for session in keeper.sessions() if session.terminal_id == found.id]
    if not listed:
        raise HephaistosError(gone or _closed_meanwhile_text(found.name))
    if tty is not None and keeper.shows(listed[0], tty):
        raise HephaistosError(
            f"this command runs inside terminal {escaped(found.name)}, and a terminal cannot"
            " attach to itself; attach to it from another terminal emulator"
        )
    return keeper.attach_command(listed[0])


def attach(  # noqa: PLR0913 - all but the first two keyword-only
    paths: Paths,
    name: str,
    *,
    keeper: Keeper | None = None,
    environment: Mapping[str, str] = os.environ,
    tty: str | None = None,
    size: tuple[int, int] | None = None,
) -> tuple[TerminalState, list[str]]:
    """The Terminal named `name`, restored first if lost, and the command that attaches to it.

    One ended shows its last screen, as tmux keeps it; refused if its session is gone too, e.g.
    after a reboot, as there is nothing to show. `environment`, `tty` and `size` are those of the
    process attaching, `size` for one restored (`Keeper.create`): refused at a tty that the
    Terminal shows, as its output would loop back into it. Not by `HEPHAISTOS_TERMINAL`, which
    may have spread beyond it, e.g. into a tmux of the user whose server started inside it.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    found = restore(paths, name, keeper=keeper, environment=environment, size=size)
    return found, _attach_command(keeper, found, tty)


class StillRunningError(HephaistosError):
    """A lost Terminal is not restored while processes of it are left, e.g. one that ignored SIGHUP.

    With systemd, its new shell would end at once, as a second scope of the same name is refused;
    without, what is left of it would count as of the new one.
    """

    def __init__(self, name: str, left: Sequence[str]) -> None:
        """Creates the error, naming the Terminal, and the programs left of it."""
        super().__init__(
            f"{state.still_running_text(left)} in terminal {escaped(name)};"
            " kill it first, or open a new terminal"
        )


class ScopeUnreachableError(KeeperError):
    """What is left of a Terminal in a scope cannot be told, as the systemd user manager is silent.

    So what needs that is refused before anything is done to the Terminal: closing it, e.g.,
    would end its session, then not know what is left. It states the fact (`LeftoversUnknownError`):
    `lasting` where no user manager answers here, e.g. in some sudo or container shells, where
    the CLI says where to do `done` instead; else it did not answer in time, which may pass.
    """

    def __init__(self, terminal: TerminalState, done: str, unknown: LeftoversUnknownError) -> None:
        """Creates the error, naming the Terminal, what is refused, e.g. `close`, and why."""
        runs = "runs" if terminal.status is TerminalStatus.OPEN else "ran"
        again = "" if unknown.lasting else "; try again"
        super().__init__(
            f"terminal {escaped(terminal.name)} {runs} in a systemd scope, and {unknown.why}{again}"
        )
        self.done = done
        self.lasting = unknown.lasting


def _check_reachable(keeper: Keeper, terminal: TerminalState, done: str) -> None:
    """Raises ScopeUnreachableError where what is left of `terminal` cannot be told here.

    Not for one of an earlier boot, of which nothing is left.
    """
    if terminal.boot_id != observer.boot_id():
        return
    try:
        keeper.check_leftovers(terminal.id, scoped=terminal.scoped)
    except LeftoversUnknownError as unknown:
        raise ScopeUnreachableError(terminal, done, unknown) from None


def restore(
    paths: Paths,
    terminal: str | uuid.UUID,
    *,
    keeper: Keeper | None = None,
    environment: Mapping[str, str] = os.environ,
    size: tuple[int, int] | None = None,
) -> TerminalState:
    """A Terminal by name or ID, started again first if lost (`restored_in`), as observed then.

    Refused for one ended whose session is gone too, e.g. after a reboot, as nothing of it is
    left to show. `environment` and `size` are those of the process about to show it, as for
    `create`; one open or ended stays as it is. One lost with processes left, in the same boot,
    is refused with StillRunningError, naming them; one whose remains cannot be told here, with
    ScopeUnreachableError. One that another process closes while it is restored is closed, its
    new session ended, and refused with HephaistosError, saying it closed meanwhile.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    _observed(paths, keeper)
    with read_session(paths) as session:
        found = _looked_up(session, terminal)
    if found.status is TerminalStatus.ENDED and found.gone_because is not None:
        what = "shell" if found.command is None else "command"
        close = shlex.join(["hephaistos", "terminal", "close", found.name])
        why = state.GONE_TEXTS[found.gone_because]
        raise HephaistosError(
            f"the {what} of terminal {escaped(found.name)} {state.ending_text(found)}, and its last"
            f" screen was lost because {why}; run `{close}` to remove it"
        )
    if found.status is TerminalStatus.CLOSING:
        raise HephaistosError(_closing_text(found))
    if found.status is TerminalStatus.LOST:
        _check_reachable(keeper, found, "restore")
        if leftovers := observer.leftovers_of(keeper, found):
            raise StillRunningError(found.name, leftovers)
        _restore(paths, keeper, found, environment, size)
        _observed(paths, keeper)
        with read_session(paths) as session:
            restored = state.by_id(session, found.id)
        if restored is None:  # closed meanwhile by another process, its session too
            raise HephaistosError(_closed_meanwhile_text(found.name))
        found = restored
    return found


def attach_created(
    paths: Paths,
    created: TerminalState,
    *,
    keeper: Keeper | None = None,
    environment: Mapping[str, str] = os.environ,
    tty: str | None = None,
) -> list[str]:
    """The command that attaches to a Terminal just created, by its ID, without observing again.

    So it attaches also if renamed meanwhile, and to the last screen of a command that ended; if
    its shell exited already, or someone closed it, it says so. `environment` is that of the
    creator, as for `create`.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    if created.command is None:
        gone = _shell_closed_text(created.name, environment, " before attaching")
    else:
        gone = f"terminal {escaped(created.name)} closed before attaching"
    return _attach_command(keeper, created, tty, gone=gone)


def _closing_text(found: TerminalState) -> str:
    """Why a closing Terminal shows nothing, and how to end it."""
    kill = shlex.join(["hephaistos", "terminal", "kill", found.name])
    return (
        f"terminal {escaped(found.name)} is closing, and"
        f" {state.still_running_text(found.still_running)} in it; run `{kill}` to kill it"
    )


#: Seconds a close waits for what runs in its Terminal to end on SIGHUP, as most programs do at
#: once: so that most closes return with it gone, and never show it closing.
SETTLE = 0.5
POLL = 0.1  # seconds between looks at what is left, while a close waits


@dataclass(frozen=True)
class Closed:
    """A Terminal closed: as it was before, and as it is now if closing, as processes are left.

    Or, killed while lost, as it is now (`lost`): what was left of it killed, it stays lost, to be
    restored.
    """

    was: TerminalState
    closing: TerminalState | None
    lost: TerminalState | None = None


class NotKilledError(HephaistosError):
    """A Terminal killed is closing still, or lost, as what is left of it could not be killed.

    E.g. a process of root in its scope, which SIGKILL from its user does not reach.
    """

    def __init__(
        self, name: str, left: Sequence[str], status: TerminalStatus = TerminalStatus.CLOSING
    ) -> None:
        """Creates the error, naming the Terminal, its status, and the programs left of it."""
        super().__init__(
            f"terminal {escaped(name)} is {status}, and {state.still_running_text(left)} in it,"
            " which could not be killed"
        )


def _settled(keeper: Keeper, terminal: TerminalState, until: float, *, kill: bool) -> list[str]:
    """Waits until nothing is left of a Terminal, or until `until` (monotonic seconds).

    With `kill`, it kills what it finds, each time, also what that started meanwhile. Returns
    the programs still running at the last look, none if none is, or if it has a session again,
    e.g. lost and restored by another process once what was left of it ended: what runs then is
    of that session, which the Keeper never kills (`Keeper.kill_leftovers`).
    """
    while leftovers := observer.leftovers_of(keeper, terminal):
        if kill:
            try:
                if not keeper.kill_leftovers(terminal.id, scoped=terminal.scoped):
                    return []
            except LeftoversUnknownError as error:
                raise error.named(terminal.name) from None
        if time.monotonic() >= until:
            return leftovers
        time.sleep(POLL)
    return []


def _end(  # noqa: PLR0913 - all but the first three keyword-only
    paths: Paths,
    keeper: Keeper,
    found: TerminalState,
    *,
    force: bool,
    only_at_prompt: bool,
    only_detached: bool,
) -> None:
    """Ends the session of a Terminal, as `close` asks: recorded first (`state.close_asked`).

    So that any observation that finds the session gone, also one of the Watcher meanwhile,
    makes it closing where processes of it are left, rather than one that closed by itself.
    The session is found by the ID of the Terminal, and ended by its own ID, so that a rename
    by hand meanwhile changes nothing. What is recorded goes again where the session is not
    ended, e.g. refused by `only_at_prompt` or `only_detached`, as tmux fails, or as the process
    is interrupted; where it dies first, observations drop it later (`state.CLOSE_TAKES`).
    """
    with write_session(paths) as session:
        state.close_asked(session, found, datetime.now(UTC))
    try:
        listed = [item for item in keeper.sessions() if item.terminal_id == found.id]
        if listed:  # else closed meanwhile: as asked
            keeper.kill(
                listed[0], force=force, only_at_prompt=only_at_prompt, only_detached=only_detached
            )
    except NoSuchSessionError:
        pass  # closed meanwhile: as asked
    except BaseException:  # e.g. refused, tmux failing, or KeyboardInterrupt: nothing ended
        with write_session(paths) as session:
            state.close_unasked(session, found)
        raise


def _attached(keeper: Keeper, found: TerminalState) -> bool:
    """Whether a client shows the session of a Terminal, as listed now."""
    return any(item.attached > 0 for item in keeper.sessions() if item.terminal_id == found.id)


def close(  # noqa: PLR0913 - all but the first two keyword-only
    paths: Paths,
    terminal: str | uuid.UUID,
    *,
    force: bool = False,
    only_at_prompt: bool = False,
    only_detached: bool = False,
    keeper: Keeper | None = None,
    wait: float = SETTLE,
) -> Closed:
    """Closes a Terminal, by name or ID: SIGHUP, or with `force` SIGKILL first.

    One ended closes, its last screen with it. Processes that ignore SIGHUP run on: it waits up to
    `wait` seconds for them, e.g. `terminals.kill_after_seconds`, after which they show; then it is
    closing, until none is left. With `force`, a closing one gets SIGKILL for what is left; what
    is left of it after `wait` raises NotKilledError, once stored.
    The row of one whose session is gone is removed, also of one whose session went meanwhile
    with its server, once nothing of it is left: what is, e.g. a program that ignored SIGHUP as
    its server ended, `force` kills first; otherwise it is closing, as since its session went.
    But one lost as asked, with `force`, only has what is left of it killed, and stays lost, to be
    restored (`Closed.lost`); what cannot be killed raises NotKilledError, saying it is lost.
    Of one of an earlier boot, nothing is left, so nothing is looked for, e.g. in its scope.
    One that closed meanwhile counts as closed; one lost that another process restores meanwhile
    is closed as it is then. One whose remains cannot be told here, as it ran
    in a scope of the systemd user manager, which does not answer here or did not in time, is
    refused at once with ScopeUnreachableError, before anything ends. With `only_at_prompt`, one
    open that is not at its prompt, as the Keeper finds it right before ending it, is refused
    with ProgramRunningError, which names what runs, and the Terminal: a command Terminal always
    is. With `only_detached`, one open or ended that a client shows, e.g. `terminal attach`, as
    the Keeper finds it right before ending it, is refused with AttachedElsewhereError, before
    what runs counts: for a Terminal View, whose own client detached first, so that it closes
    only as the last client goes.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    _observed(paths, keeper)
    with read_session(paths) as session:
        found = _looked_up(session, terminal)
    _check_reachable(keeper, found, "kill" if force else "close")
    at_prompt = only_at_prompt and found.status is TerminalStatus.OPEN
    if at_prompt and found.command is not None:
        if only_detached and _attached(keeper, found):
            raise AttachedElsewhereError(found.name)
        raise ProgramRunningError(found.name, found.program, found.id)
    if not found.session_gone:
        until = time.monotonic() + wait
        if found.status is not TerminalStatus.CLOSING:
            _end(
                paths,
                keeper,
                found,
                force=force,
                only_at_prompt=at_prompt,
                only_detached=only_detached,
            )
        leftovers = _settled(keeper, found, until, kill=force)
        _observed(paths, keeper)
        with read_session(paths) as session:
            found_now = state.by_id(session, found.id)
        if found_now is None or not found_now.session_gone:
            closing = (
                found_now if found_now and found_now.status is TerminalStatus.CLOSING else None
            )
            if closing is not None and force:
                raise NotKilledError(closing.name, leftovers or closing.still_running)
            return Closed(found, closing)
        found = found_now  # gone meanwhile, with its server: it is forgotten as well
    elif force and found.status is TerminalStatus.LOST:
        return _killed_lost(paths, keeper, found, wait)
    closed = _closed_gone(paths, keeper, found, force=force, wait=wait)
    if closed is not None:
        return closed
    # It has a session again, restored meanwhile by another process: closed as it is now.
    try:
        return close(
            paths,
            found.id,
            force=force,
            only_at_prompt=only_at_prompt,
            only_detached=only_detached,
            keeper=keeper,
            wait=wait,
        )
    except state.NoSuchTerminalError:  # gone by then, e.g. that restore found it closed
        return Closed(found, None)


def _closed_gone(
    paths: Paths, keeper: Keeper, found: TerminalState, *, force: bool, wait: float
) -> Closed | None:
    """Closes a Terminal whose session is gone, as `close` does; None if it has one again.

    Its row is removed, or closing while processes of it are left, only while its session is
    still gone: one restored meanwhile by another process has its session stored as observed
    after, and is left as it is.
    """
    # Nothing ends what is left of it, which ignored SIGHUP as its session went: no wait but
    # for what `force` kills. Nothing is left of one of an earlier boot, so nothing is looked for.
    leftovers = _settled(keeper, found, time.monotonic() + (wait if force else 0), kill=force)
    with write_session(paths) as session:
        if leftovers:
            state.close_gone(session, found)
        else:
            state.forget(session, found)
    _observed(paths, keeper)
    with read_session(paths) as session:
        found_now = state.by_id(session, found.id)
    closing = found_now if found_now and found_now.status is TerminalStatus.CLOSING else None
    if found_now is not None and not found_now.session_gone and closing is None:
        return None
    if closing is not None and force:
        raise NotKilledError(closing.name, leftovers)
    return Closed(found, closing)


def _killed_lost(paths: Paths, keeper: Keeper, found: TerminalState, wait: float) -> Closed:
    """Kills what is left of a lost Terminal, waiting up to `wait` for it to end; it stays lost.

    The observation after stores what is left of it then, nothing once all ended.
    """
    leftovers = _settled(keeper, found, time.monotonic() + wait, kill=True)
    _observed(paths, keeper)
    with read_session(paths) as session:
        found_now = state.by_id(session, found.id)
    if leftovers:
        raise NotKilledError(found.name, leftovers, TerminalStatus.LOST)
    return Closed(found, None, lost=found_now or found)


def forget_gone(paths: Paths, *, now: datetime | None = None) -> list[TerminalState]:
    """Forgets the Terminals whose session went `terminals.forget_after_days` ago or longer.

    Lost ones, and ended ones whose last screen went, by when they were found so; returns them.
    For the Daemon, as it starts and every day after, as it may run for longer than those days.
    """
    days = config.settings().terminals.forget_after_days
    if not days:
        return []
    with write_session(paths) as session:
        return state.forget_gone(session, (now or datetime.now(UTC)) - timedelta(days=days))
