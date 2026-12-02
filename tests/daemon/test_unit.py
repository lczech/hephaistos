import io
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hephaistos.cli import tty
from hephaistos.core.utils.installation import Difference
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon import status, unit
from hephaistos.daemon.about import running_version
from support import Spawn, run_cli

UNIT = "~/.config/systemd/user/hephaistos.service"
ASK = "this command asks for confirmation only when run interactively"


def _calls() -> list[str]:
    """The fake systemctl and loginctl calls, without the queries."""
    calls = (Path(os.environ["FAKE_SYSTEMD"]) / "calls").read_text(encoding="utf-8").splitlines()
    return [call for call in calls if " show" not in call and not call.endswith(" --version")]


def _pid(paths: Paths) -> int:
    found = status.read(paths.state_dir)
    assert found is not None
    return found.pid


def test_a_unit_not_utf8_is_not_ours() -> None:
    unit.unit_file().parent.mkdir(parents=True)
    unit.unit_file().write_bytes(b"[Unit]\nDescription=raw-\xff\n")
    with pytest.raises(unit.ForeignUnitError, match="is not UTF-8, so not written by hephaistos"):
        unit.installed_text()


def test_unit_text_round_trip() -> None:
    env = {"HEPHAISTOS_HOME": "/data/100% mine", "XDG_DATA_HOME": "", "OTHER": "x"}
    text = unit.unit_text(Path('/opt/my "tools"/hephaistos'), env)
    assert 'ExecStart="/opt/my \\"tools\\"/hephaistos" daemon run' in text.splitlines()
    assert 'Environment="HEPHAISTOS_HOME=/data/100%% mine"' in text.splitlines()
    assert unit.installed_executable(text) == Path('/opt/my "tools"/hephaistos')
    assert unit.installed_variables(text) == {"HEPHAISTOS_HOME": "/data/100% mine"}
    assert unit.path_differences(text, env) == []
    differences = unit.path_differences(text, {"XDG_DATA_HOME": "/d"})
    assert differences == [
        Difference("HEPHAISTOS_HOME", "/data/100% mine", None),
        Difference("XDG_DATA_HOME", None, "/d"),
    ]
    assert unit.other_directories_text(differences) == (
        "the environment of the systemd unit for the daemon differs from that of this shell"
        " (HEPHAISTOS_HOME: /data/100% mine in the unit, not set in this shell;"
        " XDG_DATA_HOME: not set in the unit, /d in this shell)"
    )


def test_a_dollar_is_written_as_is() -> None:
    # systemd runs the path of ExecStart as written, and expands no `$` in Environment=.
    env = {"HEPHAISTOS_HOME": "/data/$HOME"}
    text = unit.unit_text(Path("/opt/$tools/hephaistos"), env)
    assert 'ExecStart="/opt/$tools/hephaistos" daemon run' in text.splitlines()
    assert 'Environment="HEPHAISTOS_HOME=/data/$HOME"' in text.splitlines()
    assert unit.installed_executable(text) == Path("/opt/$tools/hephaistos")
    assert unit.installation_differences(text, Path("/opt/$tools/hephaistos"), env) == []


