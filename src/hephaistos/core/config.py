"""Settings: the shipped defaults, overridden by the config files and environment of the user.

Layers, each overriding the ones before it key by key: `defaults.toml` (shipped; it documents
every setting), `config.toml` (every Machine reading it, e.g. sharing a home directory),
`config.<hostname>.toml` (first part of the hostname, then all of it), and environment variables
`HEPHAISTOS_<SECTION>_<KEY>`. Command-line options override them all.

Each process loads its settings once and activates them; the Core reads them where it uses them.
"""

import difflib
import json
import logging
import math
import os
import re
import socket
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal, cast, get_args, get_origin, get_type_hints

from hephaistos.core.terminals.keeper import TERMINAL_VARIABLE
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import DESKTOP_VARIABLES, HOME_VARIABLE
from hephaistos.core.utils.text import escaped, is_utf8


class TimeFormat(StrEnum):
    """How times are shown: `3m`, `14:03`, `2026-10-05 14:03:21`, or as suits the view.

    `recent` is relative for the last 30 days, then the day.
    """

    AUTO = "auto"
    RELATIVE = "relative"
    RECENT = "recent"
    SHORT = "short"
    FULL = "full"


class LogLevel(StrEnum):
    """The lowest level of records written to the log."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"

    @property
    def number(self) -> int:
        """The level as `logging` numbers it."""
        return logging.getLevelNamesMapping()[self.upper()]


class Theme(StrEnum):
    """Whether the GUI is light or dark: as the system is, or always one."""

    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"


class CursorShape(StrEnum):
    """The shape of the cursor of a Terminal View, as xterm.js names it."""

    BLOCK = "block"
    BAR = "bar"
    UNDERLINE = "underline"


class ChassisSetting(StrEnum):
    """What kind of computer this is: the chassis types of systemd, or `auto` to ask systemd."""

    AUTO = "auto"
    DESKTOP = "desktop"
    LAPTOP = "laptop"
    CONVERTIBLE = "convertible"
    SERVER = "server"
    TABLET = "tablet"
    HANDSET = "handset"
    WATCH = "watch"
    EMBEDDED = "embedded"
    VM = "vm"
    CONTAINER = "container"


@dataclass(frozen=True)
class AtLeast:
    """A limit of a setting: at least this, or 0 if `or_zero`, for another behaviour, e.g. off."""

    value: float
    or_zero: bool = False


@dataclass(frozen=True)
class AtMost:
    """A limit of a setting: at most this."""

    value: float


@dataclass(frozen=True)
class Above:
    """A limit of a setting: more than this."""

    value: float


@dataclass(frozen=True)
class Matches:
    """A limit of a text setting: all of it matches `pattern`, which `what` says in words."""

    pattern: re.Pattern[str]
    what: str


_AUTO = "auto"  # of a text setting: the value of another, or one found, e.g. the look of the GUI
_COLOUR = "#[0-9a-fA-F]{6}"  # as tmux takes it too, to give programs
COLOUR = Matches(re.compile(f"{_AUTO}|{_COLOUR}"), f"{_AUTO} or a colour #rrggbb")
PALETTE_COLOURS = 16  # those of a terminal: 8, then each bright
_PALETTE = rf"{_COLOUR}(?: +{_COLOUR}){{{PALETTE_COLOURS - 1}}}"
PALETTE = Matches(re.compile(_PALETTE), f"{PALETTE_COLOURS} colours #rrggbb separated by spaces")
PALETTE_OR_AUTO = Matches(re.compile(f"{_AUTO}|{_PALETTE}"), f"{_AUTO} or {PALETTE.what}")


@dataclass(frozen=True)
class Machine:
    """The section [machine]."""

    chassis: ChassisSetting


@dataclass(frozen=True)
class Log:
    """The section [log]."""

    level: LogLevel
    retention_days: Annotated[int, AtLeast(0)]


@dataclass(frozen=True)
class Git:
    """The section [git]."""

    timeout: Annotated[float, Above(0)]
    write_commit_graph: bool


@dataclass(frozen=True)
class Observe:
    """The section [observe]."""

    workers: Annotated[int, AtLeast(1)]


@dataclass(frozen=True)
class Scan:
    """The section [scan]."""

    depth: Annotated[int, AtLeast(0)]


@dataclass(frozen=True)
class Files:
    """The section [files]."""

    max_entries: Annotated[int, AtLeast(1)]
    max_paths: Annotated[int, AtLeast(1)]
    search_seconds: Annotated[float, Above(0)]


@dataclass(frozen=True)
class Watcher:
    """The section [watcher]."""

    interval: Annotated[float, AtLeast(1, or_zero=True)]


@dataclass(frozen=True)
class Server:
    """The section [server]."""

    enabled: bool
    port: Annotated[int, AtLeast(0), AtMost(65535)]


@dataclass(frozen=True)
class Tmux:
    """The section [terminals.tmux]."""

    path: str
    socket: str


@dataclass(frozen=True)
class Terminals:
    """The section [terminals]."""

    history_limit: Annotated[int, AtLeast(0)]
    forget_after_days: Annotated[int, AtLeast(0)]
    kill_after_seconds: Annotated[float, AtLeast(0)]
    tmux: Tmux


@dataclass(frozen=True)
class Diff:
    """The section [gui.diff]."""

    max_bytes: Annotated[int, AtLeast(1)]
    context: Annotated[int, AtLeast(0)]
    large_lines: Annotated[int, AtLeast(1)]
    max_files: Annotated[int, AtLeast(1)]


@dataclass(frozen=True)
class Text:
    """The section [gui.text]."""

    size: Annotated[int, AtLeast(6), AtMost(72)]
    font: str


@dataclass(frozen=True)
class Code:
    """The section [gui.code]."""

    size: Annotated[int, AtLeast(6), AtMost(72)]
    font: str
    theme_light: str
    theme_dark: str


@dataclass(frozen=True)
class TerminalLook:
    """The section [gui.terminal]: how the Terminal View looks, as xterm.js takes it."""

    size: Annotated[int, AtLeast(6, or_zero=True), AtMost(72)]
    font: str
    font_weight: Annotated[int, AtLeast(1), AtMost(1000)]  # as CSS and xterm.js take them
    font_weight_bold: Annotated[int, AtLeast(1), AtMost(1000)]
    line_height: Annotated[float, AtLeast(1)]  # xterm.js refuses less
    letter_spacing: Annotated[int, AtLeast(0)]  # xterm.js rounds it to pixels
    cursor: CursorShape
    cursor_blink: bool
    palette_light: Annotated[str, PALETTE]
    palette_dark: Annotated[str, PALETTE_OR_AUTO]
    foreground_light: Annotated[str, COLOUR]
    foreground_dark: Annotated[str, COLOUR]
    background_light: Annotated[str, COLOUR]
    background_dark: Annotated[str, COLOUR]
    cursor_colour_light: Annotated[str, COLOUR]
    cursor_colour_dark: Annotated[str, COLOUR]
    selection_light: Annotated[str, COLOUR]
    selection_dark: Annotated[str, COLOUR]
    bold_is_bright: bool
    minimum_contrast: Annotated[float, AtLeast(1), AtMost(21)]  # as xterm.js clamps it


@dataclass(frozen=True)
class Gui:
    """The section [gui]."""

    theme: Theme
    keep_empty_groups: bool
    text: Text
    code: Code
    terminal: TerminalLook
    diff: Diff


@dataclass(frozen=True)
class Settings:
    """All settings, by section; `defaults.toml` documents them and holds their defaults."""

    time_format: TimeFormat
    machine: Machine
    log: Log
    git: Git
    observe: Observe
    scan: Scan
    files: Files
    watcher: Watcher
    server: Server
    terminals: Terminals
    gui: Gui


class ConfigError(HephaistosError):
    """A config file cannot be read, or a setting is unknown or invalid."""


@dataclass(frozen=True)
class _Leaf:
    """The type of a setting (bool, int, float, str or a StrEnum) and its limits."""

    kind: type
    limits: tuple[object, ...]


def _unwrapped(hint: object) -> tuple[type, tuple[object, ...]]:
    """The type of a type hint, and its `Annotated` extras."""
    if get_origin(hint) is Annotated:
        kind, *extras = get_args(hint)
        return kind, tuple(extras)
    return cast("type", hint), ()


def _is_section(kind: type) -> bool:
    """Whether a type is a section, holding settings, rather than the type of a setting."""
    return is_dataclass(kind)


def _leaves(section: type, prefix: str = "") -> dict[str, _Leaf]:
    """The settings of a section and the sections in it, by key, e.g. `git.timeout`."""
    leaves: dict[str, _Leaf] = {}
    for name, hint in get_type_hints(section, include_extras=True).items():
        kind, limits = _unwrapped(hint)
        if _is_section(kind):
            leaves |= _leaves(kind, f"{prefix}{name}.")
        else:
            leaves[prefix + name] = _Leaf(kind, limits)
    return leaves


_LEAVES = _leaves(Settings)
KEYS = tuple(_LEAVES)  # every setting, e.g. `git.timeout`
_SECTIONS = frozenset(  # with those holding only sections
    key.rsplit(".", depth)[0] for key in _LEAVES for depth in range(1, key.count(".") + 1)
)

DEFAULT = "default"  # the source of a value from `defaults.toml`

type SettingType = Literal["bool", "int", "float", "text"]


def setting_type(key: str) -> SettingType:
    """What a setting holds: `text` for any text, or one of several words, e.g. `auto`."""
    kind = _LEAVES[key].kind
    if issubclass(kind, str):
        return "text"
    return cast("SettingType", kind.__name__)


PREFIX = "HEPHAISTOS_"  # of our environment variables
# Ours, but not settings: where our files are, the Terminal a program runs in, and what the
# Desktop is told, which what it starts inherits.
OTHER_VARIABLES = frozenset({HOME_VARIABLE, TERMINAL_VARIABLE, *DESKTOP_VARIABLES})


BOOLEAN_TEXTS = {"true": True, "1": True, "false": False, "0": False}  # in variables


def variable(key: str) -> str:
    """The environment variable for a setting, e.g. `HEPHAISTOS_GIT_TIMEOUT`."""
    return PREFIX + key.upper().replace(".", "_")


def unknown_text(key: str) -> str:
    """Says that a setting does not exist, naming the closest one that does."""
    close = difflib.get_close_matches(key, [*_LEAVES, *_SECTIONS], n=1)
    return f"unknown setting {key}" + (f" (did you mean {close[0]}?)" if close else "")


def _value_text(value: object) -> str:
    """A value as TOML-like text, for messages."""
    return json.dumps(value, default=str)


def setting_text(value: object) -> str:
    """The value of a setting as TOML writes it, but text without quotes: `true`, `60.0`, `auto`."""
    return json.dumps(value) if isinstance(value, bool) else str(value)


def _checked(leaf: _Leaf, value: object, where: str) -> object:
    """A value of the type of the setting, within its limits; raises ConfigError otherwise."""
    kind = leaf.kind
    if issubclass(kind, StrEnum):
        if not isinstance(value, str) or value not in set(kind):
            choices = ", ".join(kind)
            raise ConfigError(f"{where} must be one of {choices}, not {_value_text(value)}")
        return kind(value)
    if kind is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false, not {_value_text(value)}")
        return value
    if kind is str:
        return _checked_text(leaf, value, where)
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if kind is float and number:
        value = float(cast("float", value))
        if not math.isfinite(value):  # TOML has inf and nan, and 1e1000 is inf
            raise ConfigError(f"{where} must be a finite number, not {value}")
    elif kind is not int or not isinstance(value, int) or isinstance(value, bool):
        expected = "a number" if kind is float else "an integer"
        raise ConfigError(f"{where} must be {expected}, not {_value_text(value)}")
    _check_limits(leaf, value, where)
    return value


def _checked_text(leaf: _Leaf, value: object, where: str) -> str:
    """Text, not empty, UTF-8 and as the patterns of the setting say; raises ConfigError otherwise.

    Text that is not UTF-8, e.g. from a variable, would be used as it is, as a path or a name.
    """
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where} must be text, not {_value_text(value)}")
    if not is_utf8(value):
        raise ConfigError(f"{where} must be UTF-8, not {escaped(value)}")
    _check_matches(leaf, value, where)
    return value


def _check_matches(leaf: _Leaf, value: str, where: str) -> None:
    """Raises ConfigError if a text does not match the patterns of the setting."""
    for limit in leaf.limits:
        if isinstance(limit, Matches) and not limit.pattern.fullmatch(value):
            raise ConfigError(f"{where} must be {limit.what}, not {_value_text(value)}")


def _check_limits(leaf: _Leaf, value: float, where: str) -> None:
    """Raises ConfigError if a number is outside the limits of the setting."""
    for limit in leaf.limits:
        if (
            isinstance(limit, AtLeast)
            and not value >= limit.value
            and not (limit.or_zero and value == 0)
        ):
            zero = "0 or " if limit.or_zero else ""
            raise ConfigError(f"{where} must be {zero}at least {limit.value:g}, not {value}")
        if isinstance(limit, AtMost) and not value <= limit.value:
            raise ConfigError(f"{where} must be at most {limit.value:g}, not {value}")
        if isinstance(limit, Above) and not value > limit.value:
            raise ConfigError(f"{where} must be more than {limit.value:g}, not {value}")


def _table(data: Mapping[str, object], source: str, prefix: str = "") -> dict[str, object]:
    """The settings a TOML table sets, checked, by key."""
    values: dict[str, object] = {}
    for name, value in data.items():
        key = prefix + name
        if key in _LEAVES:
            values[key] = _checked(_LEAVES[key], value, f"{source}: {key}")
        elif key in _SECTIONS:
            if not isinstance(value, dict):
                raise ConfigError(f"{source}: {key} must be a section [{key}]")
            values |= _table(cast("dict[str, object]", value), source, f"{key}.")
        else:
            raise ConfigError(f"{source}: {unknown_text(key)}")
    return values


def _from_text(leaf: _Leaf, text: str) -> object:
    """The value of an environment variable as the type of its setting, where it is one."""
    if leaf.kind is bool:
        return BOOLEAN_TEXTS.get(text.lower(), text)
    for kind in (int, float):
        if leaf.kind is kind:
            try:
                return kind(text)
            except ValueError:
                return text
    return text


def _built[T](section: type[T], values: Mapping[str, object], prefix: str = "") -> T:
    """A section with its settings from `values`, which has all of them."""
    hints = get_type_hints(section, include_extras=True)
    arguments: dict[str, Any] = {}
    for field in fields(cast("Any", section)):
        kind, _ = _unwrapped(hints[field.name])
        key = prefix + field.name
        arguments[field.name] = (
            _built(kind, values, f"{key}.") if _is_section(kind) else values[key]
        )
    return section(**arguments)


_SECTION = re.compile(r"\[([\w.]+)\]")
_KEY = re.compile(r"(\w+)\s*=.*")


def descriptions(text: str) -> dict[str, str]:
    """The description of each setting: the comment lines directly above it in `defaults.toml`.

    Comments above a section, or apart from a key by an empty line, describe no setting.
    """
    found: dict[str, str] = {}
    section = ""
    comments: list[str] = []
    for line in text.splitlines():
        if line.startswith("#"):
            comments.append(line.removeprefix("#").strip())
            continue
        if match := _SECTION.fullmatch(line):
            section = f"{match[1]}."
        elif match := _KEY.fullmatch(line):
            found[section + match[1]] = " ".join(comments)
        comments = []
    return found


DEFAULTS_TEXT = files("hephaistos.core").joinpath("defaults.toml").read_text(encoding="utf-8")
_DEFAULT_VALUES = _table(tomllib.loads(DEFAULTS_TEXT), "defaults.toml")
DEFAULTS = _built(Settings, _DEFAULT_VALUES)
DESCRIPTIONS = descriptions(DEFAULTS_TEXT)  # by key, e.g. `git.timeout`


@dataclass(frozen=True)
class Layer:
    """What one config file or environment variable sets, checked on its own.

    A file that is missing, or broken (with its `error`), sets nothing.
    """

    source: str  # the path of a file or the name of a variable
    values: dict[str, object]
    error: ConfigError | None = None
    exists: bool = True
    path: Path | None = None  # that of the file; None for a variable

    @property
    def state(self) -> str:
        """Whether it was read: `read`, `not found`, or `broken`."""
        if self.error is not None:
            return "broken"
        return "read" if self.exists else "not found"


@dataclass(frozen=True)
class Loaded:
    """Settings as loaded, also by key, and where each value comes from."""

    settings: Settings
    values: dict[str, object]
    sources: dict[str, str]  # the source of a layer, or DEFAULT


def files_for(directory: Path, hostname: str) -> list[Path]:
    """The config files for a host, each overriding the ones before it."""
    names = dict.fromkeys(("config", f"config.{hostname.partition('.')[0]}", f"config.{hostname}"))
    return [directory / f"{name}.toml" for name in names]


def other_hosts_files(directory: Path, hostname: str) -> list[Path]:
    """The config files in `directory` that are for other hosts."""
    own = set(files_for(directory, hostname))
    return sorted(path for path in directory.glob("config.*.toml") if path not in own)


def _file_layer(path: Path) -> Layer:
    """What a config file sets."""
    source = str(path)
    try:
        with path.open("rb") as file:  # TOML is UTF-8, which `tomllib` decodes, not the locale
            data = tomllib.load(file)
    except FileNotFoundError:
        return Layer(source, {}, exists=False, path=path)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        return Layer(source, {}, ConfigError(f"cannot read {path}: {error}"), path=path)
    try:
        return Layer(source, _table(data, source), path=path)
    except ConfigError as error:
        return Layer(source, {}, error, path=path)


def _variable_layer(key: str, text: str) -> Layer:
    """What the environment variable of a setting sets."""
    name = variable(key)
    leaf = _LEAVES[key]
    try:
        return Layer(name, {key: _checked(leaf, _from_text(leaf, text), f"{name}:")})
    except ConfigError as error:
        return Layer(name, {}, error)


def layers(
    directory: Path, hostname: str | None = None, env: Mapping[str, str] = os.environ
) -> list[Layer]:
    """What each config file and variable sets, each overriding the ones before it.

    The files in `directory` for this Machine (or `hostname`), then the variables in `env`.
    """
    found = [_file_layer(path) for path in files_for(directory, hostname or socket.gethostname())]
    # Empty variables count as unset, as in most tools.
    return found + [
        _variable_layer(key, env[variable(key)]) for key in KEYS if env.get(variable(key))
    ]


def merged(found: Sequence[Layer]) -> Loaded:
    """The defaults, overridden by these layers in turn; broken ones set nothing."""
    values = dict(_DEFAULT_VALUES)
    sources = dict.fromkeys(values, DEFAULT)
    for layer in found:
        values |= layer.values
        sources |= dict.fromkeys(layer.values, layer.source)
    return Loaded(_built(Settings, values), values, sources)


def load(
    directory: Path, hostname: str | None = None, env: Mapping[str, str] = os.environ
) -> Loaded:
    """The settings for this Machine (or `hostname`) from the files in `directory` and `env`.

    Raises the first ConfigError of a file that cannot be read or of an unknown or invalid setting.
    """
    found = layers(directory, hostname, env)
    for layer in found:
        if layer.error is not None:
            raise layer.error
    return merged(found)


def unknown_variables(env: Mapping[str, str] = os.environ) -> dict[str, str | None]:
    """Our environment variables that are not settings, each with that of the closest setting."""
    settings_variables = [variable(key) for key in KEYS]
    known = {*settings_variables, *OTHER_VARIABLES}
    # Compared without the prefix, which all share.
    by_rest = {name.removeprefix(PREFIX): name for name in settings_variables}

    def closest(name: str) -> str | None:
        close = difflib.get_close_matches(name.removeprefix(PREFIX), by_rest, n=1)
        return by_rest[close[0]] if close else None

    return {
        name: closest(name) for name in sorted(env) if name.startswith(PREFIX) and name not in known
    }


def value_of(chosen: Settings, key: str) -> object:
    """The value of a setting in `chosen`, by its key, e.g. `git.timeout`."""
    value: object = chosen
    for name in key.split("."):
        value = getattr(value, name)
    return value


_active = DEFAULTS


def settings() -> Settings:
    """The settings of this process: the defaults until `activate` sets others."""
    return _active


def activate(chosen: Settings) -> None:
    """Makes these the settings `settings` returns, in this whole process."""
    global _active  # noqa: PLW0603 - set once at startup; tests reset it
    _active = chosen
