import dataclasses
import os
import re
import subprocess
import sys
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

from hephaistos.core import config
from hephaistos.core.config import DEFAULTS, ConfigError, LogLevel, TimeFormat, load
from support import Spawn


def test_defaults_file_sets_every_setting() -> None:
    def keys(table: dict[str, object], prefix: str = "") -> list[str]:
        found: list[str] = []
        for name, value in table.items():
            if isinstance(value, dict):
                found += keys(value, f"{prefix}{name}.")  # pyright: ignore[reportUnknownArgumentType]
            else:
                found.append(prefix + name)
        return found

    shipped = tomllib.loads(
        files("hephaistos.core").joinpath("defaults.toml").read_text(encoding="utf-8")
    )
    assert sorted(keys(shipped)) == sorted(config.KEYS)


def test_defaults_file_describes_every_setting() -> None:
    assert sorted(config.DESCRIPTIONS) == sorted(config.KEYS)
    assert all(config.DESCRIPTIONS.values())
    assert config.DESCRIPTIONS["git.timeout"].startswith("Seconds one git command may take;")


def test_settings_have_types() -> None:
    found = {key: config.setting_type(key) for key in config.KEYS}
    assert set(found.values()) <= {"bool", "int", "float", "text"}
    assert (found["git.timeout"], found["scan.depth"]) == ("float", "int")
    assert (found["server.enabled"], found["time_format"]) == ("bool", "text")


def test_descriptions_are_the_comments_right_above_a_key() -> None:
    text = """# About the file.

# Above a section.
[one]
# About the section.

# What two is,
# in two lines.
two = 2
three = 3
"""
    assert config.descriptions(text) == {"one.two": "What two is, in two lines.", "one.three": ""}


def test_no_files_give_defaults(tmp_path: Path) -> None:
    loaded = load(tmp_path, "laptop", {})
    assert loaded.settings == DEFAULTS
    assert set(loaded.sources.values()) == {config.DEFAULT}
    assert DEFAULTS.time_format is TimeFormat.AUTO
    assert DEFAULTS.git.timeout == 30.0


def test_layers_override_key_by_key(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'time_format = "short"\n[git]\ntimeout = 60\n[log]\nlevel = "debug"\n', encoding="utf-8"
    )
    (tmp_path / "config.login1.toml").write_text(
        'time_format = "full"\n[git]\ntimeout = 90\n', encoding="utf-8"
    )
    (tmp_path / "config.login1.hpc.example.org.toml").write_text(
        "[git]\ntimeout = 120.5\n", encoding="utf-8"
    )
    (tmp_path / "config.login2.toml").write_text("[git]\ntimeout = 1\n", encoding="utf-8")
    env = {"HEPHAISTOS_LOG_LEVEL": "warning", "HEPHAISTOS_SCAN_DEPTH": ""}

    loaded = load(tmp_path, "login1.hpc.example.org", env)
    assert loaded.settings.time_format is TimeFormat.FULL
    assert loaded.settings.git.timeout == 120.5
    assert loaded.settings.log.level is LogLevel.WARNING
    assert loaded.settings.log.retention_days == 30
    assert loaded.settings.scan.depth == 3  # an empty variable is as if unset
    assert loaded.sources == {
        "time_format": str(tmp_path / "config.login1.toml"),
        "machine.chassis": config.DEFAULT,
        "log.level": "HEPHAISTOS_LOG_LEVEL",
        "log.retention_days": config.DEFAULT,
        "git.timeout": str(tmp_path / "config.login1.hpc.example.org.toml"),
        "git.write_commit_graph": config.DEFAULT,
        "observe.workers": config.DEFAULT,
        "scan.depth": config.DEFAULT,
        "files.max_entries": config.DEFAULT,
        "files.max_paths": config.DEFAULT,
        "files.search_seconds": config.DEFAULT,
        "watcher.interval": config.DEFAULT,
        "server.enabled": config.DEFAULT,
        "server.port": config.DEFAULT,
        "terminals.history_limit": config.DEFAULT,
        "terminals.forget_after_days": config.DEFAULT,
        "terminals.kill_after_seconds": config.DEFAULT,
        "terminals.tmux.path": config.DEFAULT,
        "terminals.tmux.socket": config.DEFAULT,
        "gui.theme": config.DEFAULT,
        "gui.keep_empty_groups": config.DEFAULT,
        "gui.text.size": config.DEFAULT,
        "gui.text.font": config.DEFAULT,
        "gui.code.size": config.DEFAULT,
        "gui.code.font": config.DEFAULT,
        "gui.code.theme_light": config.DEFAULT,
        "gui.code.theme_dark": config.DEFAULT,
        **{key: config.DEFAULT for key in config.KEYS if key.startswith("gui.terminal.")},
        "gui.diff.max_bytes": config.DEFAULT,
        "gui.diff.context": config.DEFAULT,
        "gui.diff.large_lines": config.DEFAULT,
        "gui.diff.max_files": config.DEFAULT,
    }
    assert load(tmp_path, "login1", {}).settings.git.timeout == 90.0
    assert load(tmp_path, "laptop", {}).settings.git.timeout == 60.0


