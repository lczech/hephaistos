"""What keeps Terminals alive: the interface the Core uses, whichever tool implements it.

A Keeper holds the process of each Terminal and its output while nothing shows it, and streams
it to what shows it. It knows nothing of the database; the Core compares its sessions with the
State it stores.
"""

import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.text import escaped, program_text

#: The variable that tells the programs in a Terminal which Terminal they run in: its ID.
TERMINAL_VARIABLE = "HEPHAISTOS_TERMINAL"


class KeeperError(HephaistosError):
    """The Keeper failed, or cannot run here."""


class NameTakenError(KeeperError):
    """A session of that name exists already."""


class NoSuchSessionError(KeeperError):
    """No session has that name."""


class LeftoversUnknownError(KeeperError):
    """The leftovers of a Terminal are unknown (`Keeper.leftovers`), e.g. as systemd cannot answer.

    It says why, the fact alone, as what to do depends on where it is asked; `lasting` where that
    stays so here, e.g. as no systemd user manager answers, else it may pass, e.g. as systemd did
    not answer in time. The Keeper knows the Terminal by its ID, which `named` replaces by its
    name, for users.
    """

    def __init__(self, terminal: str, why: str, *, lasting: bool) -> None:
        """Creates the error for the Terminal `terminal`, as shown, saying `why`."""
        super().__init__(f"cannot list the processes left in terminal {terminal}: {why}")
        self.why = why
        self.lasting = lasting

    def named(self, name: str) -> "LeftoversUnknownError":
        """The same error, naming the Terminal by `name`."""
        return LeftoversUnknownError(escaped(name), self.why, lasting=self.lasting)


class ProgramRunningError(HephaistosError):
    """A Terminal asked to close only at its prompt runs a program, which closing would end.

    Not a fault of the Keeper: the caller may ask, then close it by `terminal_id`, the ID of the
    Terminal refused.
    """

    def __init__(
        self, name: str, program: str, terminal_id: uuid.UUID | None, *, title: str = ""
    ) -> None:
        """Creates the error, naming the Terminal, with its `title` where set, and its program.

        `program` is empty where none is known. E.g. `'vim' is running in api (lucas@laptop:~/api)`.
        """
        terminal = f"{escaped(name)} ({escaped(title)})" if title else escaped(name)
        if program:
            super().__init__(f"{program_text(program)} is running in {terminal}")
        else:
            super().__init__(f"cannot determine which program runs in {terminal}")
        self.terminal_id = terminal_id


class AttachedElsewhereError(HephaistosError):
    """A Terminal asked to close only while detached is shown by a client, e.g. `terminal attach`.

    Not a fault of the Keeper: the caller asking for it, e.g. a Terminal View whose own client
    detached first, leaves the Terminal to that client, as it closes once its last client goes.
    """

    def __init__(self, name: str) -> None:
        """Creates the error, naming the Terminal."""
        super().__init__(f"terminal {escaped(name)} is attached elsewhere")


@dataclass(frozen=True)
class Ending:
    """How the program of a session ended; its pane stays, showing its last screen."""

    exit_status: int | None  # None if a signal ended it
    exit_signal: int | None  # None if it exited, or the Keeper does not say which
    ended_at: datetime | None  # None if the Keeper does not say


@dataclass(frozen=True, kw_only=True)
class Session:
    """A Terminal as its Keeper sees it at one moment."""

    key: str  # the ID the Keeper itself gives it, e.g. `$3` in tmux
    terminal_id: uuid.UUID | None  # ours; None until adopted, or if `id_text` is not as we write it
    id_text: str  # as the Keeper holds it: empty until adopted
    name: str
    directory: Path  # where it started
    current_directory: Path | None  # where its foreground process is; None if unknown
    # What runs in the foreground, e.g. `bash` or `vim`; while it starts, or once ended, what it
    # started. Empty where neither is known, e.g. for a session started by hand.
    program: str
    # Of the process it started, e.g. the shell; None once ended, if not said. Kept while its
    # pane is dead, as tmux before 3.8 keeps it: processes that program left may still run.
    pid: int | None
    attached: int  # clients attached to it, e.g. Terminal emulators showing it
    created_at: datetime
    active_at: datetime  # when it last had input or output
    panes: int  # more than 1 if someone split it outside hephaistos; the first one counts
    # The lines it keeps above its screen, at most, as its own limit, which a first Screen
    # takes the time of; 0 where the Keeper does not say.
    history_limit: int = 0
    # The title its program set last, e.g. `lucas@laptop:~/api` as a shell sets it; empty where
    # none did, or it is the host name, which tmux gives a pane as it makes it.
    title: str = ""
    ending: Ending | None = None  # how its program ended; None while it runs
    alive: bool = True  # whether its program runs: its pane may be dead before `ending` says how
    # What runs in it, from the OS, only in a `Keeper.listing`. The process group in the
    # foreground of its terminal, e.g. that of vim, whose ID is that of its first process; that
    # of `pid` while a shell waits at its prompt. None once dead, or where the OS does not say.
    tpgid: int | None = None
    # Whether, in each pane alive, the process it started is in the foreground of its terminal,
    # as a shell waiting at its prompt is, and a command in the first pane as it runs; one split
    # off with a command runs it. False where the OS does not say for one. Else `running` names
    # the program of the first pane that is not, e.g. vim; empty where the OS does not say.
    in_foreground: bool = False
    running: str = ""
    # Whether the process it started runs in a scope of its own, as one hephaistos starts with
    # systemd does; from the OS, only in a `Keeper.listing`, False once dead.
    scoped: bool = False