@pytest.mark.usefixtures("repo")
def test_install_start_stop_uninstall(
    paths: Paths,
    systemd: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    def run(*args: str) -> object:
        return run_cli(monkeypatch, "daemon", *args, program=str(systemd))

    assert run("install") == 0
    out, err = capsys.readouterr()
    first = _pid(paths)
    assert out.splitlines() == [
        f"Installed {UNIT}",
        f"The daemon is running (pid {first})",
        (
            "Linger is off: the daemon starts at login and stops at logout;"
            " `hephaistos daemon install --linger` keeps it running."
        ),
    ]
    assert err == (
        "warning: the daemon will not see HEPHAISTOS_WATCHER_INTERVAL; put it in config.toml\n"
    )
    text = unit.unit_file().read_text(encoding="utf-8")
    assert f'ExecStart="{systemd}" daemon run' in text
    assert f'Environment="HEPHAISTOS_HOME={os.environ["HEPHAISTOS_HOME"]}"' in text

    assert run("status") == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[:2] == [
        "Unit       installed, enabled, active; linger off",
        f"Daemon     running, pid {first}, started now, version {running_version()}",
    ]
    assert err == ""

    assert run("install") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        f"Already installed: {UNIT}",
        f"The daemon is running (pid {first})",
    ]

    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("XDG_DATA_HOME", str(elsewhere))
    assert run("install", "--yes") == 0  # another installation, as the next test shows
    second = _pid(paths)
    assert second != first
    assert capsys.readouterr().out.splitlines()[:3] == [
        f"Updated {UNIT}:",
        f'  + Environment="XDG_DATA_HOME={elsewhere}"',
        f"Restarted the daemon (pid {second})",
    ]

    assert run("stop") == 0
    assert capsys.readouterr().out == f"Stopped the daemon (pid {second})\n"
    assert run("status") == 3
    assert "Daemon  not running; stopped now" in capsys.readouterr().out
    assert run("stop") == 0
    assert capsys.readouterr().out == "The daemon is not running\n"

    assert run("start") == 0
    third = _pid(paths)
    assert capsys.readouterr().out == f"The daemon is running (pid {third})\n"
    assert run("restart") == 0
    assert capsys.readouterr().out == f"Restarted the daemon (pid {_pid(paths)})\n"
    home = os.environ["HEPHAISTOS_HOME"]
    with monkeypatch.context() as scratch:
        scratch.setenv("HEPHAISTOS_HOME", str(tmp_path / "scratch"))
        assert run("restart") == 1
        err = capsys.readouterr().err
        assert err.startswith(
            "error: the environment of the systemd unit for the daemon differs from that of this"
            f" shell (HEPHAISTOS_HOME: {home} in the unit, {tmp_path / 'scratch'} in this shell)"
        )
        assert err.endswith("; `hephaistos daemon install` replaces the unit\n")

    assert run("uninstall") == 0
    assert capsys.readouterr().out == f"Stopped the daemon and deleted {UNIT}\n"
    assert not unit.unit_file().exists()
    assert not status.is_running(paths.state_dir)
    assert run("uninstall") == 0
    assert capsys.readouterr().out == "Not installed\n"
    assert run("start") == 1
    assert "the daemon is not installed" in capsys.readouterr().err
    assert _calls()[:3] == [
        "systemctl --user daemon-reload",
        "systemctl --user enable --now hephaistos.service",
        "systemctl --user enable --now hephaistos.service",
    ]