def test_files_for() -> None:
    names = [path.name for path in config.files_for(Path(), "login1.hpc.example.org")]
    assert names == ["config.toml", "config.login1.toml", "config.login1.hpc.example.org.toml"]
    assert [path.name for path in config.files_for(Path(), "laptop")] == [
        "config.toml",
        "config.laptop.toml",
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('time_fromat = "short"\n', r"unknown setting time_fromat \(did you mean time_format\?\)"),
        ("[git]\ntimout = 3\n", r"unknown setting git.timout \(did you mean git.timeout\?\)"),
        ("[machines.laptop]\n", r"unknown setting machines \(did you mean machine\?\)"),
        ('[machine]\nchassis = "pc"\n', "machine.chassis must be one of auto, desktop, laptop"),
        (
            'time_format = "long"\n',
            'time_format must be one of auto, relative, recent, short, full, not "long"',
        ),
        ('time_format = ["auto"]\n', r'time_format must be one of .*, not \["auto"\]'),
        ("[machine]\nchassis = {a = 1}\n", r'machine.chassis must be one of .*, not \{"a": 1\}'),
        ('[git]\ntimeout = "1m"\n', 'git.timeout must be a number, not "1m"'),
        ("[git]\ntimeout = 0\n", "git.timeout must be more than 0, not 0.0"),
        ("[git]\ntimeout = inf\n", "git.timeout must be a finite number, not inf"),
        ("[git]\ntimeout = 1e1000\n", "git.timeout must be a finite number, not inf"),
        ("[terminals]\nkill_after_seconds = nan\n", "must be a finite number, not nan"),
        ("[observe]\nworkers = 0\n", "observe.workers must be at least 1, not 0"),
        ("[observe]\nworkers = 2.5\n", "observe.workers must be an integer, not 2.5"),
        ("[scan]\ndepth = true\n", "scan.depth must be an integer, not true"),
        ("[server]\nenabled = 1\n", "server.enabled must be true or false, not 1"),
        ("[watcher]\ninterval = 0.5\n", "watcher.interval must be 0 or at least 1, not 0.5"),
        ("[watcher]\ninterval = -1\n", "watcher.interval must be 0 or at least 1, not -1"),
        ("[server]\nport = 70000\n", "server.port must be at most 65535, not 70000"),
        ('git = "fast"\n', r"git must be a section \[git\]"),
        ("[gui]\ndiff = 3\n", r"gui.diff must be a section \[gui.diff\]"),
        ("[gui.diff]\nmax_file = 3\n", r"unknown setting gui.diff.max_file \(did you mean"),
        ("[gui.code]\ntheme_dark = 3\n", "gui.code.theme_dark must be text, not 3"),
        ('[gui.code]\ntheme_dark = ""\n', 'gui.code.theme_dark must be text, not ""'),
        ("time_format = \n", "cannot read"),
        ("[gui.terminal]\nsize = 5\n", "gui.terminal.size must be 0 or at least 6, not 5"),
        ("[gui.terminal]\nsize = 73\n", "gui.terminal.size must be at most 72, not 73"),
        ("[gui.terminal]\nfont_weight = 0\n", "font_weight must be at least 1, not 0"),
        ("[gui.terminal]\nfont_weight_bold = 1001\n", "must be at most 1000, not 1001"),
        ('[gui.terminal]\nfont_weight = "bold"\n', 'must be an integer, not "bold"'),
        ("[gui.terminal]\nline_height = 0.9\n", "line_height must be at least 1, not 0.9"),
        ("[gui.terminal]\nletter_spacing = -1\n", "letter_spacing must be at least 0, not -1"),
        ("[gui.terminal]\nletter_spacing = 0.5\n", "letter_spacing must be an integer, not 0.5"),
        ('[gui.terminal]\ncursor = "beam"\n', "cursor must be one of block, bar, underline"),
        ("[gui.terminal]\nminimum_contrast = 0\n", "minimum_contrast must be at least 1, not 0"),
        ("[gui.terminal]\nminimum_contrast = 22\n", "minimum_contrast must be at most 21"),
        (
            '[gui.terminal]\nforeground_dark = "#fff"\n',
            'foreground_dark must be auto or a colour #rrggbb, not "#fff"',
        ),
        ('[gui.terminal]\nselection_light = "grey"\n', "selection_light must be auto or a"),
        ('[gui.terminal]\nbackground_light = " #ffffff"\n', "background_light must be auto"),
        (
            '[gui.terminal]\npalette_light = "auto"\n',
            'palette_light must be 16 colours #rrggbb separated by spaces, not "auto"',
        ),
        (
            f'[gui.terminal]\npalette_dark = "{" ".join(["#000000"] * 15)}"\n',
            "palette_dark must be auto or 16 colours #rrggbb separated by spaces",
        ),
        (
            f'[gui.terminal]\npalette_dark = "{",".join(["#000000"] * 16)}"\n',
            "palette_dark must be auto or 16 colours",
        ),
    ],
)
def test_invalid_files(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "config.laptop.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message) as info:
        load(tmp_path, "laptop", {})
    assert str(path) in str(info.value)


LOADING = """
import sys
from pathlib import Path
from hephaistos.core import config
print(ascii(config.load(Path(sys.argv[1]), "laptop", {}).settings.gui.text.font))
"""


def test_files_are_read_as_utf_8_whatever_the_locale(tmp_path: Path, spawned: Spawn) -> None:
    (tmp_path / "config.toml").write_text('[gui.text]\nfont = "Caf\u00e9 Sans"\n', encoding="utf-8")
    # The locale C with UTF-8 mode off, where Python reads text as ASCII by default.
    ascii_locale = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    loading = spawned(
        [sys.executable, "-c", LOADING, str(tmp_path)],
        env=os.environ | ascii_locale,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    output, errors = loading.communicate(timeout=60)
    assert (loading.returncode, output, errors) == (0, "'Caf\\xe9 Sans'\n", "")


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("HEPHAISTOS_GIT_TIMEOUT", "1m", 'HEPHAISTOS_GIT_TIMEOUT: must be a number, not "1m"'),
        (
            "HEPHAISTOS_GIT_TIMEOUT",
            "inf",
            "HEPHAISTOS_GIT_TIMEOUT: must be a finite number, not inf",
        ),
        ("HEPHAISTOS_SCAN_DEPTH", "-1", "HEPHAISTOS_SCAN_DEPTH: must be at least 0, not -1"),
        ("HEPHAISTOS_LOG_LEVEL", "loud", "HEPHAISTOS_LOG_LEVEL: must be one of debug, info"),
        (
            "HEPHAISTOS_SERVER_ENABLED",
            "no",
            'HEPHAISTOS_SERVER_ENABLED: must be true or false, not "no"',
        ),
    ],
)
def test_invalid_variables(tmp_path: Path, variable: str, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=f"^{message}"):
        load(tmp_path, "laptop", {variable: value})