@dataclass(frozen=True)
class Screen:
    """All a session shows: what takes a fresh terminal of `columns` by `rows` to its state.

    Its history, screen, cursor and modes; the colours its program set last, at the cursor,
    are not in it, so the text it writes next in them shows without them until it sets some;
    nor, with tmux, line drawing left on, a cursor saved, tab stops, and before tmux 3.8
    bracketed paste and the shape of the cursor.
    """

    data: bytes
    columns: int
    rows: int
    history_limit: int  # the lines the session keeps above its screen, at most, as its own limit


@dataclass(frozen=True)
class Output:
    """What the program of a session wrote, as it wrote it, for the size last given."""

    data: bytes


@dataclass(frozen=True)
class Resized:
    """The session has another size, e.g. that of another terminal used last."""

    columns: int
    rows: int


@dataclass(frozen=True)
class Discarded:
    """The stream discarded output while the reader lagged: `Stream.repaint` gives a Screen.

    Discarded, as tmux says of the output of a client in control mode that lags
    (`control_discard_pane`).
    """


@dataclass(frozen=True)
class Ended:
    """The program of the session ended; it stays, showing its last screen."""

    ending: Ending


#: What a stream gives: first a Screen, then the others as they come.
Event = Screen | Output | Resized | Discarded | Ended


class Stream(Protocol):
    """A session shown in a terminal emulator, e.g. a Terminal View: its output, and keys to it.

    Its events come as the reader takes them: while it takes none, the stream holds some of the
    output, then discards it, saying so (`Discarded`); the program never waits for the reader.
    """

    def events(self) -> AsyncIterator[Event]:
        """The events, a Screen first; they end with the session or its Keeper, or on `close`.

        With tmux, they end too once the pane shown is gone, while the session lives on, e.g.
        killed by hand beside another split off: a new stream shows the session again.
        """
        ...

    async def keys(self, data: bytes) -> None:
        """Passes `data` to the program as typed, byte for byte, e.g. ESC [ H for Home.

        Ctrl+D alone, once the program ended, closes the session instead, as attached from the
        CLI. Returns once the Keeper takes more, e.g. after a long paste, so that its caller waits.
        """
        ...

    def resize(self, columns: int, rows: int) -> None:
        """Gives the size of the terminal emulator: the session takes it if it is used last."""
        ...

    def colours(self, foreground: str, background: str) -> None:
        """Gives the colours of the terminal emulator, `#rrggbb`, which programs may ask for."""
        ...

    def repaint(self) -> None:
        """Asks for a Screen, e.g. after `Discarded`; it comes among the events, in its place.

        A Screen holds the history too, so may be large: ask once the reader has passed on what
        it took, else on a slow connection it may never catch up.
        """
        ...

    @property
    def detached(self) -> bool:
        """Whether it closed, and nothing of it is left."""
        ...

    async def close(self) -> None:
        """Detaches; the session runs on."""
        ...


@dataclass(frozen=True)
class Listing:
    """All sessions of a Keeper at one moment."""

    sessions: list[Session]
    #: Those it could not read, by the ID of their Terminal, each with why, e.g. renamed by hand
    #: to no name, or in a directory it cannot look at: they still run.
    unreadable: Mapping[uuid.UUID, str] = field(default_factory=dict[uuid.UUID, str])


