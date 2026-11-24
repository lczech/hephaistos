"""Observes the Terminals of this Machine: the Keeper first, then one write session."""

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

from hephaistos.core import config
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.state import terminals as state
from hephaistos.core.state.terminals import Changes, TerminalState, TerminalStatus
from hephaistos.core.terminals.keeper import Keeper, KeeperError, LeftUnknownError, Listing, Session
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.paths import Paths

log = logging.getLogger(__name__)

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # by Linux: new at each boot
UNKNOWN_BOOT = "unknown"  # elsewhere: then only a dead server makes Terminals lost


@dataclass(frozen=True)
class Result:
    """What one observation did."""

    changes: Changes | None  # None if the Keeper could not be asked
    error: str | None = None  # why not, if this Machine has Terminals; else that is no news


def boot_id(path: Path = BOOT_ID) -> str:
    """The ID of this boot, or UNKNOWN_BOOT where there is none."""
    try:
        return path.read_text().strip() or UNKNOWN_BOOT
    except OSError:
        return UNKNOWN_BOOT


def _adopted(keeper: Keeper, found: list[Session], stored: list[TerminalState]) -> list[Session]:
    """`found`, each with an ID of its own; gone ones are left out.

    Adopts those without one, with an invalid one, or with one another session has (copied by
    hand, say). A session named like a Terminal whose session is gone, lost or ended, takes the ID
    of that one, e.g. one started by hand after a reboot.
    """
    names = {terminal.id: terminal.name for terminal in stored}
    lost = {t.name: t.id for t in stored if t.session_gone}

    def order(item: Session) -> tuple[bool, bool, object, str]:
        # Of sessions sharing an ID, the one named like its Terminal keeps it, else the oldest.
        return (
            item.terminal_id is None,
            names.get(item.terminal_id) != item.name if item.terminal_id else True,
            item.created_at,
            item.key,
        )

    claimed: set[uuid.UUID] = set()
    adopted: list[Session] = []
    for item in sorted(found, key=order):
        if item.terminal_id is not None and item.terminal_id not in claimed:
            claimed.add(item.terminal_id)
            adopted.append(item)
            continue
        wanted = lost.get(item.name)
        if wanted is None or wanted in claimed:
            wanted = new_id()
        given = keeper.adopt(item, wanted)
        if given is None or given in claimed:  # gone, or another process is midway: next time
            continue
        log.info("adopted terminal %s as %s", item.name, given)
        claimed.add(given)
        adopted.append(replace(item, terminal_id=given, id_text=str(given)))
    return adopted


def _kill_after() -> timedelta:
    return timedelta(seconds=config.settings().terminals.kill_after_seconds)


def left_of(keeper: Keeper, terminal: TerminalState) -> list[str]:
    """What is left of `terminal` (`Keeper.left`); where that cannot be told, the error names it."""
    try:
        return keeper.left(terminal.id, scoped=terminal.scoped)
    except LeftUnknownError as error:
        raise error.named(terminal.name) from None


def _left(
    keeper: Keeper, stored: list[TerminalState], listing: Listing, *, boot: str
) -> dict[uuid.UUID, list[str]]:
    """What is left of each Terminal not listed in the same boot, or that closes already.

    Those whose session closed, or went with their server, e.g. a program that ignored SIGHUP
    as the server ended; of one whose session was gone already, e.g. lost, only while programs
    of it are left, as none joins them then. After a reboot, nothing of them is expected to be
    left, so nothing is looked for.
    """
    listed = {session.terminal_id for session in listing.sessions} | listing.unreadable
    return {
        terminal.id: left_of(keeper, terminal)
        for terminal in stored
        if terminal.id not in listed
        and (
            terminal.status is TerminalStatus.CLOSING
            or (terminal.boot_id == boot and (not terminal.session_gone or terminal.still_running))
        )
    }


def observe(
    paths: Paths,
    keeper: Keeper | None = None,
    *,
    boot_file: Path = BOOT_ID,
    command: Mapping[uuid.UUID, tuple[str, ...]] | None = None,
) -> Result:
    """Observes the Terminals of this Machine with `keeper`, else the one its settings describe.

    `command` holds what Terminals just created run, which the Keeper does not say.

    Each one that hephaistos closed, but whose processes are left, e.g. one that ignores SIGHUP,
    is closing, until none is. One whose session went otherwise in the same boot, e.g. lost with
    its server, or closed by itself, keeps what is left of it (`still_running`), until none is.

    The Keeper runs outside any transaction. A Machine without a working Keeper, e.g. without
    tmux, and without Terminals is no news; with Terminals, it is logged and their rows stay as
    they were, their age showing that. So it is where what is left of one cannot be told
    (`Keeper.left`), e.g. as systemd does not answer: none closes for want of an answer.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    with read_session(paths) as session:
        started = session.clock_value  # rows observed after it are newer than what we find
        stored = state.on_this_machine(session)
    boot = boot_id(boot_file)
    try:
        listing = keeper.listing()
        running = bool(listing.sessions or listing.unreadable) or keeper.running()
        found = _adopted(keeper, listing.sessions, stored)
        left = _left(keeper, stored, listing, boot=boot)
    except KeeperError as error:
        if not stored:
            log.debug("no terminals observed: %s", error)
            return Result(None)
        log.warning("terminals not observed: %s", error)
        return Result(None, str(error))
    with write_session(paths) as session:
        changes = state.update(
            session,
            found,
            running=running,
            boot_id=boot,
            started=started,
            command=command,
            unreadable=listing.unreadable,
            closing=state.Closing(left, _kill_after()),
        )
    return Result(changes)


def observe_closing(paths: Paths, keeper: Keeper) -> bool:
    """Looks at what is left of the Terminals `looked_at`; returns whether any still is.

    Those that close, and those whose session is gone with programs left, e.g. lost.
    Without a listing of the Keeper, as none of them has a session: cheap enough for each second.
    Writes only what changed, so that a GUI hears of nothing else: one that closes, one whose
    programs show once `terminals.kill_after_seconds` passed, or one whose programs left changed.
    One that another process wrote meanwhile is still looked at, until looked at again. Raises
    KeeperError where what is left of one cannot be told, writing nothing.
    """
    with read_session(paths) as session:
        started = session.clock_value
        looked = [t for t in state.on_this_machine(session) if state.looked_at(t)]
    if not looked:
        return False
    left = {t.id: left_of(keeper, t) for t in looked}
    found = state.Closing(left, _kill_after())
    if not any(state.closing_changes(t, found) for t in looked):
        return True  # each as stored, with programs left
    with write_session(paths) as session:
        return state.update_closing(session, found, started)