@pytest.mark.usefixtures("repo")
def test_a_unit_of_another_installation_is_replaced_or_removed_only_when_asked(
    paths: Paths,
    systemd: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 0
    first = _pid(paths)
    other = tmp_path / "worktree" / "hephaistos"
    other.parent.mkdir()
    other.write_bytes(systemd.read_bytes())
    other.chmod(0o755)
    capsys.readouterr()
    for command, action in (
        ("install", "replace the systemd unit and restart the daemon"),
        ("uninstall", "remove the systemd unit and stop the daemon"),
    ):
        assert run_cli(monkeypatch, "daemon", command, program=str(other)) == 1
        out, err = capsys.readouterr()
        assert out.splitlines() == [
            "The systemd unit for the daemon differs from this command:",
            "  program",
            f"    unit:          {systemd}",
            f"    this command:  {other}",
        ]
        assert err == f"error: {ASK}; add --yes to {action} without asking\n"
    with monkeypatch.context() as scratch:
        scratch.setenv("XDG_DATA_HOME", "/elsewhere")
        assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 1
        assert capsys.readouterr().out.splitlines()[1:] == [
            "  XDG_DATA_HOME",
            "    unit:          not set",
            "    this command:  /elsewhere",
        ]
    assert f'ExecStart="{systemd}" daemon run' in unit.unit_file().read_text(encoding="utf-8")
    assert _pid(paths) == first

    monkeypatch.setattr(tty, "interactive", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert run_cli(monkeypatch, "daemon", "install", program=str(other)) == 0
    assert "Replace the systemd unit and restart the daemon? [y/N]: " in capsys.readouterr().out
    assert f'ExecStart="{other}" daemon run' in unit.unit_file().read_text(encoding="utf-8")
    assert _pid(paths) != first
    assert run_cli(monkeypatch, "daemon", "uninstall", "--yes", program=str(systemd)) == 0
    assert not unit.unit_file().exists()


@pytest.mark.usefixtures("repo")
def test_the_unit_runs_hephaistos_by_the_path_it_was_run_as(
    systemd: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    link = tmp_path / "linked" / "hephaistos"  # as `uv tool` links its scripts
    link.parent.mkdir()
    link.symlink_to(systemd)
    assert run_cli(monkeypatch, "daemon", "install", program=str(link)) == 0
    assert unit.installed_executable(unit.unit_file().read_text(encoding="utf-8")) == link
    capsys.readouterr()
    assert run_cli(monkeypatch, "daemon", "install", "--yes", program="gone") == 1
    error = capsys.readouterr().err
    assert error == "error: cannot find the hephaistos executable: gone is not a file\n"


@pytest.mark.usefixtures("repo")
def test_a_relative_home_is_installed_as_absolute(
    paths: Paths, systemd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # systemd starts the Daemon in another directory, where the relative path means another one.
    monkeypatch.chdir(paths.config_dir.parent)
    monkeypatch.setenv("HEPHAISTOS_HOME", paths.config_dir.name)
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 0
    installed = unit.installed_variables(unit.unit_file().read_text(encoding="utf-8"))
    assert installed["HEPHAISTOS_HOME"] == str(paths.config_dir)


@pytest.mark.usefixtures("repo")
def test_linger(
    systemd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(monkeypatch, "daemon", "install", "--linger", program=str(systemd)) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "Linger is on: the daemon starts at boot and keeps running after logout."
    )
    assert "loginctl enable-linger" in _calls()
    assert run_cli(monkeypatch, "daemon", "uninstall", program=str(systemd)) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "Linger stays enabled for all your user services;"
        " turn it off with `loginctl disable-linger`."
    )


@pytest.mark.usefixtures("repo")
def test_a_foreign_unit_is_left_alone(
    systemd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    unit.unit_file().parent.mkdir(parents=True)
    unit.unit_file().write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 1
    assert "was not written by hephaistos; leaving it alone" in capsys.readouterr().err
    assert unit.unit_file().read_text(encoding="utf-8") == "[Service]\nExecStart=/bin/true\n"
    assert run_cli(monkeypatch, "daemon", "uninstall", "--yes", program=str(systemd)) == 1
    assert "was not written by hephaistos" in capsys.readouterr().err
    assert unit.unit_file().read_text(encoding="utf-8") == "[Service]\nExecStart=/bin/true\n"
    calls = Path(os.environ["FAKE_SYSTEMD"]) / "calls"
    assert not calls.exists() or not any(" disable" in call for call in _calls())
    run_cli(monkeypatch, "daemon", "status", program=str(systemd))
    assert "was not written by hephaistos" in capsys.readouterr().err


@pytest.mark.usefixtures("repo")
def test_without_systemd(
    systemd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_SYSTEMD_UNAVAILABLE", "1")
    for command in ("install", "uninstall", "start", "restart"):
        assert run_cli(monkeypatch, "daemon", command, program=str(systemd)) == 1
        assert capsys.readouterr().err == f"error: {unit.NOT_AVAILABLE}\n"
    assert run_cli(monkeypatch, "daemon", "status", program=str(systemd)) == 3
    assert capsys.readouterr().out.splitlines() == [
        "Unit    systemd not available",
        "Daemon  not running; never ran",
    ]


def test_a_daemon_run_by_hand(  # noqa: PLR0913, PLR0917 - fixtures
    paths: Paths,
    repo: Path,
    systemd: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spawned: Spawn,
) -> None:
    del repo
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 0
    assert run_cli(monkeypatch, "daemon", "stop", program=str(systemd)) == 0
    command = [str(systemd), "daemon", "run"]
    by_hand = spawned(command, stderr=subprocess.PIPE, encoding="utf-8")
    assert by_hand.stderr is not None
    by_hand.stderr.readline()  # "Running: …", once it holds the lock
    capsys.readouterr()
    assert run_cli(monkeypatch, "daemon", "start", program=str(systemd)) == 1
    assert capsys.readouterr().err == (
        f"error: a daemon is already running (pid {by_hand.pid}), not under systemd;"
        " stop it first with `hephaistos daemon stop`\n"
    )
    assert run_cli(monkeypatch, "daemon", "status", program=str(systemd)) == 0
    assert f"Daemon     running (not under systemd), pid {by_hand.pid}" in capsys.readouterr().out
    assert run_cli(monkeypatch, "daemon", "stop", program=str(systemd)) == 0
    assert capsys.readouterr().out == f"Stopped the daemon (pid {by_hand.pid})\n"
    assert by_hand.wait(timeout=10) == 0
    assert not status.is_running(paths.state_dir)


@pytest.mark.usefixtures("repo")
def test_another_daemon_beside_the_units_is_not_under_systemd(  # noqa: PLR0913, PLR0917 - fixtures
    paths: Paths,
    systemd: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spawned: Spawn,
) -> None:
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 0
    other = {**os.environ, "HEPHAISTOS_HOME": str(tmp_path / "scratch")}
    setup = [str(systemd), "setup", "--name", "scratch", "--no-daemon", "--no-desktop"]
    subprocess.run(setup, env=other, check=True, capture_output=True)
    command = [str(systemd), "daemon", "run"]
    by_hand = spawned(command, env=other, stderr=subprocess.PIPE, encoding="utf-8")
    assert by_hand.stderr is not None
    by_hand.stderr.readline()  # "Running: …", once it holds the lock
    capsys.readouterr()
    assert run_cli(monkeypatch, "daemon", "status", program=str(systemd)) == 0
    assert f"Daemon     running, pid {_pid(paths)}," in capsys.readouterr().out
    monkeypatch.setenv("HEPHAISTOS_HOME", other["HEPHAISTOS_HOME"])
    assert run_cli(monkeypatch, "daemon", "status", program=str(systemd)) == 0
    shown = capsys.readouterr().out
    assert f"Daemon     running (not under systemd), pid {by_hand.pid}," in shown
    by_hand.terminate()
    by_hand.wait(timeout=10)


@pytest.mark.usefixtures("repo")
def test_status_warns_about_its_unit(
    systemd: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_cli(monkeypatch, "daemon", "install", program=str(systemd)) == 0
    assert run_cli(monkeypatch, "daemon", "stop", program=str(systemd)) == 0
    text = unit.unit_file().read_text(encoding="utf-8").replace(str(systemd), "/gone/hephaistos")
    unit.unit_file().write_text(text, encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    capsys.readouterr()
    assert run_cli(monkeypatch, "daemon", "status", program=str(systemd)) == 3
    assert capsys.readouterr().err.splitlines() == [
        (
            "warning: unit: it runs /gone/hephaistos, which no longer exists;"
            " `hephaistos daemon install`"
        ),
        (
            "warning: unit: its environment differs from that of this shell"
            f" (XDG_STATE_HOME: not set in the unit, {tmp_path / 's'} in this shell);"
            " `hephaistos daemon install`"
        ),
    ]


def test_output_of_systemctl_that_is_not_utf8_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # E.g. messages in the encoding of another locale: read, or a SystemdError, never a crash.
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  --version) printf 'systemd 255 (\\377)\\n' ;;\n"
        "  '--user show-environment') printf 'LANG=C\\nNAME=\\377\\nTAB=$\\047a\\\\tb\\047\\n' ;;\n"
        "  *) printf 'Failed \\377\\n' >&2; exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert unit.version() == "systemd 255 (\udcff)"
    # As systemctl writes a value with special characters: `TAB=$'a\tb'`
    assert unit.user_environment() == {"LANG": "C", "NAME": "\udcff", "TAB": "a\tb"}
    with pytest.raises(unit.SystemdError) as failed:
        unit.unit_state()
    assert str(failed.value).endswith("failed: Failed \udcff")


def test_status_shows_a_daemon_that_ended_without_stopping(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_SYSTEMD", "/nonexistent")
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl at all
    paths.state_dir.mkdir(parents=True)
    status.write(paths.state_dir, status.Status(41233, "0.1.0", datetime.now(UTC)))
    assert run_cli(monkeypatch, "daemon", "status") == 3
    assert capsys.readouterr().out.splitlines() == [
        "Unit    systemd not available",
        "Daemon  not running; did not shut down cleanly, last seen now",
    ]


def test_status_of_a_pass_with_problems(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl at all
    now = datetime.now(UTC)
    problems = ("terminals not observed: tmux is gone",)
    done = status.PassStatus(now - timedelta(seconds=5), 0.4, None, "watcher", problems)
    paths.state_dir.mkdir(parents=True)
    found = status.Status(os.getpid(), "0.1.0", now, parts=("watcher",), watcher=done)
    status.write(paths.state_dir, found)
    with status.held_lock(paths.state_dir):
        assert run_cli(monkeypatch, "daemon", "status") == 0
    assert capsys.readouterr().out.splitlines()[2] == (
        "Last pass  now (0.4 s), by the watcher; terminals not observed: tmux is gone"
    )


@pytest.mark.parametrize(
    ("ago", "error", "trigger", "lines"),
    [
        (
            5,
            None,
            "watcher",
            ["Last pass  now (0.4 s), by the watcher", "Watcher    every 60 s; next pass in 55 s"],
        ),
        (
            5,
            "the worker died",
            "api",
            [
                "Last pass  now (0.4 s), by API request; failed: the worker died",
                "Watcher    every 60 s; next pass in 55 s",
            ],
        ),
        (
            600,
            None,
            "api",
            [
                "Last pass  10m ago (0.4 s), by API request",
                "Watcher    every 60 s; stalled: last pass 10m ago",
            ],
        ),
    ],
)
def test_status_of_the_watcher(  # noqa: PLR0913 - fixtures, then the case
    paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    ago: int,
    error: str | None,
    trigger: status.Trigger,
    lines: list[str],
) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl at all
    now = datetime.now(UTC)
    done = status.PassStatus(now - timedelta(seconds=ago), 0.4, error, trigger)
    paths.state_dir.mkdir(parents=True)
    found = status.Status(os.getpid(), "0.1.0", now, parts=("watcher",), watcher=done)
    status.write(paths.state_dir, found)
    with status.held_lock(paths.state_dir):
        assert run_cli(monkeypatch, "daemon", "status") == 0
    assert capsys.readouterr().out.splitlines()[2:] == lines
