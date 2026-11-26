"""The State of Terminals: what the Keeper of each Machine last showed of its Terminals.

A Terminal is open while its program runs. It ended once the program of a command ended, or a
signal ended any: its session stays, showing its last screen, and its row keeps how and when,
until killed. It is lost once it cannot run any more, after a reboot or when the server of its
Keeper died; lost ones keep their row and name until restored or killed, and so do ended ones
whose session went that way, with their screen gone; in the same boot, what is left of them,
e.g. a program that ignored SIGHUP as the server ended, shows, until killed or it ends. One whose
session closed loses its row, unless processes of it are left, e.g. one that ignores SIGHUP. One
that hephaistos closed is closing then, until none is, its programs shown after a grace; one
that closed otherwise, e.g. a shell that exited while a job it started with `nohup` runs on, or
a session killed by hand, is ended, with its session gone and what is left of it shown at once,
until none is. Terminals record no Events.
"""

import json
import logging
import re
import signal
import sqlite3
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Self

from hephaistos.core.db import values
from hephaistos.core.db.sessions import ReadSession, WriteSession
from hephaistos.core.terminals.keeper import Session
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import Timestamp
from hephaistos.core.utils.names import Names
from hephaistos.core.utils.text import escaped, number_text, program_text, utf8

log = logging.getLogger(__name__)

#: What hephaistos names Terminals; adopted ones keep their name in the Keeper, whatever it
#: is. tmux forbids `.` and `:`, and a leading `-` would read as an option.
NAMES = Names(
    kind="terminal",
    characters="A-Za-z0-9_-",
    described="ASCII letters, digits, '-' and '_'",
    max_length=64,
    first="A-Za-z0-9_",
    first_described="a letter, digit or '_'",
)
_NUMBERS = re.compile(r"([0-9]+)")
DEFAULT_BASE = "terminal"  # the start of a default name where the directory gives none

#: How long after a close recorded that it was asked for (`close_asked`) it may still end the
#: session: a few commands of the Keeper, each within the deadline of tmux (10 s), and systemctl,
#: with a margin. Where the session is still found after that, the close died before ending it,
#: e.g. killed: the record goes, so that the end of its server later makes the Terminal lost.
CLOSE_TAKES = timedelta(minutes=1)

#: The columns of `state_terminals`, decoded for raw listings.
DECODERS = {
    "id": values.uuid_bytes,
    "name": values.plain,
    "directory": values.plain,
    "command": values.json_text,
    "status": values.plain,
    "boot_id": values.plain,
    "started_at": values.milliseconds,
    "active_at": values.milliseconds,
    "current_directory": values.plain,
    "program": values.plain,
    "pid": values.plain,
    "program_pid": values.plain,
    "in_foreground": values.plain,
    "scoped": values.plain,
    "attached": values.plain,
    "panes": values.plain,
    "exit_status": values.plain,
    "exit_signal": values.plain,
    "ended_at": values.milliseconds,
    "noticed_at": values.milliseconds,
    "lost_because": values.plain,
    "closed_at": values.milliseconds,
    "still_running": values.json_text,
    "observed_at": values.clock,
    "observed_by": values.uuid_bytes,
}
COLUMNS = tuple(DECODERS)


class TerminalStatus(StrEnum):
    """Whether a Terminal runs."""

    OPEN = "open"
    ENDED = "ended"  # its program ended; kept, showing how, until killed
    CLOSING = "closing"  # its session closed, but processes of it are left, until none is
    LOST = "lost"  # its session is gone, but it was never ended: restorable


class LostBecause(StrEnum):
    """Why the session of a Terminal is gone, though hephaistos never closed it."""

    REBOOT = "reboot"  # the Machine started again
    SERVER = "server"  # the server of its Keeper ended, e.g. crashed or killed, in the same boot
    # It closed by itself, e.g. its shell exited, or was killed by hand, in the same boot, while
    # processes of it are left: ended, its row kept only until none is.
    CLOSED = "closed"


