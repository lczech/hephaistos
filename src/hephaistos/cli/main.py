import logging
import os
import shlex
import sys
import time
from collections.abc import Callable
from typing import Annotated

import typer

from hephaistos import __description__, __version__
from hephaistos.cli import (
    browse,
    clone,
    daemon,
    db,
    desktop,
    event,
    files,
    log,
    machine,
    observe,
    repo,
    scan,
    status,
    terminal,
    tty,
    worktree,
)
from hephaistos.cli import config as config_command
from hephaistos.cli.output import utf8_only
from hephaistos.core import config
from hephaistos.core.config import ConfigError
from hephaistos.core.registry import machines
from hephaistos.core.utils import logs
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import (
    PRIVATE_MODE,
    ForeignDirectoryError,
    MissingDirectoryError,
    Paths,
    absolute_home,
    short_path,
    working_directory,
)
from hephaistos.core.utils.text import NotUTF8Error
from hephaistos.daemon.errors import EX_CONFIG, NotStartedError

DEBUG_OPTION = "--debug"
# What a run's exit code tells, for its log; ours are reported as errors before exiting.
OUTCOMES = {0: "ok", 1: "aborted", 2: "usage", EX_CONFIG: "not started", 130: "interrupted"}
# Commands that run on the default settings if the config is broken: to look into it, or to
# stop the Daemon. Not `daemon run`: a Daemon on other settings than intended would mislead.
ON_DEFAULTS = frozenset({"log", "config", "daemon", "status"})
SHOWS_CONFIG = "config"  # reports a broken config itself
RUNS_DAEMON = [
    "daemon",
    "run",
]  # its records are those of the Daemon; a broken config does not start it

logger = logging.getLogger(__name__)

app = typer.Typer(
    no_args_is_help=True,
    help=__description__,
    pretty_exceptions_show_locals=False,
    rich_markup_mode="markdown",  # rewraps docstrings' paragraphs; `code` as code
)
app.add_typer(machine.app, name="machine")
app.add_typer(repo.app, name="repo")
app.add_typer(clone.app, name="clone")
app.add_typer(worktree.app, name="worktree")
app.add_typer(terminal.app, name="terminal")
app.add_typer(event.app, name="event")
app.add_typer(db.app, name="db")
app.add_typer(log.app, name="log")
app.add_typer(files.app, name="files")
app.add_typer(config_command.app, name="config")
app.add_typer(daemon.app, name="daemon")
app.add_typer(desktop.app, name="desktop")
app.command()(observe.observe)
app.command()(scan.scan)
app.command()(browse.browse)
app.command()(status.status)


def without_debug(args: list[str]) -> tuple[list[str], bool]:
    """The arguments without `--debug`, accepted anywhere before `--`, and whether it was there."""
    end = args.index("--") if "--" in args else len(args)
    kept = [arg for arg in args[:end] if arg != DEBUG_OPTION]
    return kept + args[end:], len(kept) < end


def _check_config(args: list[str], problem: ConfigError) -> None:
    """Raises a broken config's problem, or warns if the command runs on the defaults anyway.

    Showing help or the version needs no settings, and ON_DEFAULTS help to look into it.
    """
    head = args[: args.index("--")] if "--" in args else args
    if head and {"--help", "--version"}.isdisjoint(head):
        if head[:2] == RUNS_DAEMON:
            raise NotStartedError(str(problem)) from problem
        if head[0] not in ON_DEFAULTS:
            raise problem
    if head[:1] != [SHOWS_CONFIG]:
        typer.echo(f"warning: {problem}; using the defaults", err=True)


def _invoke(
    args: list[str], logged: logs.DayFileHandler, problem: ConfigError | None
) -> tuple[int | str | None, str]:
    """Runs the command; returns its exit code and outcome, having reported any error."""
    try:
        if problem is not None:
            _check_config(args, problem)
        app(args)
    except SystemExit as stop:
        code = stop.code
        if code is None or isinstance(code, int):
            return code, OUTCOMES.get(code or 0, f"exit {code}")
        return code, f"error: {code}"  # a message, exiting with 1
    except HephaistosError as error:
        typer.echo(f"error: {error}", err=True)
        return error.exit_code, f"error: {error}"
    except Exception as error:
        logger.exception("unexpected %s", type(error).__name__)
        typer.echo(f"error: unexpected {type(error).__name__}: {error}", err=True)
        if logged.failure is not None:
            raise  # the traceback cannot go to the log
        typer.echo(f"details: hephaistos log show --pid {os.getpid()}", err=True)
        return 1, "unexpected"
    return 0, "ok"


