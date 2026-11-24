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
from hephaistos.core.terminals.keeper import (
    Keeper,
    KeeperError,
    LeftoversUnknownError,
    Listing,
    Session,
)
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.text import escaped

log = logging.getLogger(__name__)

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # by Linux: new at each boot
UNKNOWN_BOOT = "unknown"  # elsewhere: then only a dead server makes Terminals lost


@dataclass(frozen=True)
class Result:
    """What one observation did."""

    changes: Changes | None  # None if the Keeper could not be asked
    error: str | None = None  # why not, if this Machine has Terminals; else that is no news
    #: What it could not observe of single Terminals, each kept as it was, e.g. what is left of
    #: one whose scope systemd does not answer about; the others are observed.
    problems: tuple[str, ...] = ()


def boot_id(path: Path = BOOT_ID) -> str:
    """The ID of this boot, or UNKNOWN_BOOT where there is none."""
    try:
        return path.read_text().strip() or UNKNOWN_BOOT
    except OSError:
        return UNKNOWN_BOOT


def _adopted(
    keeper: Keeper, found: list[Session], stored: list[TerminalState], problems: list[str]
) -> list[Session]:
    """`found`, each with an ID of its own; gone ones are left out.

    Adopts those without one, with an invalid one, or with one another session has (copied by
    hand, say). A session named like a Terminal whose session is gone, lost or ended, takes the ID
    of that one, e.g. one started by hand after a reboot. One the Keeper fails to adopt is left
    out too, for the next observation, saying why in `problems`.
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
        try:
            given = keeper.adopt(item, wanted)
        except KeeperError as error:
            problems.append(f"session {escaped(item.name)} not adopted: {error}")
            continue
        if given is None or given in claimed:  # gone, or another process is midway: next time
            continue
        log.info("adopted terminal %s as %s", item.name, given)
        claimed.add(given)
        adopted.append(replace(item, terminal_id=given, id_text=str(given)))
    return adopted


def _kill_after() -> timedelta:
    return timedelta(seconds=config.settings().terminals.kill_after_seconds)


def leftovers_of(keeper: Keeper, terminal: TerminalState, boot: str | None = None) -> list[str]:
    """The leftovers of `terminal` (`Keeper.leftovers`); where unknown, the error names it.

    Nothing of one of an earlier boot than `boot`, this one by default: nothing is looked for
    then, so that systemd is not asked, e.g. where it does not answer.
    """
    if terminal.boot_id != (boot or boot_id()):
        return []
    try:
        return keeper.leftovers(terminal.id, scoped=terminal.scoped)
    except LeftoversUnknownError as error:
        raise error.named(terminal.name) from None


def _leftovers(
    keeper: Keeper, stored: list[TerminalState], listing: Listing, *, boot: str
) -> tuple[dict[uuid.UUID, list[str]], dict[uuid.UUID, LeftoversUnknownError]]:
    """What is left of each Terminal not listed in the same boot, or that closes already.

    Those whose session closed, or went with their server, e.g. a program that ignored SIGHUP
    as the server ended; of one whose session was gone already, e.g. lost, only while programs
    of it are left, as none joins them then. After a reboot, nothing of them is expected to be
    left, so nothing is looked for. Apart, why it cannot be told of some (`Keeper.leftovers`).
    """
    listed = {session.terminal_id for session in listing.sessions} | listing.unreadable.keys()
    leftovers: dict[uuid.UUID, list[str]] = {}
    unknown: dict[uuid.UUID, LeftoversUnknownError] = {}
    for terminal in stored:
        if terminal.id in listed or not _looked_for(terminal, boot):
            continue
        try:
            leftovers[terminal.id] = leftovers_of(keeper, terminal, boot)
        except LeftoversUnknownError as error:
            unknown[terminal.id] = error
    return leftovers, unknown


def _looked_for(terminal: TerminalState, boot: str) -> bool:
    """Whether what is left of a Terminal not listed is looked for; see `_leftovers`."""
    return terminal.status is TerminalStatus.CLOSING or (
        terminal.boot_id == boot and (not terminal.session_gone or bool(terminal.still_running))
    )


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
    they were, their age showing that. One Terminal whose remains cannot be told
    (`Keeper.leftovers`), e.g. as systemd does not answer about its scope, keeps its row as it
    was, as none closes for want of an answer, and so does one whose session the Keeper could not
    read, e.g. in a directory it cannot look at; a session the Keeper fails to adopt is left for
    the next observation; the others are observed: each is in `problems`.
    """
    keeper = keeper or TmuxKeeper.from_settings(paths)
    with read_session(paths) as session:
        started = session.clock_value  # rows observed after it are newer than what we find
        stored = state.on_this_machine(session)
    boot = boot_id(boot_file)
    problems: list[str] = []
    try:
        listing = keeper.listing()
        running = bool(listing.sessions or listing.unreadable) or keeper.running()
        found = _adopted(keeper, listing.sessions, stored, problems)
        leftovers, unknown = _leftovers(keeper, stored, listing, boot=boot)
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
            kept={*listing.unreadable, *unknown},
            closing=state.Closing(leftovers, _kill_after()),
        )
    names = {terminal.id: terminal.name for terminal in stored}
    problems += [
        f"terminal {escaped(names[terminal_id])} not observed: {why}"
        for terminal_id, why in listing.unreadable.items()
        if terminal_id in names
    ]
    problems += [str(error) for error in unknown.values()]
    for problem in problems:
        log.warning("%s", problem)
    return Result(changes, problems=tuple(problems))


def observe_closing(paths: Paths, keeper: Keeper, *, boot_file: Path = BOOT_ID) -> bool:
    """Looks at what is left of the Terminals `looked_at`; returns whether any still is.

    Those that close, and those whose session is gone with programs left, e.g. lost.
    Without a listing of the Keeper, as none of them has a session: cheap enough for each second.
    Writes only what changed, so that a GUI hears of nothing else: one that closes, one whose
    programs show once `terminals.kill_after_seconds` passed, or one whose programs left changed.
    One that another process wrote meanwhile is still looked at, until looked at again. Where
    what is left of some cannot be told, e.g. as systemd does not answer about their scope, it
    writes what it found of the others, then raises the LeftoversUnknownError of the first, so that
    the caller looks again, also with a new Keeper. Nothing of one of an earlier boot than that
    of `boot_file` is left, so it closes.
    """
    with read_session(paths) as session:
        started = session.clock_value
        looked = [t for t in state.on_this_machine(session) if state.looked_at(t)]
    if not looked:
        return False
    boot = boot_id(boot_file)
    leftovers: dict[uuid.UUID, list[str]] = {}
    unknown: list[LeftoversUnknownError] = []
    for terminal in looked:
        try:
            leftovers[terminal.id] = leftovers_of(keeper, terminal, boot)
        except LeftoversUnknownError as error:
            unknown.append(error)
    found = state.Closing(leftovers, _kill_after())
    if any(state.closing_changes(t, found) for t in looked if t.id in leftovers):
        with write_session(paths) as session:
            closing = state.update_closing(session, found, started)
    else:
        closing = True  # each as stored, with programs left
    if unknown:
        raise unknown[0]
    return closing