class Keeper(Protocol):
    """Keeps Terminals alive: creates, lists, renames and kills them."""

    def check(self) -> None:
        """Raises KeeperError unless the Keeper can run here, e.g. a tool missing or too old."""
        ...

    def running(self) -> bool:
        """Whether its server runs: if not, it crashed, was killed, or the Machine rebooted."""
        ...

    def sessions(self) -> list[Session]:
        """All sessions, of every Terminal; empty if none run, e.g. after a reboot.

        Without what runs in them (`tpgid`, `in_foreground`, `running`), which takes asking
        the OS.
        """
        ...

    def listing(self) -> Listing:
        """All sessions, as `sessions`, with what runs in them; and the IDs of those not read."""
        ...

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
        """Starts a session in `directory`: `command`, else the login shell of the creator.

        `environment` is that of the creator, e.g. of a shell: the Terminal gets the variables
        that a terminal emulator passes on, such as DISPLAY and SSH_AUTH_SOCK, from it.
        `size`, columns and rows, is that of the terminal about to attach, if any: started so,
        it is not resized as that attaches, which redraws what its program shows.
        Raises NameTakenError if `name` is taken.

        Once its program ends, the session of a command stays, ended, showing its last screen, as
        does that of any program a signal ended; that of a shell which exited closes, as a tab of a
        terminal emulator does. So a session made by hand counts as a shell.
        """
        ...

    def adopt(self, session: Session, terminal_id: uuid.UUID) -> uuid.UUID | None:
        """Gives a session `terminal_id`, unless its ID changed since `session` was listed.

        For a session found without an ID, e.g. one started by hand, or with one that is not
        valid or is that of another. Returns the ID it has then, which another process may have
        given it meanwhile; None if it is gone.
        """
        ...

    def rename(self, name: str, new_name: str) -> None:
        """Renames a session; raises NoSuchSessionError, or NameTakenError for `new_name`."""
        ...

    def kill(
        self,
        session: Session,
        *,
        force: bool = False,
        only_at_prompt: bool = False,
        only_detached: bool = False,
    ) -> None:
        """Ends a session, its processes getting SIGHUP; raises NoSuchSessionError once gone.

        By the key of `session`, as listed, so also one renamed since. With `force`, they get
        SIGKILL first, which also ends those that ignore SIGHUP. One that ended closes. With
        `only_detached`, one that a client shows, as listed right before, is left as it is:
        raises AttachedElsewhereError. With `only_at_prompt`, one whose program runs and is not
        `in_foreground`, as listed right before, is left as it is: raises ProgramRunningError.
        Both from the same listing, a client first. A command is in the foreground as it runs,
        so the caller refuses a command Terminal itself.
        """
        ...

    def leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> list[str]:
        """The programs still running of a Terminal whose session is gone, each named once.

        E.g. one that ignores SIGHUP, which outlives closing its session. Empty once none is.
        `scoped` says whether it ran in a scope of its own (`Session.scoped`). Never the process
        asking, nor the Daemon, nor what they started. Raises LeftoversUnknownError where what is
        left cannot be told, e.g. as systemd does not answer about its scope: never empty then.
        """
        ...

    def check_leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> None:
        """Raises LeftoversUnknownError where `leftovers` cannot tell here those of a Terminal.

        That is known before asking about the Terminal: of one that ran in a scope, where the
        systemd user manager does not answer, e.g. in some sudo or container shells, or did not
        answer in time (`LeftoversUnknownError.lasting`). The manager is asked unless this Keeper
        asked it already.
        """
        ...

    def kill_leftovers(self, terminal_id: uuid.UUID, *, scoped: bool) -> bool:
        """SIGKILL for what `leftovers` finds of a Terminal, which none can ignore; best effort.

        Only while its session is gone: where this Keeper lists a session of it, e.g. one restored
        meanwhile, which has its ID, and its scope, it kills nothing, and returns False. What it
        kills is held first, then the sessions listed, so that nothing of a session that started
        meanwhile is among it. Raises KeeperError as `leftovers` does.
        """
        ...

    def shows(self, session: Session, tty: str) -> bool:
        """Whether `session` shows the terminal at `tty`, which attaching there would loop.

        So it does if `tty` is one of its panes, or that of a session attached in one of them,
        and so on. A tty that a Terminal shows through another Keeper, e.g. the tmux of the
        user, is not found.
        """
        ...

    def attach_command(self, session: Session) -> list[str]:
        """The command that attaches the terminal emulator it runs in to `session`."""
        ...

    def stream(
        self, session: Session, size: tuple[int, int]
    ) -> AbstractAsyncContextManager[Stream]:
        """Shows `session` in a terminal emulator of `size`, columns and rows, in a context.

        Raises NoSuchSessionError on entering if the session is gone.
        """
        ...