def run() -> None:
    """Entry point: runs a command and logs it; our own errors are messages, not tracebacks.

    A relative HEPHAISTOS_HOME is made absolute first.
    Settings are loaded next; a broken config stops all commands but `--help`, `--version` and
    those in ON_DEFAULTS. With `--debug`, this run logs at debug level and also shows its records
    on stderr.
    `log` commands log only what goes wrong, so that showing the log does not add to it.
    """
    args, debug = without_debug(sys.argv[1:])
    try:
        absolute_home()
        paths = Paths.from_environment()
        opened = paths.make_private()
    except (MissingDirectoryError, ForeignDirectoryError, NotUTF8Error) as error:  # before logging
        typer.echo(f"error: {error}", err=True)
        sys.exit(1)
    problem = None
    try:
        settings = config.load(paths.config_dir).settings
    except ConfigError as error:
        problem, settings = error, config.DEFAULTS
    config.activate(settings)
    process = "daemon" if args[:2] == RUNS_DAEMON else "cli"
    level = logging.DEBUG if debug else settings.log.level.number
    logged = logs.start(logs.Setup(paths.state_dir, process, level, shown=debug))
    started = time.monotonic()
    command = shlex.join(["hephaistos", *args])
    quiet = args[:1] == ["log"]
    if not quiet:
        logger.info(
            "start: %s", command, extra={"version": __version__, "cwd": working_directory()}
        )
    for directory in opened:
        too_open = "permissions of %s were too open; changed them to %o"
        logger.warning(too_open, directory, PRIVATE_MODE)
        if not debug:  # shown already
            typer.echo(f"warning: {too_open % (short_path(directory), PRIVATE_MODE)}", err=True)
    try:
        code, outcome = _invoke(args, logged, problem)
        duration = round(time.monotonic() - started, 3)
        if not quiet:
            logger.info("end: %s", outcome, extra={"exit_code": code, "duration": duration})
    finally:
        if logged.failure is not None:
            typer.echo(f"warning: the last write to the log failed: {logged.failure}", err=True)
        logs.stop()
    sys.exit(code)


def _print_version(*, value: bool) -> None:
    """Prints the version and stops, if `--version` was given."""
    if value:
        typer.echo(f"hephaistos {__version__}")
        raise typer.Exit


@app.callback()
def main(
    *,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_print_version, is_eager=True, help="Show the version and exit."
        ),
    ] = False,
    debug: Annotated[  # `run` takes it, from anywhere in the command
        bool,
        typer.Option(
            DEBUG_OPTION, help="Log details of this run and show them on stderr; also at the end."
        ),
    ] = False,
) -> None:
    """Options that apply to all commands."""


def _confirm_reset(paths: Paths) -> None:
    """Asks before replacing this Machine's database; raises typer.Abort if declined."""
    if not tty.interactive():
        raise HephaistosError("--reset replaces this machine's database; confirm with --yes")
    old = machines.previous(paths)
    replaced = f"Machine {old.name} ({old.id})" if old else "The machine (unreadable)"
    typer.echo("Reset hephaistos on this machine?")
    typer.echo(f"  {replaced} is replaced by a new one with a new ID.")
    typer.echo(f"  Its database moves to {short_path(paths.database_backup)},")
    typer.echo("  replacing any earlier backup.")
    if not typer.confirm("Continue?", default=False):
        raise typer.Abort


def _install(part: str, install: Callable[[], None], later: str) -> None:
    """Runs one of `setup`'s parts; if it fails or is declined, says so, and how to do it later."""
    try:
        install()
    except HephaistosError as error:
        typer.echo(f"warning: skipped {part}: {error}; to do it later: `{later}`", err=True)
    except typer.Abort:
        typer.echo(f"Skipped {part}; to do it later: `{later}`")


@app.command()
def setup(
    name: Annotated[
        str | None,
        typer.Option(
            help="Name of this machine. Default: its hostname, or with --reset its name.",
            callback=utf8_only,
        ),
    ] = None,
    *,
    reset: Annotated[
        bool,
        typer.Option(
            "--reset", help="Set up again, with a new database; the old one is kept as a backup."
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Reset without asking.")] = False,
    no_daemon: Annotated[
        bool, typer.Option("--no-daemon", help="Skip `daemon install`: the daemon's service.")
    ] = False,
    no_desktop: Annotated[
        bool,
        typer.Option(
            "--no-desktop", help="Skip `desktop install`: the desktop entry of the desktop app."
        ),
    ] = False,
) -> None:
    """Set up hephaistos on this machine: its database, the daemon and the desktop app.

    Again to update the daemon's service and the desktop app, keeping the database; with --reset, a
    new one. Each part also has its own command; a part that fails is skipped, saying why. The
    Desktop only in a graphical session.
    """
    paths = Paths.from_environment()
    existing = paths.database.exists()
    if existing and not reset:
        found = machines.previous(paths)
        typer.echo("Already set up" + (f": machine {found.name} ({found.id})" if found else ""))
    else:
        if reset and not yes and existing:
            _confirm_reset(paths)
        if reset and not existing:
            typer.echo("Nothing to reset")
        created = machines.set_up(paths, name, reset=reset)
        typer.echo(f"Set up machine {created.name} ({created.id}), data in {paths.data_dir}")
        if reset and existing:
            typer.echo(f"The old database is kept as {short_path(paths.database_backup)}")
    if not no_daemon:
        _install("the daemon", daemon.install, "hephaistos daemon install")
    if no_desktop:
        return
    if not any(os.environ.get(variable) for variable in browse.SESSION_VARIABLES):
        typer.echo("No graphical session here; skipped the desktop app")
        return
    _install("the desktop app", desktop.install, "hephaistos desktop install")
