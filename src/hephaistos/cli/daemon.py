"""`hephaistos daemon`: the background process that keeps this Machine's State fresh."""

import base64
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from hephaistos.cli import tty
from hephaistos.cli.output import (
    JsonOption,
    TimeFormatOption,
    chosen_time_format,
    print_fields,
    print_json,
    time_formatter,
)
from hephaistos.core import config
from hephaistos.core.config import TimeFormat
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths, own_checkout, short_path
from hephaistos.core.utils.text import number_text
from hephaistos.daemon import checks, report, unit
from hephaistos.daemon import status as daemon_status
from hephaistos.daemon.errors import NotStartedError
from hephaistos.daemon.report import Report
from hephaistos.daemon.server import ports
from hephaistos.daemon.server import token as server_token
from hephaistos.daemon.status import PassStatus, ServerStatus, Status

NOT_RUNNING = 3  # the exit code of `status`, as for systemctl

VERSE = "RGVtb25zIHJ1biB3aGVuIGEgZ29vZCBtYW4gZ29lcyB0byB3YXIsCk5pZ2h0IHdpbGwgZmFsbCBhbmQgZHJvd24gdGhlIHN1biwKV2hlbiBhIGdvb2QgbWFuIGdvZXMgdG8gd2FyLgoKRnJpZW5kc2hpcCBkaWVzIGFuZCB0cnVlIGxvdmUgbGllcywKTmlnaHQgd2lsbCBmYWxsLCBhbmQgdGhlIGRhcmsgd2lsbCByaXNlLApXaGVuIGEgZ29vZCBtYW4gZ29lcyB0byB3YXIuCgpEZW1vbnMgcnVuLCBidXQgY291bnQgdGhlIGNvc3Q7ClRoZSBiYXR0bGUncyB3b24sIGJ1dCB0aGUgY2hpbGQgaXMgbG9zdC4="  # noqa: E501 - one encoded verse

app = typer.Typer(
    no_args_is_help=True,
    help="The daemon: observes this machine and serves its GUIs, in the background.",
)


@app.command()
def run(
    *,
    doctor_who: Annotated[bool, typer.Option("--doctor-who", hidden=True)] = False,
) -> None:
    """Run the daemon in the foreground, until stopped (Ctrl+C or SIGTERM).

    It runs the parts its settings enable: the watcher observes this machine's clones every
    watcher.interval seconds and when a GUI asks, with git at low priority; the server gives
    GUIs access, on 127.0.0.1 at server.port. One daemon runs per machine.
    """
    if doctor_who:
        typer.echo(base64.b64decode(VERSE).decode())
        return
    try:
        from hephaistos.daemon import main as daemon  # noqa: PLC0415 - only this command needs it
    except ModuleNotFoundError as error:
        if error.name is None or error.name.partition(".")[0] == "hephaistos":
            raise
        raise NotStartedError(
            f"hephaistos is missing the package {error.name}; reinstall it with its dependencies,"
            f" e.g. `{_reinstall_text()}`"
        ) from None
    daemon.run(Paths.from_environment(), lambda text: typer.echo(text, err=True))


def _reinstall_text() -> str:
    """How to reinstall hephaistos: from its checkout, if it runs from one."""
    if (checkout := own_checkout()) is not None:
        return f"uv tool install --reinstall --editable {short_path(checkout)}"
    return "uv tool install --reinstall hephaistos"


def executable() -> Path:
    """The hephaistos running now, by the path it was run as: links stay links."""
    path = Path(os.path.abspath(sys.argv[0]))  # noqa: PTH100 - Path.absolute keeps `..`
    if not path.is_file():
        raise HephaistosError(f"cannot find the hephaistos executable: {sys.argv[0]} is not a file")
    return path


def _linger_text() -> str:
    """Whether linger is on, and what that means for the Daemon."""
    if unit.has_linger():
        return "Linger is on: the daemon starts at boot and keeps running after logout."
    return (
        "Linger is off: the daemon starts at login and stops at logout;"
        " `hephaistos daemon install --linger` keeps it running."
    )