def test_variables_are_converted(tmp_path: Path) -> None:
    env = {"HEPHAISTOS_GIT_TIMEOUT": "5", "HEPHAISTOS_OBSERVE_WORKERS": "2"}
    settings = load(tmp_path, "laptop", env).settings
    assert (settings.git.timeout, settings.observe.workers) == (5.0, 2)
    assert config.variable("log.retention_days") == "HEPHAISTOS_LOG_RETENTION_DAYS"


def test_sections_within_sections(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[gui.code]\ntheme_dark = "dark-plus"\n[gui.diff]\nmax_files = 5\n', encoding="utf-8"
    )
    env = {"HEPHAISTOS_GUI_DIFF_LARGE_LINES": "10"}
    gui = load(tmp_path, "laptop", env).settings.gui
    assert (gui.code.theme_dark, gui.diff.max_files, gui.diff.large_lines) == ("dark-plus", 5, 10)
    assert config.setting_type("gui.code.theme_dark") == "text"
    assert config.value_of(DEFAULTS, "gui.diff.max_bytes") == 5_000_000


@pytest.mark.parametrize(
    ("text", "value"), [("true", True), ("1", True), ("FALSE", False), ("0", False)]
)
def test_boolean_variables(tmp_path: Path, text: str, value: bool) -> None:  # noqa: FBT001
    settings = load(tmp_path, "laptop", {"HEPHAISTOS_SERVER_ENABLED": text}).settings
    assert settings.server.enabled is value


