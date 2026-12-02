import json
import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hephaistos.cli.main import app
from hephaistos.core import config
from hephaistos.core.utils.paths import Paths, short_path

runner = CliRunner()

HOST = "login1.hpc.example.org"


@pytest.fixture
def directory(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The config directory, on a host with a long name."""
    monkeypatch.setattr(socket, "gethostname", lambda: HOST)
    paths.config_dir.mkdir(parents=True)
    return paths.config_dir


# That of GNOME Terminal, the default of gui.terminal.palette_light.
GNOME_PALETTE = (
    "#171421 #c01c28 #26a269 #a2734c #12488b #a347ba #2aa1b3 #d0cfcc "
    "#5e5c64 #f66151 #33da7a #e9ad0c #2a7bde #c061cb #33c7de #ffffff"
)


OTHER_HOSTNAME = "another hostname (not used here)"


def test_show(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "config.toml").write_text(
        'time_format = "short"\n[git]\ntimeout = 60\n', encoding="utf-8"
    )
    (directory / f"config.{HOST}.toml").write_text("[scan]\ndepth = 5\n", encoding="utf-8")
    (directory / "config.login2.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("HEPHAISTOS_OBSERVE_WORKERS", "4")
    monkeypatch.setenv("HEPHAISTOS_GIT_TIMOUT", "3")

    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 0, result.output
    rows = [
        ("time_format", "short", "config.toml"),
        ("machine.chassis", "auto", "default"),
        ("log.level", "info", "default"),
        ("log.retention_days", "30", "default"),
        ("git.timeout", "60.0", "config.toml"),
        ("git.write_commit_graph", "true", "default"),
        ("observe.workers", "4", "HEPHAISTOS_OBSERVE_WORKERS"),
        ("scan.depth", "5", f"config.{HOST}.toml"),
        ("files.max_entries", "5000", "default"),
        ("files.max_paths", "200000", "default"),
        ("files.search_seconds", "10.0", "default"),
        ("watcher.interval", "60.0", "default"),
        ("server.enabled", "true", "default"),
        ("server.port", "8264", "default"),
        ("terminals.history_limit", "10000", "default"),
        ("terminals.forget_after_days", "30", "default"),
        ("terminals.kill_after_seconds", "5.0", "default"),
        ("terminals.tmux.path", "tmux", "default"),
        ("terminals.tmux.socket", "auto", "default"),
        ("gui.theme", "system", "default"),
        ("gui.keep_empty_groups", "false", "default"),
        ("gui.text.size", "13", "default"),
        ("gui.text.font", "system-ui, sans-serif", "default"),
        ("gui.code.size", "13", "default"),
        ("gui.code.font", 'ui-monospace, "DejaVu Sans Mono", monospace', "default"),
        ("gui.code.theme_light", "github-light", "default"),
        ("gui.code.theme_dark", "github-dark", "default"),
        ("gui.terminal.size", "0", "default"),
        ("gui.terminal.font", "auto", "default"),
        ("gui.terminal.font_weight", "400", "default"),
        ("gui.terminal.font_weight_bold", "700", "default"),
        ("gui.terminal.line_height", "1.0", "default"),
        ("gui.terminal.letter_spacing", "0", "default"),
        ("gui.terminal.cursor", "block", "default"),
        ("gui.terminal.cursor_blink", "false", "default"),
        ("gui.terminal.palette_light", GNOME_PALETTE, "default"),
        ("gui.terminal.palette_dark", "auto", "default"),
        ("gui.terminal.foreground_light", "auto", "default"),
        ("gui.terminal.foreground_dark", "auto", "default"),
        ("gui.terminal.background_light", "auto", "default"),
        ("gui.terminal.background_dark", "auto", "default"),
        ("gui.terminal.cursor_colour_light", "auto", "default"),
        ("gui.terminal.cursor_colour_dark", "auto", "default"),
        ("gui.terminal.selection_light", "auto", "default"),
        ("gui.terminal.selection_dark", "auto", "default"),
        ("gui.terminal.bold_is_bright", "false", "default"),
        ("gui.terminal.minimum_contrast", "1.0", "default"),
        ("gui.diff.max_bytes", "5000000", "default"),
        ("gui.diff.context", "3", "default"),
        ("gui.diff.large_lines", "2000", "default"),
        ("gui.diff.max_files", "1000", "default"),
    ]
    keys = max(len(key) for key, _, _ in rows)
    width = max(len(source) for _, _, source in rows)
    # The source before the value, so that only a long value, e.g. a palette, runs long.
    assert result.stdout.splitlines()[: len(rows) + 2] == [
        *(f"{key:<{keys}}  {source:<{width}}  {value}" for key, value, source in rows),
        "",
        f"Hostname: {HOST}",
    ]
    width = len(short_path(directory / f"config.{HOST}.toml"))
    assert result.stdout.splitlines()[len(rows) + 2 :] == [
        f"{short_path(directory / name):<{width}}  {state}".rstrip()
        for name, state in [
            ("config.toml", "read"),
            ("config.login1.toml", "not found"),
            (f"config.{HOST}.toml", "read"),
        ]
    ] + [
        f"{'HEPHAISTOS_OBSERVE_WORKERS':<{width}}  read",
        f"{short_path(directory / 'config.login2.toml'):<{width}}  {OTHER_HOSTNAME}",
        f"{'HEPHAISTOS_GIT_TIMOUT':<{width}}  unknown (did you mean HEPHAISTOS_GIT_TIMEOUT?)",
    ]
    assert result.stderr == ""


@pytest.mark.usefixtures("directory")
def test_show_a_section_or_one_setting() -> None:
    lines = runner.invoke(app, ["config", "show", "git"]).stdout.splitlines()
    assert lines[:4] == [
        "git.timeout             default  30.0",
        "git.write_commit_graph  default  true",
        "",
        f"Hostname: {HOST}",
    ]
    assert runner.invoke(app, ["config", "show", "git.timeout"]).stdout == "30.0\n"
    assert runner.invoke(app, ["config", "show", "time_format"]).stdout == "auto\n"
    nested = runner.invoke(app, ["config", "show", "gui"]).stdout.splitlines()
    keys = [key for key in config.KEYS if key.startswith("gui.")]
    assert [line.split()[0] for line in nested[: len(keys)]] == keys
    assert runner.invoke(app, ["config", "show", "gui.diff.max_files"]).stdout == "1000\n"


@pytest.mark.usefixtures("directory")
def test_show_an_unknown_setting() -> None:
    result = runner.invoke(app, ["config", "show", "git.timout"])
    assert result.exit_code == 2
    assert "unknown setting git.timout" in result.output
    assert "git.timeout?)" in result.output  # after "did you mean", wrapped


def test_show_leaves_out_what_is_broken(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "config.toml").write_text("[git]\ntimeout = 60\n", encoding="utf-8")
    broken = directory / "config.login1.toml"
    broken.write_text('[git]\ntimeout = "1m"\n[scan]\ndepth = 5\n', encoding="utf-8")
    monkeypatch.setenv("HEPHAISTOS_SCAN_DEPTH", "deep")

    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 1
    lines = result.stdout.splitlines()
    assert ["git.timeout", "config.toml", "60.0"] in [line.split() for line in lines]
    assert ["scan.depth", "default", "3"] in [line.split() for line in lines]
    assert any(line.split() == [short_path(broken), "broken"] for line in lines)
    assert any(line.split() == ["HEPHAISTOS_SCAN_DEPTH", "broken"] for line in lines)
    assert result.stderr.splitlines() == [
        f'error: {broken}: git.timeout must be a number, not "1m"',
        'error: HEPHAISTOS_SCAN_DEPTH: must be an integer, not "deep"',
    ]

    one = runner.invoke(app, ["config", "show", "git.timeout"])
    assert (one.exit_code, one.stdout) == (1, "60.0\n")


def test_defaults() -> None:
    result = runner.invoke(app, ["config", "defaults"])
    assert result.exit_code == 0
    assert result.stdout == config.DEFAULTS_TEXT
    assert 'time_format = "auto"' in result.stdout


def test_show_as_json(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (directory / "config.toml").write_text("[git]\ntimeout = 60\n", encoding="utf-8")
    (directory / "config.login2.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("HEPHAISTOS_SCAN_DEPTH", "nope")
    monkeypatch.setenv("HEPHAISTOS_GIT_TIMOUT", "3")
    result = runner.invoke(app, ["config", "show", "--json"])
    assert result.exit_code == 1  # broken, as without --json
    shown = json.loads(result.stdout)
    assert shown["host"] == HOST
    settings = {setting["key"]: setting for setting in shown["settings"]}
    assert list(settings) == list(config.KEYS)
    assert settings["git.timeout"] == {
        "key": "git.timeout",
        "description": config.DESCRIPTIONS["git.timeout"],
        "type": "float",
        "value": 60.0,
        "source": str(directory / "config.toml"),
        "applied": 30.0,  # this process runs on the defaults
    }
    assert settings["time_format"]["value"] == "auto"
    assert settings["server.enabled"]["value"] is True
    assert [(source["kind"], source["state"]) for source in shown["sources"]] == [
        ("file", "read"),
        ("file", "not found"),
        ("file", "not found"),
        ("variable", "broken"),
    ]
    assert shown["sources"][-1]["error"].startswith("HEPHAISTOS_SCAN_DEPTH: must be an integer")
    assert shown["other_hosts"] == [str(directory / "config.login2.toml")]
    assert shown["unknown_variables"] == [
        {"name": "HEPHAISTOS_GIT_TIMOUT", "closest": "HEPHAISTOS_GIT_TIMEOUT"}
    ]

    one = runner.invoke(app, ["config", "show", "git", "--json"])
    assert one.exit_code == 2
    assert "--json shows all settings; leave out KEY" in one.output