@dataclass(frozen=True, kw_only=True)
class TerminalState:
    """What was last observed about a Terminal."""

    id: uuid.UUID
    name: str
    directory: Path  # where it started
    command: tuple[str, ...] | None  # None for a shell
    status: TerminalStatus
    boot_id: str  # of the boot it last ran in
    started_at: datetime
    active_at: datetime
    current_directory: Path | None
    program: str
    attached: int
    panes: int
    observed_at: Timestamp
    observed_by: uuid.UUID
    # While open: the process it started, e.g. its shell, and the process group in the foreground
    # of its terminal, e.g. that of vim, which is that of `pid` while the shell waits at its
    # prompt; None where the OS does not say. Both of its first pane, as `program`.
    pid: int | None = None
    program_pid: int | None = None
    # While open: whether, in each of its panes, the process started there is in the foreground
    # of its terminal (`Session.in_foreground`); False where the OS does not say.
    in_foreground: bool = False
    # Whether its process ran in a scope of its own (`Session.scoped`): as last seen while open,
    # kept once it ended or closes, as what is left of it is in that scope.
    scoped: bool = False
    # How its program ended, while ended: an exit status, or the signal, if the Keeper says which.
    exit_status: int | None = None
    exit_signal: int | None = None
    ended_at: datetime | None = None  # when, or when first seen ended, if the Keeper does not say
    # When its session was found gone, and why: while lost, or ended with its last screen gone.
    noticed_at: datetime | None = None
    lost_because: LostBecause | None = None
    # When hephaistos was asked to close it, recorded before its session is ended, so that an
    # observation finding the session gone knows; while closing, since when it closes: then, or
    # when its session was found gone, if gone before. Once `terminals.kill_after_seconds`
    # passed since, the programs still running in it, e.g. `python3`, each once; empty before.
    # With its session gone otherwise in the same boot, e.g. lost as its server ended, or closed
    # by itself: the programs still running of it, at once, as nothing ends them.
    closed_at: datetime | None = None
    still_running: tuple[str, ...] = ()

    @property
    def at_prompt(self) -> bool:
        """Whether it is open, its shell waiting for a command: its own process in the foreground.

        In every pane, if split. Not for a command Terminal, nor for a shell started in the shell,
        e.g. `bash` typed in `bash`, which closing would end, as it would an ssh or sudo shell.
        """
        return self.status is TerminalStatus.OPEN and self.command is None and self.in_foreground

    @property
    def ending_known(self) -> bool:
        """Whether an ended one was seen ended: not one whose session closed while it ran.

        E.g. a shell that exited, or a session killed by hand: nothing says how it ended. One
        ended by a signal that tmux before 3.3 does not name, and closed by itself after, counts
        so too, as that says no more.
        """
        return not (
            self.lost_because is LostBecause.CLOSED
            and self.exit_status is None
            and self.exit_signal is None
        )

    @property
    def session_gone(self) -> bool:
        """Whether the Keeper holds nothing of it: lost, or ended with its session gone since."""
        return self.noticed_at is not None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        """Builds a TerminalState from a database row with its columns."""
        command = row["command"]
        return cls(
            id=uuid.UUID(bytes=row["id"]),
            name=row["name"],
            directory=Path(row["directory"]),
            command=None if command is None else tuple(json.loads(command)),
            status=TerminalStatus(row["status"]),
            boot_id=row["boot_id"],
            started_at=_datetime(row["started_at"]),
            active_at=_datetime(row["active_at"]),
            current_directory=(
                None if row["current_directory"] is None else Path(row["current_directory"])
            ),
            program=row["program"],
            pid=row["pid"],
            program_pid=row["program_pid"],
            in_foreground=bool(row["in_foreground"]),
            scoped=bool(row["scoped"]),
            attached=row["attached"],
            panes=row["panes"],
            observed_at=Timestamp(row["observed_at"]),
            observed_by=uuid.UUID(bytes=row["observed_by"]),
            exit_status=row["exit_status"],
            exit_signal=row["exit_signal"],
            ended_at=_optional_datetime(row["ended_at"]),
            noticed_at=_optional_datetime(row["noticed_at"]),
            lost_because=None if row["lost_because"] is None else LostBecause(row["lost_because"]),
            closed_at=_optional_datetime(row["closed_at"]),
            still_running=tuple(json.loads(row["still_running"])),
        )