def test_boolean_in_file(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[server]\nenabled = false\n", encoding="utf-8")
    loaded = load(tmp_path, "laptop", {})
    assert loaded.settings.server.enabled is False
    assert config.setting_text(loaded.values["server.enabled"]) == "false"


def test_terminal_look(tmp_path: Path) -> None:
    palette = " ".join(f"#{n:02x}{n:02x}{n:02X}" for n in range(16))
    (tmp_path / "config.toml").write_text(
        f'[gui.terminal]\nsize = 15\nfont = "Iosevka"\npalette_dark = "{palette}"\n'
        'background_dark = "#1E1E1E"\nline_height = 1\ncursor = "bar"\n',
        encoding="utf-8",
    )
    env = {"HEPHAISTOS_GUI_TERMINAL_MINIMUM_CONTRAST": "4.5"}
    look = load(tmp_path, "laptop", env).settings.gui.terminal
    assert (look.size, look.font, look.palette_dark) == (15, "Iosevka", palette)
    assert (look.background_dark, look.background_light) == ("#1E1E1E", "auto")
    assert (look.line_height, look.cursor, look.minimum_contrast) == (1.0, "bar", 4.5)
    # As the code and the GUI, until set; the palette of GNOME Terminal in both themes.
    assert (DEFAULTS.gui.terminal.size, DEFAULTS.gui.terminal.font) == (0, "auto")
    assert DEFAULTS.gui.terminal.palette_light.split()[:2] == ["#171421", "#c01c28"]
    assert len(DEFAULTS.gui.terminal.palette_light.split()) == config.PALETTE_COLOURS
    assert DEFAULTS.gui.terminal.palette_dark == "auto"
    assert DEFAULTS.gui.terminal.cursor_blink is False  # a cursor that stays
    assert config.setting_type("gui.terminal.cursor") == "text"


PALETTE = " ".join(f"#{n:02x}{n:02x}{n:02x}" for n in range(16))
PALETTE_LIGHT = "HEPHAISTOS_GUI_TERMINAL_PALETTE_LIGHT"
PALETTE_DARK = "HEPHAISTOS_GUI_TERMINAL_PALETTE_DARK"


def test_palette_variable(tmp_path: Path) -> None:
    look = load(tmp_path, "laptop", {PALETTE_LIGHT: PALETTE}).settings.gui.terminal
    assert look.palette_light == PALETTE


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        (
            PALETTE_LIGHT,
            "#000000",
            'must be 16 colours #rrggbb separated by spaces, not "#000000"',
        ),
        (PALETTE_LIGHT, f"{PALETTE} #ffffff", "must be 16 colours"),  # 17
        (PALETTE_LIGHT, PALETTE.replace(" ", "\t", 1), "must be 16 colours"),
        (PALETTE_LIGHT, f"{PALETTE} ", "must be 16 colours"),
        (
            PALETTE_DARK,
            "AUTO",
            'must be auto or 16 colours #rrggbb separated by spaces, not "AUTO"',
        ),
    ],
)
def test_invalid_palette_variables(tmp_path: Path, variable: str, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=f"^{variable}: {re.escape(message)}"):
        load(tmp_path, "laptop", {variable: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("font_weight", 1),
        ("font_weight", 1000),
        ("font_weight_bold", 1),
        ("font_weight_bold", 1000),
        ("minimum_contrast", 21),
        ("size", 0),
        ("size", 6),
        ("size", 72),
    ],
)
def test_terminal_look_limits(tmp_path: Path, name: str, value: int) -> None:
    (tmp_path / "config.toml").write_text(f"[gui.terminal]\n{name} = {value}\n", encoding="utf-8")
    assert getattr(load(tmp_path, "laptop", {}).settings.gui.terminal, name) == value


