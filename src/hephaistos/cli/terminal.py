"""`hephaistos terminal`: Terminals, shells or commands that outlive what shows them."""

import logging
import os
import shlex
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from hephaistos.cli import tty
from hephaistos.cli.output import (
    JsonOption,
    TimeFormatOption,
    full_time,
    print_fields,
    print_json,
    print_table,
    time_formatter,
    utf8_only,
)
from hephaistos.core import config, serialize
from hephaistos.core.config import TimeFormat
from hephaistos.core.db.sessions import read_session
from hephaistos.core.observers import terminals as observer
from hephaistos.core.observers.terminals import Result
from hephaistos.core.registry import clones
from hephaistos.core.registry.clones import CheckoutDetails
from hephaistos.core.state import terminals
from hephaistos.core.state.terminals import TerminalState
from hephaistos.core.terminals import actions
from hephaistos.core.terminals.keeper import TERMINAL_VARIABLE, ProgramRunningError
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths, short_path
from hephaistos.core.utils.text import escaped

log = logging.getLogger(__name__)

app = typer.Typer(
    no_args_is_help=True,
    help="Terminals: shells or commands on this machine that outlive what shows them.",
)

NameArgument = Annotated[str, typer.Argument(help="Name of the terminal.", callback=utf8_only)]


def _observed(paths: Paths) -> Result:
    """Observes first: Terminals change between the passes of the Watcher, e.g. by `exit`.

    Says what it could not observe of single Terminals, which show as they were; returns why it
    could not observe at all, if so, which `_said_unobserved` says, once the Terminals are read.
    """
    result = observer.observe(paths)
    for problem in result.problems:
        typer.echo(f"warning: {problem}", err=True)
    return result


def _said_unobserved(result: Result, found: Sequence[TerminalState]) -> None:
    """Says that the Terminals shown are as last observed, and when that was.

    tmux could not be asked now: the error of `result` says why, and what to do.
    """
    if result.error is None:
        return
    seen = max((state.observed_at.datetime for state in found), default=None)
    when = "stored" if seen is None else f"observed at {full_time(seen)}"
    typer.echo(f"warning: showing terminals as last {when}: {result.error}", err=True)


def _command_text(state: TerminalState) -> str:
    return "-" if state.command is None else escaped(shlex.join(state.command))


def _repository(checkout: CheckoutDetails | None) -> str:
    return "-" if checkout is None else checkout.clone.repository.name


def _status_text(state: TerminalState) -> str:
    """Its status, with how an ended one ended or why a lost one went.

    E.g. `ended (finished)`, `ended (status 1)`, `ended (signal 9, SIGKILL)`, `ended (status 1,
    screen gone)`, `lost (machine restarted)`, `closing (python3 is still running)`, `lost
    (tmux server exited; python3 is still running)`, and of one that closed by itself with
    programs left, e.g. a shell that exited, `ended (session closed; python3 is still running)`.
    """
    left = terminals.still_running_text(state.still_running) if state.still_running else ""
    if state.status is terminals.TerminalStatus.CLOSING and left:
        return f"closing ({left})"
    if state.status is terminals.TerminalStatus.LOST and state.gone_because is not None:
        why = terminals.GONE_TEXTS[state.gone_because].removeprefix("the ")
        return f"lost ({why}{f'; {left}' if left else ''})"
    if state.status is not terminals.TerminalStatus.ENDED:
        return state.status.value
    gone = ""
    if state.gone_because is terminals.GoneBecause.CLOSED:
        gone = "session closed"
    elif state.session_gone:
        gone = "screen gone"
    how = ", ".join(part for part in (terminals.ending_brief(state), gone) if part)
    return f"ended ({how}{f'; {left}' if left else ''})"


def _attach_text(state: TerminalState) -> str:
    """How to attach to it later."""
    return shlex.join(["hephaistos", "terminal", "attach", state.name])


def _attachable() -> None:
    if not tty.attachable():
        raise HephaistosError(
            "this command attaches only when run interactively; run it in a terminal emulator"
        )


def _become(command: list[str]) -> NoReturn:
    """Becomes `command`, e.g. plain `tmux attach-session`, logging that this command ends."""
    log.info("end: becomes %s", shlex.join(command))
    sys.stdout.flush()
    os.execvp(command[0], command)  # noqa: S606 - tmux, as the settings name it


@contextmanager
def _said_where() -> Generator[None]:
    """Says where to do what the Core refused as no systemd user manager answers this command.

    It refuses so to close, kill or restore a Terminal that ran in a scope, e.g. in some sudo or
    container shells; the Daemon, as the GUI reaches it, and a login shell reach the manager.
    """
    try:
        yield
    except actions.ScopeUnreachableError as refused:
        if not refused.lasting:  # it says to try again
            raise
        raise HephaistosError(
            f"{refused}, as in some sudo or container shells; {refused.done} it from the GUI,"
            " or from a login shell"
        ) from None