@app.command()
def install(
    *,
    linger: Annotated[
        bool,
        typer.Option("--linger", help="Also start it at boot and keep it after logout (loginctl)."),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", help="Replace a unit of another installation without asking.")
    ] = False,
) -> None:
    """Install the daemon as a systemd user service and start it; run it again to update it.

    The service runs this hephaistos instance, by the path it was run as, with HEPHAISTOS_HOME and
    the XDG directories of this shell. It starts at login, or with --linger at boot. A service that
    runs another hephaistos instance, or with other directories, is replaced only if you agree.
    """
    installed = unit.installed_text()
    if installed is not None and not yes:
        differences = unit.installation_differences(installed, executable(), os.environ)
        tty.confirm_other_installation(
            "The systemd unit for the daemon differs from this command:",
            differences,
            installed="unit",
            action="replace the systemd unit and restart the daemon",
        )
    paths = Paths.from_environment()
    previous = daemon_status.read(paths.state_dir)
    running = previous.pid if previous and daemon_status.is_running(paths.state_dir) else None
    done = unit.install(executable(), os.environ)
    where = short_path(unit.unit_file())
    if done.created:
        typer.echo(f"Installed {where}")
    elif done.added or done.removed:
        typer.echo(f"Updated {where}:")
        for line in done.removed:
            typer.echo(f"  - {line}")
        for line in done.added:
            typer.echo(f"  + {line}")
    else:
        typer.echo(f"Already installed: {where}")
    pid = unit.wait_started(paths, running if done.restarted else None)
    typer.echo(
        f"Restarted the daemon (pid {pid})"
        if done.restarted
        else f"The daemon is running (pid {pid})"
    )
    for name in unit.settings_variables(os.environ):
        typer.echo(f"warning: the daemon will not see {name}; put it in config.toml", err=True)
    if linger:
        unit.enable_linger()
    typer.echo(_linger_text())


@app.command()
def uninstall(
    *,
    yes: Annotated[
        bool, typer.Option("--yes", help="Remove a unit of another installation without asking.")
    ] = False,
) -> None:
    """Stop the daemon and remove its systemd user service.

    A service that runs another hephaistos instance, or with other directories, only if you agree.
    """
    installed = unit.installed_text()
    if installed is not None and not yes:
        differences = unit.installation_differences(installed, executable(), os.environ)
        tty.confirm_other_installation(
            "The systemd unit for the daemon differs from this command:",
            differences,
            installed="unit",
            action="remove the systemd unit and stop the daemon",
        )
    if not unit.uninstall():
        typer.echo("Not installed")
        return
    typer.echo(f"Stopped the daemon and deleted {short_path(unit.unit_file())}")
    if unit.has_linger():
        typer.echo(
            "Linger stays enabled for all your user services;"
            " turn it off with `loginctl disable-linger`."
        )


@app.command()
def start() -> None:
    """Start the installed daemon through systemd."""
    pid = unit.start(Paths.from_environment())
    typer.echo(f"The daemon is running (pid {pid})")


@app.command()
def stop() -> None:
    """Stop the daemon, also one started with `daemon run`; it starts again at the next login."""
    pid = unit.stop(Paths.from_environment())
    typer.echo("The daemon is not running" if pid is None else f"Stopped the daemon (pid {pid})")


@app.command()
def restart() -> None:
    """Restart the installed daemon, e.g. to apply new code or settings."""
    pid = unit.restart(Paths.from_environment())
    typer.echo(f"Restarted the daemon (pid {pid})")


def _unit_text(found: Report) -> str:
    """The `Unit` line of `status`."""
    state = found.unit
    if state is None:
        return "systemd not available"
    if found.installed is None:
        return "not installed"
    active = state.active_state
    if active == "failed" and state.exit_code:
        active += f" (exit code {state.exit_code})"
    enabled = "enabled" if state.enabled else "disabled"
    return f"installed, {enabled}, {active}; linger {'on' if found.linger else 'off'}"


def _daemon_text(found: Report, when: Callable[[datetime], str]) -> str:
    """The `Daemon` line of `status`."""
    last = found.status
    if found.running:
        how = "running" if found.under_systemd else "running (not under systemd)"
        current = found.current
        if current is None:
            return how
        started = when(current.started_at)
        return f"{how}, pid {current.pid}, started {started}, version {current.version}"
    if last is None:
        return "not running; never ran"
    if last.stopped_at is not None:
        return f"not running; stopped {when(last.stopped_at)}"
    return f"not running; did not shut down cleanly, last seen {when(last.last_seen_at)}"


def _last_pass_text(done: PassStatus | None, when: Callable[[datetime], str]) -> str:
    """The `Last pass` line of `status`."""
    if done is None:
        return "none yet"
    by = "the watcher" if done.trigger == "watcher" else "API request"
    text = f"{when(done.finished_at)} ({done.duration:g} s), by {by}"
    if done.error is not None:
        return f"{text}; failed: {done.error}"
    return "; ".join((text, *done.problems))


def _watcher_text(current: Status, now: datetime, when: Callable[[datetime], str]) -> str:
    """The `Watcher` line of `status`: its timer."""
    if "watcher" not in current.parts:
        return "passes only on request (watcher.interval is 0)"
    done = current.watcher
    text = f"every {config.settings().watcher.interval:g} s"
    if done is None:
        return f"{text}; first pass running"
    if report.is_stalled(done, now):
        return f"{text}; stalled: last pass {when(done.finished_at)}"
    next_at = report.next_pass_at(done)
    wait = 0 if next_at is None else (next_at - now).total_seconds()
    return f"{text}; next pass in {max(0, round(wait))} s"