def _datetime(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def _signal_name(number: int) -> str | None:
    """The name of a signal, e.g. `SIGTERM`; None for a number that names none."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return None


def ending_text(state: TerminalState) -> str:
    """How the program of an ended Terminal ended, in the words of the line tmux shows in it.

    `finished` (status 0), `exited with status 1`, `ended by signal 15 (SIGTERM)`; `ended by a
    signal` where the Keeper does not say which, as tmux before 3.3; `ended` where nothing says
    how (`ending_known`).
    """
    if not state.ending_known:
        return "ended"
    if state.exit_status == 0:
        return "finished"
    if state.exit_status is not None:
        return f"exited with status {state.exit_status}"
    if state.exit_signal is None:
        return "ended by a signal"
    name = _signal_name(state.exit_signal)
    return f"ended by signal {state.exit_signal}" + ("" if name is None else f" ({name})")


def ending_brief(state: TerminalState) -> str:
    """As `ending_text`, short, as after `ended`: `finished`, `status 1`, `signal 15, SIGTERM`.

    Empty where nothing says how (`ending_known`).
    """
    if not state.ending_known:
        return ""
    if state.exit_status == 0:
        return "finished"
    if state.exit_status is not None:
        return f"status {state.exit_status}"
    if state.exit_signal is None:
        return "signal"
    name = _signal_name(state.exit_signal)
    return f"signal {state.exit_signal}" + ("" if name is None else f", {name}")


def still_running_text(programs: Sequence[str]) -> str:
    """What still runs in a closing Terminal: `'python3' is still running`, `'a' and 'b' are …`."""
    named = [program_text(program) for program in programs] or ["a program"]
    listed = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"
    return f"{listed} {'is' if len(named) == 1 else 'are'} still running"


#: Why the session of a Terminal is gone, as said after "as": `as the machine restarted`.
LOST_TEXTS = {
    LostBecause.REBOOT: "the machine restarted",
    LostBecause.SERVER: "the tmux server ended",
    LostBecause.CLOSED: "its session closed",
}


def _optional_datetime(ms: int | None) -> datetime | None:
    return None if ms is None else _datetime(ms)


def _ms(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)


def _optional_ms(moment: datetime | None) -> int | None:
    return None if moment is None else _ms(moment)


def name_order(name: str) -> tuple[tuple[int, int | str], ...]:
    """What names sort by: numbers as numbers, so `proj-2` comes before `proj-10`."""
    # Splitting by a group puts its matches at the odd places.
    parts = enumerate(_NUMBERS.split(name))
    return tuple((0, int(part)) if index % 2 else (1, part) for index, part in parts)


def on_this_machine(session: ReadSession) -> list[TerminalState]:
    """The Terminals of this Machine, by name."""
    rows = session.conn.execute(
        f"SELECT {', '.join(COLUMNS)} FROM state_terminals WHERE observed_by = ?",  # noqa: S608 - our own constant
        (session.machine_id,),
    )
    return sorted((TerminalState.from_row(row) for row in rows), key=lambda s: name_order(s.name))


class NoSuchTerminalError(HephaistosError):
    """No Terminal on this Machine has that name."""

    def __init__(self, name: str) -> None:
        """Creates the error, naming the Terminal."""
        super().__init__(f"no terminal named {escaped(name)} on this machine")


def by_name(session: ReadSession, name: str) -> TerminalState:
    """The Terminal of this Machine named exactly `name`; raises NoSuchTerminalError."""
    for state in on_this_machine(session):
        if state.name == name:
            return state
    raise NoSuchTerminalError(name)


def _free_name(base: str, taken: Collection[str]) -> str:
    """`base-1`, or the first number after it that no name in `taken` has."""
    number = 1
    while True:
        suffix = f"-{number}"
        name = base[: NAMES.max_length - len(suffix)] + suffix
        if name not in taken:
            return name
        number += 1


def by_id(session: ReadSession, terminal_id: uuid.UUID) -> TerminalState | None:
    """The Terminal of this Machine with that ID; None if it has none."""
    found = [state for state in on_this_machine(session) if state.id == terminal_id]
    return found[0] if found else None


def default_name(session: ReadSession, directory: Path, refused: Collection[str] = ()) -> str:
    """A name for a new Terminal in `directory`, e.g. `hephaistos-1`, then `hephaistos-2`.

    Derived from the name of the directory, numbered from 1 among the Terminals of this Machine,
    lost ones included, and past those in `refused`, e.g. taken by a session not observed yet.
    """
    base = NAMES.derived(directory.name) or DEFAULT_BASE
    return _free_name(base, {state.name for state in on_this_machine(session)} | set(refused))


def _write(session: WriteSession, state: TerminalState) -> None:
    """Stores the State of a Terminal, replacing its previous one.

    Its names and paths as UTF-8 holds them: a session started by hand where they are not, or a
    `cd` there, must not stop observation. A name another Terminal holds raises IntegrityError,
    never replaces that one.
    """
    stored = {
        "id": state.id,
        "name": utf8(state.name),
        "directory": utf8(str(state.directory)),
        "command": None if state.command is None else json.dumps(list(state.command)),
        "status": state.status.value,
        "boot_id": state.boot_id,
        "started_at": _ms(state.started_at),
        "active_at": _ms(state.active_at),
        "current_directory": None
        if state.current_directory is None
        else utf8(str(state.current_directory)),
        "program": utf8(state.program),
        "pid": state.pid,
        "program_pid": state.program_pid,
        "in_foreground": state.in_foreground,
        "scoped": state.scoped,
        "attached": state.attached,
        "panes": state.panes,
        "exit_status": state.exit_status,
        "exit_signal": state.exit_signal,
        "ended_at": _optional_ms(state.ended_at),
        "noticed_at": _optional_ms(state.noticed_at),
        "lost_because": None if state.lost_because is None else state.lost_because.value,
        "closed_at": _optional_ms(state.closed_at),
        "still_running": json.dumps(list(state.still_running)),
        "observed_at": state.observed_at,
        "observed_by": state.observed_by,
    }
    session.conn.execute(
        f"INSERT INTO state_terminals ({', '.join(COLUMNS)})"  # noqa: S608 - our own constant
        f" VALUES ({', '.join('?' * len(COLUMNS))})"
        f" ON CONFLICT (id) DO UPDATE SET {_UPDATED}",
        tuple(stored.values()),
    )


_UPDATED = ", ".join(f"{column} = excluded.{column}" for column in COLUMNS if column != "id")


def _delete(session: WriteSession, terminal_id: uuid.UUID) -> None:
    session.conn.execute("DELETE FROM state_terminals WHERE id = ?", (terminal_id,))


def rename_lost(session: WriteSession, state: TerminalState, new_name: str) -> None:
    """Renames a Terminal whose session is gone, e.g. a lost one, as it has none to rename.

    Its row alone changes, if still there: one that went meanwhile, e.g. closing until its last
    process ended, raises NoSuchTerminalError. Raises HephaistosError if another Terminal took
    `new_name` meanwhile.
    """
    try:
        renamed = session.conn.execute(
            "UPDATE state_terminals SET name = ?, observed_at = ? WHERE id = ?",
            (utf8(new_name), session.tick(), state.id),
        ).rowcount
    except sqlite3.IntegrityError:
        raise HephaistosError(
            f"a terminal named {escaped(new_name)} exists; choose another name"
        ) from None
    if not renamed:
        raise NoSuchTerminalError(state.name)


def restored(session: WriteSession, state: TerminalState) -> bool:
    """Records that a lost Terminal runs again, as a shell: its command, if any, ran no more.

    Only the command changes: an observation may have stored its session meanwhile. Returns
    whether its row was still there, False if another process closed it meanwhile.
    """
    return bool(
        session.conn.execute(
            "UPDATE state_terminals SET command = NULL, observed_at = ? WHERE id = ?",
            (session.tick(), state.id),
        ).rowcount
    )


def close_asked(session: WriteSession, state: TerminalState, at: datetime) -> None:
    """Records that hephaistos closes a Terminal with a session, before its session is ended.

    So that an observation that finds it gone, also one of another process, e.g. the Watcher,
    knows that the close was asked for: it is closing then, since `at`, while processes of it
    are left. Its row alone changes, if it still has a session and no close is recorded.
    """
    session.conn.execute(
        "UPDATE state_terminals SET closed_at = ?, observed_at = ?"
        " WHERE id = ? AND noticed_at IS NULL AND closed_at IS NULL",
        (_ms(at), session.tick(), state.id),
    )


def close_unasked(session: WriteSession, state: TerminalState) -> None:
    """Forgets the close `close_asked` recorded, as its session was not ended, e.g. refused."""
    session.conn.execute(
        "UPDATE state_terminals SET closed_at = NULL, observed_at = ?"
        " WHERE id = ? AND status <> ? AND closed_at IS NOT NULL",
        (session.tick(), state.id, TerminalStatus.CLOSING.value),
    )


def forget(session: WriteSession, state: TerminalState) -> None:
    """Deletes the row of a Terminal whose session is gone: it is killed without one.

    Its row alone, if its session is still gone, as for `close_gone`: not one that another
    process found a session of meanwhile, e.g. restored.
    """
    session.conn.execute(
        "DELETE FROM state_terminals WHERE id = ? AND noticed_at IS NOT NULL", (state.id,)
    )


def close_gone(session: WriteSession, state: TerminalState) -> None:
    """Makes a Terminal whose session is gone, e.g. lost, closing, as processes of it are left.

    As one whose session closed when it was found gone, which an observation then looks at: it
    closes once none is left. Its row alone changes, if its session is still gone.
    """
    # SQLite evaluates each expression of a SET with the row as it was before.
    session.conn.execute(
        "UPDATE state_terminals SET status = ?, closed_at = noticed_at, noticed_at = NULL,"
        " lost_because = NULL, still_running = '[]', exit_status = NULL, exit_signal = NULL,"
        " ended_at = NULL, observed_at = ?"
        " WHERE id = ? AND noticed_at IS NOT NULL",
        (TerminalStatus.CLOSING.value, session.tick(), state.id),
    )


def forget_gone(session: WriteSession, before: datetime) -> list[TerminalState]:
    """Deletes the rows of the Terminals of this Machine whose session went before `before`.

    Lost ones, and ended ones whose last screen went, by when they were found so. Returns them.
    """
    gone = [
        found
        for found in on_this_machine(session)
        if found.noticed_at is not None and found.noticed_at < before
    ]
    for found in gone:
        _delete(session, found.id)
    return gone


@dataclass(frozen=True)
class Changes:
    """What one observation changed."""

    open: int  # Terminals seen running
    added: int  # rows new, e.g. adopted
    ended: int  # rows newly ended
    closed: int  # rows deleted
    # Rows whose session is newly gone: lost, or ended with their screen gone, also those that
    # closed by themselves with programs left.
    lost: int


@dataclass(frozen=True)
class Closing:
    """What an observation knows of Terminals whose session closed: what is left of each."""

    #: The programs still running, by the ID of each Terminal looked at (`Keeper.leftovers`).
    leftovers: Mapping[uuid.UUID, Sequence[str]]
    kill_after: timedelta  # `terminals.kill_after_seconds`
    #: The clock of the Machine as they were looked at, by which `kill_after` passes, and
    #: `closed_at` was taken.
    now: datetime = field(default_factory=lambda: datetime.now(UTC))


def _closing(state: TerminalState, programs: Sequence[str], closing: Closing) -> TerminalState:
    """`state`, closing, as `programs` are left of it: since its close was asked for.

    Its programs show once `kill_after` passed since, by `closing.now`, the one clock all of it
    is measured by: a clock set back holds them back, never shows them early. Nothing of what
    ran before stays. When it was observed is that of `state`, for the caller to set.
    """
    since = state.closed_at or closing.now
    return replace(
        state,
        status=TerminalStatus.CLOSING,
        closed_at=since,
        still_running=tuple(programs) if closing.now - since >= closing.kill_after else (),
        attached=0,
        pid=None,
        program_pid=None,
        in_foreground=False,
        exit_status=None,
        exit_signal=None,
        ended_at=None,
        noticed_at=None,
        lost_because=None,
    )


def _changed(old: TerminalState, new: TerminalState) -> bool:
    """Whether `new` differs from `old` but in when it was observed: else nothing is written."""
    return replace(new, observed_at=old.observed_at) != old


def closing_changes(state: TerminalState, closing: Closing) -> bool:
    """Whether a Terminal looked at changes as `closing` finds it, by the same clock.

    As `update_closing` would store it: one closing closes, or its programs show; one whose
    session is gone, e.g. lost, has other programs left.
    """
    programs = closing.leftovers.get(state.id, ())
    if state.session_gone:
        return tuple(programs) != state.still_running
    return not programs or _changed(state, _closing(state, programs, closing))


def looked_at(state: TerminalState) -> bool:
    """Whether the Daemon looks at what is left of a Terminal each second, without a listing.

    One closing, and one whose session is gone with programs of it left, until none is.
    """
    gone_with_programs = state.session_gone and bool(state.still_running)
    return state.status is TerminalStatus.CLOSING or gone_with_programs


def _leftovers_of_gone(
    session: WriteSession, state: TerminalState, programs: tuple[str, ...], observed_at: Timestamp
) -> bool:
    """Stores what is left of a Terminal whose session is gone; returns whether its row went.

    One that closed by itself goes once nothing of it is left, as one closed does; one lost, or
    ended as its server ended, stays.
    """
    if not programs and state.lost_because is LostBecause.CLOSED:
        _delete(session, state.id)
        return True
    if programs != state.still_running:
        _write(session, replace(state, still_running=programs, observed_at=observed_at))
    return False


def _gone(
    state: TerminalState, because: LostBecause, programs: tuple[str, ...], observed_at: Timestamp
) -> TerminalState:
    """`state` with its session found gone, and why, with the programs left of it.

    An open one is lost as its server ended, and ended where it closed by itself, nothing saying
    how (`ending_known`); an ended one stays so, its screen gone.
    """
    status = state.status
    if status is TerminalStatus.OPEN:
        status = TerminalStatus.ENDED if because is LostBecause.CLOSED else TerminalStatus.LOST
    ended_at = state.ended_at
    if status is TerminalStatus.ENDED and ended_at is None:
        ended_at = observed_at.datetime  # as first seen so
    return replace(
        state,
        status=status,
        attached=0,
        pid=None,
        program_pid=None,
        in_foreground=False,
        ended_at=ended_at,
        noticed_at=observed_at.datetime,
        lost_because=because,
        closed_at=None,
        still_running=programs,
        observed_at=observed_at,
    )


def update_closing(session: WriteSession, closing: Closing, started: Timestamp) -> bool:
    """Stores the leftovers of the Terminals in `closing`: each closing one closes once none is.

    For the Daemon, each second while one is `looked_at`; no Keeper listing is needed, as none
    has a session. One whose session is gone, e.g. lost, keeps its row, with the programs left of
    it, and one that closed by itself goes once none is. A row observed after `started`, the
    clock before the Keeper was asked, stays. Returns whether any Terminal of this Machine is to
    be looked at still, also one that stayed so.
    """
    observed_at = session.tick()
    closing_still = False
    for state in on_this_machine(session):
        if state.session_gone:
            if state.id not in closing.leftovers or state.observed_at > started:
                closing_still = closing_still or looked_at(state)
                continue
            programs = tuple(closing.leftovers[state.id])
            _leftovers_of_gone(session, state, programs, observed_at)
            closing_still = closing_still or bool(programs)
            continue
        if state.status is not TerminalStatus.CLOSING:
            continue
        if state.id not in closing.leftovers or state.observed_at > started:
            closing_still = True
            continue
        if programs := closing.leftovers[state.id]:
            closing_still = True
            if _changed(state, now := _closing(state, programs, closing)):
                _write(session, replace(now, observed_at=observed_at))
            continue
        _delete(session, state.id)
    return closing_still


def _close_or_lose(  # noqa: PLR0913 - keyword-only after the first two: what one observation found
    session: WriteSession,
    missing: Sequence[TerminalState],
    *,
    running: bool,
    boot_id: str,
    observed_at: Timestamp,
    closing: Closing,
) -> tuple[set[uuid.UUID], int]:
    """Deletes the Terminals not found whose session closed, and marks the others' gone.

    A session closed if the server runs in the same boot: e.g. a shell exited, or someone killed
    it. Otherwise it went with the server: an open Terminal is lost, an ended one stays so, with
    its screen gone; both say when and why, and what is left of them (`closing.leftovers`). Returns
    those closed and how many went so, or closed by themselves. Those whose session was gone
    already stay as they are, but for what is left of them. One that hephaistos closed, or that
    is closing already, with programs left in it, is closing until none is; one that closed by
    itself with programs left is ended, its session gone, until none is.
    """
    closed: set[uuid.UUID] = set()
    lost = rebooted = by_itself = 0
    for state in missing:
        programs = tuple(closing.leftovers.get(state.id, ()))
        if state.session_gone:
            if _leftovers_of_gone(session, state, programs, observed_at):
                closed.add(state.id)
            continue
        same_boot = running and state.boot_id == boot_id
        # Asked to close, or closing: gone also where its server went meanwhile.
        asked = state.status is TerminalStatus.CLOSING or state.closed_at is not None
        if asked and programs:
            if _changed(state, now := _closing(state, programs, closing)):
                _write(session, replace(now, observed_at=observed_at))
            continue
        if asked or (same_boot and not programs):
            _delete(session, state.id)
            closed.add(state.id)
            continue
        if same_boot:
            because = LostBecause.CLOSED
            by_itself += 1
        else:
            because = LostBecause.REBOOT if state.boot_id != boot_id else LostBecause.SERVER
        _write(session, _gone(state, because, programs, observed_at))
        lost += 1
        rebooted += because is LostBecause.REBOOT
    if rebooted:
        log.info("%s lost by a reboot", number_text(rebooted, "terminal"))
    if unexpected := lost - rebooted - by_itself:  # in the same boot
        log.warning(
            "the server of the keeper is gone: %s lost", number_text(unexpected, "terminal")
        )
    return closed, lost


def _names_taken(
    seen: Mapping[uuid.UUID, Session],
    known: Mapping[uuid.UUID, TerminalState],
    newer: Collection[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """The name each found session gives its Terminal, as stored.

    Not for a session whose row, or the row holding its name, is a newer reading; nor for a
    second session whose name the database stores like that of another, e.g. two that differ
    only in bytes that are not UTF-8: their rows stay as they were.
    """
    holders = {state.name: terminal_id for terminal_id, state in known.items()}
    taking: dict[uuid.UUID, str] = {}
    for terminal_id, item in seen.items():
        name = utf8(item.name)
        if terminal_id in newer or holders.get(name) in newer or name in taking.values():
            continue
        taking[terminal_id] = name
    return taking


def _final_names(
    known: Mapping[uuid.UUID, TerminalState], taking: Mapping[uuid.UUID, str]
) -> dict[uuid.UUID, str]:
    """The name of each Terminal after an observation: that its session gives it, else its own.

    One whose name a session gives another, e.g. a lost one, or one renamed meanwhile, moves to
    a free name, e.g. `api-1`.
    """
    kept = {
        terminal_id: state.name for terminal_id, state in known.items() if terminal_id not in taking
    }
    given = set(taking.values())
    names = dict(taking) | {
        terminal_id: name for terminal_id, name in kept.items() if name not in given
    }
    taken = set(names.values())
    for terminal_id, name in sorted(kept.items(), key=lambda pair: name_order(pair[1])):
        if terminal_id not in names:
            names[terminal_id] = moved = _free_name(NAMES.derived(name) or DEFAULT_BASE, taken)
            taken.add(moved)
    return names


def update(  # noqa: PLR0913 - keyword-only after the first two: what one observation found
    session: WriteSession,
    found: Sequence[Session],
    *,
    running: bool,
    boot_id: str,
    started: Timestamp,
    command: Mapping[uuid.UUID, tuple[str, ...]] | None = None,
    kept: Collection[uuid.UUID] = (),
    closing: Closing | None = None,
) -> Changes:
    """Stores what the Keeper showed of the Terminals of this Machine.

    `found` are its sessions with an ID (those without are left for the next observation),
    `running` whether its server runs. A Terminal not found ended if the server runs in the
    same boot; else it is lost. A found one takes its name from the Keeper; another holding
    that name moves to a free one. `command` holds what Terminals just created run, also for
    rows another process stored first; others found anew run a shell, or whatever was started
    by hand, which the Keeper does not say. `kept` are the IDs of Terminals that could not be
    observed, whose rows stay as they were: of sessions it lists but could not read, e.g. renamed
    by hand to no name, and of those whose remains could not be told (`Keeper.leftovers`). `closing`
    holds what is left of those whose session is gone; one not in it has nothing left.

    `started` is the clock before the Keeper was asked. A row observed later, e.g. of a
    Terminal another process created meanwhile, is a newer reading than `found`, so it stays
    as it is, and so does a session whose name such a row holds: the next observation has both.
    """
    observed_at = session.tick()
    closing = closing or Closing({}, timedelta())
    known = {state.id: state for state in on_this_machine(session)}
    for terminal_id, run in (command or {}).items():
        old = known.get(terminal_id)
        if old is not None and old.command is None:
            # Stored first by another process, which cannot know what it runs: its creator does.
            known[terminal_id] = replace(old, command=run, observed_at=observed_at)
            _write(session, known[terminal_id])
    # A row deleted after `found` was listed leaves nothing newer: a session listed before its
    # Terminal was closed or killed comes back as open, until the next observation finds it gone.
    # Rare, and only shown wrongly meanwhile; a record of the IDs closed would prevent it.
    newer = {state.id for state in known.values() if state.observed_at > started}
    seen = {item.terminal_id: item for item in found if item.terminal_id is not None}
    missing = [
        state
        for state in known.values()
        if state.id not in seen and state.id not in newer and state.id not in kept
    ]
    # First, so that the names of closed Terminals become free.
    closed, lost = _close_or_lose(
        session,
        missing,
        running=running,
        boot_id=boot_id,
        observed_at=observed_at,
        closing=closing,
    )
    remaining = {state.id: state for state in on_this_machine(session)}  # lost ones as lost now
    taking = _names_taken(seen, remaining, newer)
    names = _final_names(remaining, taking)
    # Rows whose name changes go first, so that each write finds its name free.
    renamed = [t for t, name in names.items() if t in remaining and name != remaining[t].name]
    for terminal_id in renamed:
        if terminal_id not in taking:
            log.info(
                "terminal %s gives its name to another, now %s",
                remaining[terminal_id].name,
                names[terminal_id],
            )
        _delete(session, terminal_id)
    ended = 0
    for terminal_id, item in seen.items():
        if (name := taking.get(terminal_id)) is None:
            continue
        old = remaining.get(terminal_id)
        found_state = _found(
            item,
            old,
            terminal_id=terminal_id,
            name=name,
            command=(command or {}).get(terminal_id),
            boot_id=boot_id,
            observed_at=observed_at,
            observed_by=session.machine_id,
            now=closing.now,
        )
        ended += found_state.status is TerminalStatus.ENDED and (
            old is None or old.status is not TerminalStatus.ENDED
        )
        _write(session, found_state)
    for terminal_id in renamed:
        if terminal_id not in taking:
            _write(
                session,
                replace(remaining[terminal_id], name=names[terminal_id], observed_at=observed_at),
            )
    added = sum(terminal_id not in remaining for terminal_id in taking)
    running_now = sum(item.ending is None for item in seen.values())
    return Changes(open=running_now, added=added, ended=ended, closed=len(closed), lost=lost)


def _asked(old: TerminalState | None, now: datetime) -> datetime | None:
    """When a close was asked for of a Terminal whose session is found, kept until it is gone.

    Not of one closing, or gone, found again, e.g. made by hand: that one was never closed. Nor
    once `CLOSE_TAKES` passed since, by the clock of the Machine (`now`): that close ended
    nothing.
    """
    if old is None or old.session_gone or old.status is TerminalStatus.CLOSING:
        return None
    if old.closed_at is not None and now - old.closed_at > CLOSE_TAKES:
        return None
    return old.closed_at


def _found(  # noqa: PLR0913 - keyword-only after the first two: what one observation found
    item: Session,
    old: TerminalState | None,
    *,
    terminal_id: uuid.UUID,
    name: str,
    command: tuple[str, ...] | None,
    boot_id: str,
    observed_at: Timestamp,
    observed_by: uuid.UUID,
    now: datetime,
) -> TerminalState:
    """The State of a Terminal whose session was found: open, or ended, as its program is.

    `now` is the clock of the Machine, by which a close asked for passes (`_asked`).

    An ended one keeps when it was first seen so, where the Keeper does not say when it ended,
    and the program and directory last seen while it ran, as the Keeper gives only what it
    started once it ended. One never seen running has the program the Keeper gives, else the
    name of the program of its command.
    """
    ending = item.ending
    running = ending is None and item.alive
    run = old.command if old else command
    ended_at = None
    program, current = item.program, item.current_directory
    if ending is not None:
        before = old.ended_at if old is not None and old.status is TerminalStatus.ENDED else None
        ended_at = ending.at or before or observed_at.datetime
        if old is not None and not old.session_gone:
            program, current = old.program or program, old.current_directory
        if not program and run:
            program = Path(run[0]).name
    return TerminalState(
        id=terminal_id,
        name=name,
        directory=old.directory if old else item.directory,
        command=run,
        status=TerminalStatus.OPEN if ending is None else TerminalStatus.ENDED,
        boot_id=boot_id,
        started_at=item.created_at,
        active_at=item.active_at,
        current_directory=current,
        program=program,
        # None for a dead pane, even before its ending reads: its process is gone.
        pid=item.pid if running else None,
        program_pid=item.program_pid if running else None,
        in_foreground=item.in_foreground and running,
        # Its process runs in a scope, or did, if it ended since: what it left runs in it.
        scoped=item.scoped if running else old is not None and not old.session_gone and old.scoped,
        closed_at=_asked(old, now),
        attached=item.attached,
        panes=item.panes,
        observed_at=observed_at,
        observed_by=observed_by,
        exit_status=None if ending is None else ending.status,
        exit_signal=None if ending is None else ending.signal,
        ended_at=ended_at,
    )