def _attached(paths: Paths, name: str) -> NoReturn:
    """Becomes plain `tmux attach-session` to the Terminal, restored first if it was lost."""
    _attachable()
    with _said_where():
        _, command = actions.attach(paths, name, tty=tty.terminal_name(), size=tty.terminal_size())
    _become(command)


@app.command(context_settings={"allow_interspersed_args": False})
def create(
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="What it runs, after `--`; else your login shell.",
            show_default=False,
            callback=utf8_only,
        ),
    ] = None,
    *,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            "-n",
            help="Its name; else the directory name, numbered: proj-1.",
            callback=utf8_only,
        ),
    ] = None,
    directory: Annotated[
        Path,
        typer.Option(
            "--dir",
            "-d",
            help="Where it starts.",
            show_default="the current directory",
            readable=False,  # entering needs execute, which `create` checks itself, and says so
        ),
    ] = Path(),
    detached: Annotated[
        bool,
        typer.Option(
            "--detached",
            help="Do not attach; it never does when not run interactively.",
        ),
    ] = False,
) -> None:
    """Create a terminal, running your shell or a command, and attach to it, unless --detached."""
    paths = Paths.from_environment()
    attaching = not detached and tty.attachable()
    size = tty.terminal_size() if attaching else None  # started so, not resized as it attaches
    created = actions.create(paths, directory, name=name, command=command, size=size)
    if attaching:
        _become(actions.attach_created(paths, created, tty=tty.terminal_name()))
    # What it runs may end any moment: say what it was given, and how it ended, if it has.
    given = "" if created.command is None else f", with command: {_command_text(created)}"
    typer.echo(
        f"Created terminal {escaped(created.name)} in {short_path(created.directory)}{given}"
    )
    if created.status is terminals.TerminalStatus.ENDED:
        typer.echo(f"  its command {terminals.ending_text(created)}")
        typer.echo(f"  see its last screen with: {_attach_text(created)}")
        return
    typer.echo(f"  attach with: {_attach_text(created)}")


@app.command()
def attach(name: NameArgument) -> None:
    """Attach to a terminal with tmux; a lost one is restored first, as a shell.

    Plain tmux: Ctrl+B d detaches, and leaves the terminal running. An ended one shows its last
    screen; Ctrl+D closes it.
    """
    _attached(Paths.from_environment(), name)


@app.command("list")
def list_(*, time_format: TimeFormatOption = None, as_json: JsonOption = False) -> None:
    """List the terminals of this machine."""
    paths = Paths.from_environment()
    observed = _observed(paths)
    with read_session(paths) as session:
        found = terminals.on_this_machine(session)
        _said_unobserved(observed, found)
        if as_json:
            print_json(serialize.terminals_json(session))
            return
        known = clones.on_this_machine(session)
        checkouts = [clones.recorded_checkout(session, state.directory, known) for state in found]
    formatted = time_formatter(time_format, TimeFormat.RELATIVE)
    print_table(
        ["name", "status", "repository", "directory", "program", "attached", "active"],
        [
            [
                escaped(state.name),
                _status_text(state),
                _repository(checkout),
                short_path(state.directory),
                escaped(state.program) or "-",
                str(state.attached) if state.attached else "-",
                formatted(state.active_at),
            ]
            for state, checkout in zip(found, checkouts, strict=True)
        ],
    )


@app.command()
def show(
    name: NameArgument, *, time_format: TimeFormatOption = None, as_json: JsonOption = False
) -> None:
    """Show a terminal: where it started, what runs in it, and its checkout."""
    paths = Paths.from_environment()
    observed = _observed(paths)
    with read_session(paths) as session:
        state = terminals.by_name(session, name)
        _said_unobserved(observed, [state])
        if as_json:
            print_json(serialize.terminal_json(session, state))
            return
        checkout = clones.recorded_checkout(session, state.directory)
    formatted = time_formatter(time_format, TimeFormat.FULL)
    current = state.current_directory
    where = None
    if checkout is not None:
        worktree = checkout.worktree
        where = checkout.clone.clone.display_path if worktree is None else worktree.path
    print_fields(
        [
            ("name", escaped(state.name)),
            ("id", str(state.id)),
            ("status", _status_text(state)),
            *_ending_fields(state, formatted),
            ("directory", short_path(state.directory)),
            ("current directory", "-" if current is None else short_path(current)),
            ("program", escaped(state.program) or "-"),
            ("command", _command_text(state)),
            ("attached", str(state.attached)),
            *([("panes", str(state.panes))] if state.panes > 1 else []),
            ("repository", _repository(checkout)),
            ("checkout", "-" if where is None else short_path(where)),
            ("started", formatted(state.started_at)),
            ("active", formatted(state.active_at)),
            ("observed", formatted(state.observed_at.datetime)),
            *_next_fields(state),
        ]
    )