def _server_text(server: ServerStatus, when: Callable[[datetime], str]) -> str:
    """The `Server` line of `status`."""
    if server.error is not None:
        return f"failed: {server.error}"
    if not server.listening:
        return "starting"
    text = f"listening on {server.address}; "
    if server.last_request_at is None:
        text += "no requests yet"
    else:
        requests = number_text(server.requests, "request")
        text += f"{requests} since start, last {when(server.last_request_at)}"
    text += f"; {server.refused} refused" if server.refused else ""
    return text + (f"; {number_text(server.live, 'live connection')}" if server.live else "")


@app.command()
def status(time_format: TimeFormatOption = None, *, as_json: JsonOption = False) -> None:
    """Show whether the daemon is running, how it is installed, and how its parts are doing.

    Exits with 0 if it runs, 3 if not.
    """
    paths = Paths.from_environment()
    now = datetime.now(UTC)
    found = report.report(paths)
    if as_json:
        print_json(report.report_json(found, now))
    else:
        _print_status(found, now, time_format)
    if not found.running:
        raise typer.Exit(NOT_RUNNING)


def when_formatter(time_format: TimeFormat | None, now: datetime) -> Callable[[datetime], str]:
    """How `status` words a time: `3m ago`, or `at 14:03`."""
    shown = time_formatter(time_format, TimeFormat.RELATIVE, now)
    relative = chosen_time_format(time_format, TimeFormat.RELATIVE) is TimeFormat.RELATIVE

    def when(at: datetime) -> str:
        text = shown(at)
        if not relative:
            return f"at {text}"
        return text if text == "now" else f"{text} ago"

    return when


def status_fields(
    found: Report, now: datetime, when: Callable[[datetime], str]
) -> list[tuple[str, str]]:
    """The lines of `status`: the unit, the Daemon, and its parts while it runs."""
    fields = [("Unit", _unit_text(found)), ("Daemon", _daemon_text(found, when))]
    current = found.current
    if current is not None:
        fields.append(("Last pass", _last_pass_text(current.watcher, when)))
        fields.append(("Watcher", _watcher_text(current, now, when)))
    if current is not None and current.server is not None:
        fields.append(("Server", _server_text(current.server, when)))
    return fields


def _print_status(found: Report, now: datetime, time_format: TimeFormat | None) -> None:
    """Prints a report as `status` shows it: a line each, the problems of the unit on stderr."""
    print_fields(status_fields(found, now, when_formatter(time_format, now)))
    for problem in checks.unit_problems(os.environ):
        fix = "" if problem.fix is None else f"; {problem.fix}"
        typer.echo(f"warning: {problem.name}: {problem.text}{fix}", err=True)


@app.command()
def token(
    *,
    url: Annotated[
        bool,
        typer.Option(
            "--url", help="Print a link that opens the GUI in a browser, giving it the token."
        ),
    ] = False,
    renew: Annotated[
        bool, typer.Option("--renew", help="Replace it: every client needs the new one.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Renew without asking.")] = False,
) -> None:
    """Print the token that clients send to this machine's server.

    A client that can log in as you reads it with `ssh <machine> hephaistos daemon token`.
    """
    paths = Paths.from_environment()
    port = _own_server_port(paths) if url else None
    if renew:
        if not yes:
            tty.confirm(
                "This logs out every client of this machine's server. Renew the token?",
                default=False,
                action="renew it",
            )
        value = server_token.renew(paths)
    else:
        value = server_token.token(paths)
    typer.echo(value if port is None else _link(port, value))


def _link(port: int, value: str) -> str:
    """The link that opens the GUI with the token."""
    # In the fragment, after `#`, the token never reaches a server; the GUI's page reads it.
    return f"http://127.0.0.1:{port}/#token={value}"


def server_link(paths: Paths) -> str:
    """The link that opens this Machine's GUI; raises unless our own Server listens."""
    return _link(_own_server_port(paths), server_token.token(paths))


def _own_server_port(paths: Paths) -> int:
    """The port our Server listens on; raises unless it runs and the user holds the port."""
    found = (
        daemon_status.read(paths.state_dir) if daemon_status.is_running(paths.state_dir) else None
    )
    server = found.server if found is not None and found.stopped_at is None else None
    if server is None or not server.listening:
        raise HephaistosError("the server is not running; see `hephaistos daemon status`")
    if ports.holder(server.port) != os.getuid():
        raise HephaistosError(
            f"port {server.port} is not in use by your user;"
            " hephaistos gives the token only to a server of your user"
        )
    return server.port