def test_zero_turns_off(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[watcher]\ninterval = 0\n", encoding="utf-8")
    assert load(tmp_path, "laptop", {}).settings.watcher.interval == 0


def test_activate() -> None:
    assert config.settings() is DEFAULTS
    chosen = dataclasses.replace(DEFAULTS, scan=config.Scan(depth=1))
    config.activate(chosen)
    assert config.settings() is chosen


def test_log_level_numbers() -> None:
    assert [level.number for level in LogLevel] == [10, 20, 30, 40, 50]


def test_layers_keep_what_is_broken_apart(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[git]\ntimeout = 60\n", encoding="utf-8")
    (tmp_path / "config.laptop.toml").write_text("[git]\ntimeout = 0\n", encoding="utf-8")
    env = {"HEPHAISTOS_SCAN_DEPTH": "5", "HEPHAISTOS_OBSERVE_WORKERS": "none"}
    found = config.layers(tmp_path, "laptop", env)
    assert [(Path(layer.source).name, layer.exists) for layer in found] == [
        ("config.toml", True),
        ("config.laptop.toml", True),
        ("HEPHAISTOS_OBSERVE_WORKERS", True),
        ("HEPHAISTOS_SCAN_DEPTH", True),
    ]
    assert [layer.error is None for layer in found] == [True, False, False, True]
    merged = config.merged(found)
    assert (merged.settings.git.timeout, merged.settings.scan.depth) == (60.0, 5)
    assert merged.values["observe.workers"] == 8
    with pytest.raises(ConfigError, match=r"git\.timeout must be more than 0"):
        load(tmp_path, "laptop", env)

    assert not config.layers(tmp_path, "desktop", {})[1].exists


def test_other_hosts_files(tmp_path: Path) -> None:
    for name in ("config.toml", "config.login1.toml", "config.login2.toml", "notes.toml"):
        (tmp_path / name).write_text("", encoding="utf-8")
    other = config.other_hosts_files(tmp_path, "login1.hpc.example.org")
    assert [path.name for path in other] == ["config.login2.toml"]


def test_unknown_variables() -> None:
    env = {
        "HEPHAISTOS_HOME": "/x",
        "HEPHAISTOS_TERMINAL": "0199e000-0000-7000-8000-00000000aaaa",  # in a Terminal
        # Where the Desktop runs `hephaistos`, e.g. for a link; the label from a worktree GUI.
        "HEPHAISTOS_EXECUTABLE": "/home/me/.local/bin/hephaistos",
        "HEPHAISTOS_DESKTOP_USER_DATA_DIR": "/home/me/.local/share/hephaistos/desktop",
        "HEPHAISTOS_TOKEN_FILE": "/home/me/.local/share/hephaistos/server.token",
        "HEPHAISTOS_DESKTOP_LABEL": "terminals",
        "HEPHAISTOS_GIT_TIMEOUT": "3",
        "HEPHAISTOS_GIT_TIMOUT": "3",
        "HEPHAISTOS_COLOUR": "1",
        "PATH": "/bin",
    }
    assert config.unknown_variables(env) == {
        "HEPHAISTOS_COLOUR": None,
        "HEPHAISTOS_GIT_TIMOUT": "HEPHAISTOS_GIT_TIMEOUT",
    }