def _next_fields(state: TerminalState) -> list[tuple[str, str]]:
    """What the user can do with one whose session is gone, which needs them to act."""
    attach, close, kill = (
        shlex.join(["hephaistos", "terminal", verb, state.name])
        for verb in ("attach", "close", "kill")
    )
    # What is left of one gone with its server, e.g. a program that ignored SIGHUP.
    removes = (
        f"`{kill}` kills what is still running in it, and removes it"
        if state.still_running
        else f"`{close}` removes it"
    )
    if state.status is terminals.TerminalStatus.LOST and state.still_running:
        restores = f"`{attach}` restores it, as a new shell"
        return [("next", f"`{kill}` kills what is still running in it; then {restores}")]
    if state.status is terminals.TerminalStatus.LOST:
        return [("next", f"`{attach}` restores it, as a new shell; {removes}")]
    if state.status is terminals.TerminalStatus.CLOSING:
        return [("next", f"`{kill}` kills what is still running in it")]
    if state.session_gone:
        return [("next", removes)]
    return []


def _ending_fields(
    state: TerminalState, formatted: Callable[[datetime], str]
) -> list[tuple[str, str]]:
    """When an ended one ended, and when its session was noticed gone, if it was.

    How and why are in its status: e.g. `ended (status 1, screen gone)`.
    """
    fields: list[tuple[str, str]] = []
    if state.status is terminals.TerminalStatus.ENDED and state.ended_at is not None:
        fields.append(("ended", formatted(state.ended_at)))
    if state.closed_at is not None:
        fields.append(("closed", formatted(state.closed_at)))  # as asked, e.g. while closing
    if state.noticed_at is not None:
        fields.append(("noticed", formatted(state.noticed_at)))  # when its session was found gone
    return fields


@app.command()
def rename(
    name: NameArgument,
    new_name: Annotated[
        str, typer.Argument(help="Its new name.", show_default=False, callback=utf8_only)
    ],
) -> None:
    """Rename a terminal."""
    renamed = actions.rename(Paths.from_environment(), name, new_name)
    if new_name == name:
        typer.echo(f"Terminal {escaped(name)} already has that name")
        return
    typer.echo(f"Renamed terminal {escaped(name)} to {escaped(renamed.name)}")


def _closed(name: str, *, force: bool) -> None:
    """Closes a Terminal, or with `force` kills it, and says which it did.

    What is left of a Terminal whose session is gone is removed. Run in a terminal, closing asks
    first if a program runs in it, e.g. vim; scripts close it without asking, and so does this
    command where it runs in the Terminal it closes, as it is then what runs there. Once asked,
    it closes the Terminal it asked about, by its ID, also if renamed meanwhile.

    Closing waits up to `terminals.kill_after_seconds` for what ignores SIGHUP, then names what
    is still running, and the command that kills it. Killing what cannot be killed fails, naming
    it (NotKilledError). Killing a lost one kills only what is left of it: it stays lost, to be
    restored.
    """
    paths = Paths.from_environment()
    wait = actions.SETTLE if force else config.settings().terminals.kill_after_seconds
    with _said_where():
        try:
            closed = actions.close(
                paths, name, force=force, only_at_prompt=not force and tty.attachable(), wait=wait
            )
        except ProgramRunningError as running:
            refused = running.terminal_id
            inside = refused is not None and os.environ.get(TERMINAL_VARIABLE) == str(refused)
            if not inside and not typer.confirm(f"{running}. Close it?", default=False):
                raise typer.Abort from None
            closed = actions.close(paths, name if refused is None else refused, wait=wait)
    was = closed.was
    if closed.lost is not None:
        attach = shlex.join(["hephaistos", "terminal", "attach", closed.lost.name])
        name = escaped(was.name)
        done = (
            f"Killed the processes left in lost terminal {name}"
            if was.still_running
            else f"No processes were left in lost terminal {name} to kill"
        )
        typer.echo(f"{done}; `{attach}` restores it")
        return
    if was.session_gone and closed.closing is None:
        done = "Removed"
    elif force and was.status in {terminals.TerminalStatus.OPEN, terminals.TerminalStatus.CLOSING}:
        done = "Killed"
    else:
        done = "Closed"
    which = (
        ""
        if was.status in {terminals.TerminalStatus.OPEN, terminals.TerminalStatus.CLOSING}
        else f"{was.status.value} "
    )
    said = f"{done} {which}terminal {escaped(was.name)}"
    if closed.closing is not None:
        left = terminals.still_running_text(closed.closing.still_running)
        kill = shlex.join(["hephaistos", "terminal", "kill", closed.closing.name])
        said += f"; {left} in it; `{kill}` kills it"
    typer.echo(said)


@app.command()
def close(name: NameArgument) -> None:
    """Close a terminal, as a terminal emulator closes a tab: what runs in it gets SIGHUP.

    An ended one closes with its last screen, as Ctrl+D in it does; a lost one is removed. What
    ignores SIGHUP runs on: the terminal is closing until it ends, or is killed; so is a lost
    one, while what ignored SIGHUP as its tmux server ended runs on.
    """
    _closed(name, force=False)


@app.command()
def kill(name: NameArgument) -> None:
    """Kill a terminal that does not close: what runs in it gets SIGKILL, which none can ignore.

    Also what is left of one closing, or lost, which stays lost, to be restored.
    """
    _closed(name, force=True)
