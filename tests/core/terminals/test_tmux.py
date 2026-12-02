import asyncio
import fnmatch
import os
import re
import shlex
import signal
import subprocess
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, override

import pytest

import guards
from hephaistos.core import config
from hephaistos.core.terminals.keeper import (
    AttachedElsewhereError,
    Ending,
    KeeperError,
    LeftoversUnknownError,
    NameTakenError,
    NoSuchSessionError,
    ProgramRunningError,
    Session,
)
from hephaistos.core.terminals.tmux import (
    BUS_VARIABLE,
    CONFIG_OPTION,
    ID_OPTION,
    NO_BUS,
    ONE_PANE_KEYS,
    ONE_PANE_MESSAGE,
    ONE_PANE_SHOWN_MS,
    Installation,
    TmuxKeeper,
    config_digest,
    config_text,
    installation,
    parse_version,
    scope_of,
    socket_name,
    terminal_scopes,
    terminal_unit,
    tmux_path,
)
from hephaistos.core.utils import processes
from hephaistos.core.utils import scopes as scopes_module
from hephaistos.core.utils.scopes import UserManager
from support import (
    Gate,
    Reaped,
    eventually,
    everything,
    keeper_like,
    process_state,
    prompted,
    says_signals,
    shell_script,
    signal_own,
    tmux,
)

pytestmark = pytest.mark.tmux


def new(
    keeper: TmuxKeeper, name: str, directory: Path, *command: str, **environment: str
) -> Session:
    """Creates a Terminal with a new ID, running `command` (else a shell)."""
    return keeper.create(uuid.uuid4(), name, directory, command or None, environment)


def written(path: Path, lines: int = 1) -> str:
    """The text of a file, once the program of a Terminal has written `lines` lines to it."""

    def text() -> str:
        found = path.read_text(encoding="utf-8") if path.exists() else ""
        return found if found.count("\n") >= lines else ""

    return eventually(text)


def gone(pid: int) -> bool:
    """Whether a process ended. A zombie counts: tmux on Ubuntu, built with systemd, sometimes
    reaps the process of a pane only when its next child ends."""
    return process_state(pid) in ("", "Z")


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("tmux 3.2a\n", (3, 2)),
        ("tmux 3.4", (3, 4)),
        ("tmux 3.10", (3, 10)),
        ("tmux next-3.6", (3, 6)),
        ("tmux 3.8_", (3, 8)),  # as builds from conda-forge call some
        ("tmux master", None),
        ("tmux openbsd-7.5", None),
        ("nonsense", None),
    ],
)
def test_versions(text: str, version: tuple[int, int] | None) -> None:
    assert parse_version(text) == version


def test_versions_compare_as_numbers() -> None:
    assert parse_version("tmux 3.10") > parse_version("tmux 3.9")  # type: ignore[operator]


def test_socket_names(tmp_path: Path) -> None:
    assert socket_name("mine", {"HEPHAISTOS_HOME": str(tmp_path)}) == "mine"
    assert socket_name("auto", {}) == "hephaistos"
    own = socket_name("auto", {"HEPHAISTOS_HOME": str(tmp_path)})
    assert own.startswith("hephaistos-")
    assert own == socket_name("auto", {"HEPHAISTOS_HOME": f"{tmp_path}/."})
    assert own != socket_name("auto", {"HEPHAISTOS_HOME": str(tmp_path / "other")})


def test_tmux_path_reads_escapes_where_that_names_a_path(tmp_path: Path) -> None:
    (tmp_path / "a\x1fb").mkdir()
    assert tmux_path(f"{tmp_path}/a\\037b") == tmp_path / "a\x1fb"
    (tmp_path / "c\\037d").mkdir()  # where both exist, the text as printed names it
    (tmp_path / "c\x1fd").mkdir()
    assert tmux_path(f"{tmp_path}/c\\037d") == tmp_path / "c\\037d"
    assert tmux_path(f"{tmp_path}/gone\\000") == tmp_path / "gone\\000"  # a null byte: none


@pytest.mark.skipif(os.geteuid() == 0, reason="root may search any directory")
def test_tmux_path_raises_where_it_cannot_tell(tmp_path: Path) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o600)
    try:
        with pytest.raises(PermissionError):
            tmux_path(f"{closed}/a\\037b")
    finally:
        closed.chmod(0o700)


def test_the_scopes_of_terminals_are_named_by_their_socket(tmp_path: Path) -> None:
    """`hephaistos-terminal-<ID>` for the default home, as before there were others; a glob of
    the scopes of one socket matches none of another, also one whose name begins as the first, or
    holds the glob's own characters."""
    terminal = uuid.uuid4()
    assert terminal_unit("hephaistos", terminal) == f"hephaistos-terminal-{terminal}"
    other = socket_name("auto", {"HEPHAISTOS_HOME": str(tmp_path)})
    sockets = ["hephaistos", other, "hephaistos-terminal", "hephaistos-terminal-x", "mine"]
    sockets += ["mine*", "mine-other", "m?ne", "[m]ine"]  # the glob's characters, as written
    names = {socket: f"{terminal_unit(socket, terminal)}.scope" for socket in sockets}
    for socket, name in names.items():
        glob = terminal_scopes(socket)
        assert [each for each in names.values() if fnmatch.fnmatchcase(each, glob)] == [name]


def test_only_empty_scopes_of_its_own_socket_are_stopped(
    keeper: TmuxKeeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    class Recording(UserManager):
        @override
        def stop_empty(self, pattern: str) -> list[str]:
            asked.append(pattern)
            return []

    monkeypatch.setattr(keeper, "user_manager", Recording("systemd-run", {}))
    # As `create` and `kill` call it.
    keeper._stop_empty_scopes()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert asked == [terminal_scopes(keeper.socket)]
    assert keeper.socket != "hephaistos"  # a home of its own


def test_config_names_itself_by_its_hash() -> None:
    text = config_text(1234)
    assert "set -g history-limit 1234\n" in text
    # The look and the keys of tmux stay as they are, but for Ctrl+D in a dead pane and the keys
    # that make panes or windows.
    assert not re.search(r"\bstatus\b", text)
    assert [line for line in text.splitlines() if "bind" in line] == [
        'bind -n C-d if-shell -F "#{pane_dead}" kill-pane "send-keys C-d"',
        *(
            f'bind {key} display-message -d {ONE_PANE_SHOWN_MS} "{ONE_PANE_MESSAGE}"'
            for key in ONE_PANE_KEYS
        ),
    ]
    assert text.endswith(f"set -g {CONFIG_OPTION} {config_digest(text)}\n")
    assert config_digest(text) == config_digest(config_text(1234))
    assert config_digest(text) != config_digest(config_text(99))


def test_tmux_stays_out_of_sight_in_a_terminal(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Nothing in a Terminal says tmux keeps it, so a `tmux` typed there reaches the default
    server of the user, as from any terminal emulator, not ours."""
    other = tmp_path / "tmux-tmpdir"  # stands in for the default server of the user
    other.mkdir()
    script = (
        'printf "%s|%s|" "${TMUX-unset}" "${TMUX_PANE-unset}" > out;'
        f" TMUX_TMPDIR={other} tmux -f /dev/null new-session -d -s mine sleep 60;"
        f' TMUX_TMPDIR={other} tmux ls -F "#{{session_name}}" >> out 2>&1; exec sleep 60'
    )
    created = new(keeper, "api", tmp_path, "sh", "-c", script)
    try:
        assert written(tmp_path / "out") == "unset|unset|mine\n"
        assert [session.name for session in keeper.sessions()] == ["api"]
        assert eventually(lambda: keeper.session("api").program == "sleep")  # not `env`
        assert created.terminal_id is not None
    finally:
        subprocess.run(
            ["tmux", "kill-server"],
            env={**os.environ, "TMUX_TMPDIR": str(other)},
            capture_output=True,
            check=False,
        )


def test_control_mode_shows_no_bar(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """The bar of tmux shows to a plain client, as from the CLI; a client in control mode, as
    the GUI uses, gets the whole window, with no row taken for a bar."""
    new(keeper, "api", tmp_path)
    shown = "#{status} #{window_height}"
    commands = f"refresh-client -C 80,24\ndisplay-message -p 'seen: {shown}'\n"
    control = [keeper.binary, "-L", keeper.socket, "-C", "attach-session", "-t", "=api"]
    result = subprocess.run(
        control, input=commands, capture_output=True, encoding="utf-8", check=False
    )
    assert "seen: on 24" in result.stdout


def test_create_and_list(keeper: TmuxKeeper, tmp_path: Path) -> None:
    terminal_id = uuid.uuid4()
    out = tmp_path / "out"
    script = 'printf "%s %s\\n" "$HEPHAISTOS_TERMINAL" "$SSH_AUTH_SOCK" > out; exec sleep 60'
    created = keeper.create(
        terminal_id, "api", tmp_path, ["sh", "-c", script], {"SSH_AUTH_SOCK": "/agent"}
    )
    assert created.terminal_id == terminal_id
    assert created.name == "api"
    assert created.directory == tmp_path
    assert created.panes == 1
    # The limit of its pane, which a stream takes time of.
    assert created.history_limit == keeper.history_limit
    assert created.attached == 0
    assert written(out) == f"{terminal_id} /agent\n"
    [session] = keeper.sessions()
    assert session.key == created.key
    assert session.program == "sleep"
    assert session.current_directory == tmp_path


def test_a_shell_without_a_command(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "sh", tmp_path, SHELL="/bin/sh")
    eventually(lambda: [s.program for s in keeper.sessions()] == ["sh"])


def test_arguments_arrive_as_given(keeper: TmuxKeeper, tmp_path: Path) -> None:
    script = 'printf "%s|%s\\n" "$1" "$2" > out; exec sleep 60'
    new(keeper, "args", tmp_path, "sh", "-c", script, "sh", "a;", "b c")
    assert written(tmp_path / "out") == "a;|b c\n"


def test_no_sessions_without_a_server(keeper: TmuxKeeper) -> None:
    assert keeper.sessions() == []


def test_sessions_of_a_server_started_meanwhile(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One started by another process between the listing and the look at why it failed."""
    client = keeper._client  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    first: list[subprocess.CompletedProcess[str]] = []

    def racing(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401 - of _client
        if args[0] == "list-panes" and not first:
            failed = client(*args, **kwargs)  # before the server, as it fails
            first.append(failed)
            new(keeper, "api", tmp_path)
            return failed
        return client(*args, **kwargs)

    monkeypatch.setattr(keeper, "_client", racing)
    assert [session.name for session in keeper.sessions()] == ["api"]
    assert first[0].returncode != 0


def test_a_taken_name(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path)
    with pytest.raises(NameTakenError, match="a terminal named api exists already"):
        new(keeper, "api", tmp_path)
    assert len(keeper.sessions()) == 1


def test_names_are_matched_exactly(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "ab", tmp_path)
    with pytest.raises(NoSuchSessionError, match=r"^no terminal named a$"):
        keeper.session("a")
    with pytest.raises(NoSuchSessionError):
        keeper.rename("a", "c")
    new(keeper, "a", tmp_path)
    keeper.kill(keeper.session("a"))
    assert [session.name for session in keeper.sessions()] == ["ab"]


def test_the_session_of_a_terminal_is_listed_by_its_id(keeper: TmuxKeeper, tmp_path: Path) -> None:
    assert keeper.session_of(uuid.uuid4()) is None  # without a server
    new(keeper, "api", tmp_path)
    web = new(keeper, "web", tmp_path)
    assert web.terminal_id is not None
    found = keeper.session_of(web.terminal_id)
    assert found is not None
    assert (found.key, found.name, found.directory) == (web.key, "web", tmp_path)
    assert keeper.session_of(uuid.uuid4()) is None


def test_the_session_of_a_terminal_is_none_unless_listed_alone(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Which of several holds the ID, an observation tells."""
    web = new(keeper, "web", tmp_path)
    assert web.terminal_id is not None
    copy = new(keeper, "copy", tmp_path)
    tmux(keeper, "set-option", "-t", "=copy:", ID_OPTION, str(web.terminal_id))
    assert keeper.session_of(web.terminal_id) is None
    keeper.kill(copy)
    assert keeper.session_of(web.terminal_id) is not None


def test_rename(keeper: TmuxKeeper, tmp_path: Path) -> None:
    created = new(keeper, "api", tmp_path)
    new(keeper, "web", tmp_path)
    with pytest.raises(NameTakenError, match="a terminal named web exists already"):
        keeper.rename("api", "web")
    keeper.rename("api", "api-2")
    renamed = keeper.session("api-2")
    assert (renamed.key, renamed.terminal_id) == (created.key, created.terminal_id)


@pytest.mark.parametrize("only_at_prompt", [False, True])
def test_kill_ends_a_session_renamed_since_it_was_listed(
    keeper: TmuxKeeper,
    tmp_path: Path,
    only_at_prompt: bool,  # noqa: FBT001
) -> None:
    """By its ID: a rename by hand meanwhile changes nothing."""
    new(keeper, "api", tmp_path)
    listed = keeper.session("api")
    keeper.rename("api", "web")
    keeper.kill(listed, only_at_prompt=only_at_prompt)
    assert keeper.sessions() == []


def test_unknown_names_without_a_server(keeper: TmuxKeeper) -> None:
    for act in (lambda: keeper.session("x"), lambda: keeper.rename("x", "y")):
        with pytest.raises(NoSuchSessionError):
            act()


def test_after_the_server_died(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path)
    tmux(keeper, "kill-server")
    assert keeper.sessions() == []
    with pytest.raises(NoSuchSessionError):
        keeper.rename("api", "web")


def test_the_server_outlives_its_last_session(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path)
    keeper.kill(keeper.session("api"))
    time.sleep(0.2)
    assert keeper.running()
    assert keeper.sessions() == []


def test_concurrent_creators_share_one_server(keeper: TmuxKeeper, tmp_path: Path) -> None:
    def create(n: int) -> Session:
        return new(keeper, f"t{n}", tmp_path)

    with ThreadPoolExecutor(10) as pool:
        list(pool.map(create, range(10)))
    assert sorted(s.name for s in keeper.sessions()) == sorted(f"t{n}" for n in range(10))
    assert len(set(tmux(keeper, "list-sessions", "-F", "#{pid}").split())) == 1


def test_one_wins_a_race_for_a_name(keeper: TmuxKeeper, tmp_path: Path) -> None:
    def attempt(_: int) -> bool:
        try:
            new(keeper, "api", tmp_path)
        except NameTakenError:
            return False
        return True

    with ThreadPoolExecutor(10) as pool:
        assert sorted(pool.map(attempt, range(10))) == [False] * 9 + [True]
    assert len(keeper.sessions()) == 1


def test_odd_sessions_made_by_hand(keeper: TmuxKeeper, tmp_path: Path) -> None:
    odd = {"x y": "a b", "ünï-😀": "ünï", "-lead": "tab\tx", "nl": "new\nline"}
    for name, directory in odd.items():
        (tmp_path / directory).mkdir()
        tmux(keeper, "new-session", "-d", "-s", name, "-c", str(tmp_path / directory))
    found = {session.name: session for session in keeper.sessions()}
    assert {name: found[name].directory for name in odd} == {
        name: tmp_path / directory for name, directory in odd.items()
    }
    assert all(session.terminal_id is None for session in found.values())


def test_control_characters_made_by_hand(keeper: TmuxKeeper, tmp_path: Path) -> None:
    # tmux 3.2a prints them raw, newer versions as octal escapes, and 3.7 refuses them in names:
    # what exists is listed either way, as tmux shows it, and the others are untouched.
    (tmp_path / "c\x01d").mkdir()
    tmux(keeper, "new-session", "-d", "-s", "odd", "-c", str(tmp_path / "c\x01d"))
    tmux(keeper, "new-session", "-d", "-s", "plain", "-c", str(tmp_path))
    command = [keeper.binary, "-L", keeper.socket, "new-session", "-d", "-s", "a\x01b"]
    named = subprocess.run(command, capture_output=True, check=False).returncode == 0
    found = {session.name: session for session in keeper.sessions()}
    assert len(found) == 3 if named else 2
    assert found["plain"].directory == tmp_path
    assert found["odd"].directory in (tmp_path / "c\x01d", tmp_path / "c\\001d")
    if named:
        assert {"a\x01b", "a\\001b"} & set(found)


def test_adopt(keeper: TmuxKeeper, tmp_path: Path) -> None:
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    found = keeper.session("mine")
    assert (found.terminal_id, found.id_text) == (None, "")
    terminal_id = uuid.uuid4()
    assert keeper.adopt(found, terminal_id) == terminal_id
    assert keeper.session("mine").terminal_id == terminal_id


def test_adopting_agrees_with_another_adopter(keeper: TmuxKeeper, tmp_path: Path) -> None:
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    listed = keeper.session("mine")  # both listed it without an ID
    first, second = uuid.uuid4(), uuid.uuid4()
    assert keeper.adopt(listed, first) == first
    assert keeper.adopt(listed, second) == first  # the other got there first


#: An ID as we write it, for spellings of it that `uuid.UUID` reads too.
_WRITTEN = "12345678-9abc-4def-8123-456789abcdef"


@pytest.mark.parametrize(
    "text",
    [
        "not-an-id",
        'it\'s "odd" #{x}',
        "a b;c",
        _WRITTEN.upper(),
        uuid.UUID(_WRITTEN).hex,
        f"{{{_WRITTEN}}}",
        f"urn:uuid:{_WRITTEN}",
    ],
)
def test_adopting_replaces_an_id_that_isnt_one(
    keeper: TmuxKeeper, tmp_path: Path, text: str
) -> None:
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    tmux(keeper, "set-option", "-t", "=mine:", "@hephaistos_id", text)
    found = keeper.session("mine")
    assert (found.terminal_id, found.id_text) == (None, text)
    terminal_id = uuid.uuid4()
    assert keeper.adopt(found, terminal_id) == terminal_id


def test_adopting_a_session_gone(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "other", tmp_path)  # keeps the server
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    found = keeper.session("mine")
    keeper.kill(keeper.session("mine"))
    assert keeper.adopt(found, uuid.uuid4()) is None


def option(keeper: TmuxKeeper, name: str) -> str:
    return tmux(keeper, "show-options", "-gqv", name).strip()


def test_our_config_reaches_a_server_started_by_hand(keeper: TmuxKeeper, tmp_path: Path) -> None:
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    assert option(keeper, "history-limit") == "2000"  # the default of tmux
    keeper.sessions()
    assert option(keeper, "history-limit") == str(config.settings().terminals.history_limit)
    assert option(keeper, CONFIG_OPTION) == config_digest(keeper.config)


def test_the_look_and_keys_of_tmux_stay(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Attaching from the CLI is plain tmux: its status bar and the keys it binds."""
    new(keeper, "api", tmp_path)
    assert option(keeper, "status") == "on"
    assert option(keeper, "prefix") == "C-b"
    keys = tmux(keeper, "list-keys", "-T", "prefix").splitlines()
    assert {"c", "d", "[", "n", "o"} <= {line.split()[3] for line in keys}
    tmux(keeper, "set-option", "-g", CONFIG_OPTION, "outdated")  # as after a settings change
    keeper.sessions()  # loads it again, which changes nothing else
    assert option(keeper, CONFIG_OPTION) == config_digest(keeper.config)
    assert tmux(keeper, "list-keys", "-T", "prefix").splitlines() == keys


def prefix_bindings(keeper: TmuxKeeper) -> dict[str, str]:
    """The commands of the prefix table by key, the key as our config writes it."""
    bound: dict[str, str] = {}
    for line in tmux(keeper, "list-keys", "-T", "prefix").splitlines():
        _, _, _, key, command = line.split(maxsplit=4)
        bound[key.removeprefix("\\")] = command
    return bound


def one_pane(key: str) -> str:
    """A key of `ONE_PANE_KEYS` as tmux lists it, e.g. `"` for `'"'`."""
    return key.strip("'")


def test_keys_that_make_panes_or_windows_say_a_terminal_has_one(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """The CLI still splits, and the other keys stay those of tmux, e.g. `x` kills a pane."""
    new(keeper, "api", tmp_path)
    bound = prefix_bindings(keeper)
    for key in map(one_pane, ONE_PANE_KEYS):
        assert bound[key].startswith("display-message"), (key, bound[key])
        assert ONE_PANE_MESSAGE in bound[key], (key, bound[key])
    assert "kill-pane" in bound["x"]
    tmux(keeper, "split-window", "-d", "-t", "api")
    assert keeper.session("api").panes == 2


def test_a_running_server_gets_the_keys_once_our_config_loads_again(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    new(keeper, "api", tmp_path)
    tmux(keeper, "bind-key", '"', "split-window")  # as in a server loaded with an older config
    tmux(keeper, "set-option", "-g", CONFIG_OPTION, "outdated")
    keeper.sessions()  # loads it again
    assert ONE_PANE_MESSAGE in prefix_bindings(keeper)['"']


def test_the_users_tmux_config_stays_out(keeper: TmuxKeeper, tmp_path: Path) -> None:
    Path(os.environ["HOME"], ".tmux.conf").write_text(
        "set -g status off\nset -g @theirs 1\n", encoding="utf-8"
    )
    new(keeper, "api", tmp_path)
    assert option(keeper, "status") == "on"
    assert option(keeper, "@theirs") == ""


def test_a_split_session_counts_its_panes(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path)
    tmux(keeper, "split-window", "-t", "=api:")
    tmux(keeper, "new-window", "-t", "=api:")
    [session] = keeper.sessions()
    assert session.panes == 3


def test_only_a_listing_asks_the_os_what_runs(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ps for all panes, and none where what runs is not needed."""
    new(keeper, "api", tmp_path, SHELL="/bin/sh")
    tmux(keeper, "split-window", "-d", "-t", "=api:")
    asked: list[set[int]] = []
    groups = processes.foreground_groups

    def counted(pids: set[int]) -> dict[int, int]:
        asked.append(pids)
        return groups(pids)

    monkeypatch.setattr(processes, "foreground_groups", counted)
    keeper.sessions()
    keeper.session("api")
    assert asked == []
    [listed] = keeper.listing().sessions
    assert [len(pids) for pids in asked] == [2]
    assert (listed.panes, listed.tpgid, listed.in_foreground) == (2, listed.pid, True)


@pytest.mark.parametrize("meanwhile", ["closed", "nothing"])
def test_kill_only_at_its_prompt_looks_again_where_nothing_was_found_running(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """As its shell ended between tmux listing its pane and ps, e.g. closed by another client:
    one gone then counts as closed as asked; one still there, as found then."""
    new(keeper, "api", tmp_path, SHELL="/bin/sh")
    eventually(lambda: keeper.listing().sessions[0].in_foreground)
    session = keeper.session("api")
    groups = processes.foreground_groups

    def missed_once(_: set[int]) -> dict[int, int]:
        monkeypatch.setattr(processes, "foreground_groups", groups)
        if meanwhile == "closed":
            tmux(keeper, "kill-session", "-t", session.key)
        return {}

    monkeypatch.setattr(processes, "foreground_groups", missed_once)
    if meanwhile == "closed":
        with pytest.raises(NoSuchSessionError):
            keeper.kill(session, only_at_prompt=True)
    else:
        keeper.kill(session, only_at_prompt=True)
    assert keeper.sessions() == []


def test_kill_only_at_its_prompt_by_what_runs_right_then(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    new(keeper, "api", tmp_path, SHELL="/bin/sh")
    eventually(lambda: keeper.listing().sessions[0].in_foreground)
    tmux(keeper, "send-keys", "-t", "=api:", "sleep 60", "Enter")
    eventually(lambda: keeper.listing().sessions[0].running == "sleep")
    with pytest.raises(ProgramRunningError, match=r"^'sleep' is running in api$"):
        keeper.kill(keeper.session("api"), only_at_prompt=True)  # its title the host name yet
    tmux(keeper, "select-pane", "-t", "=api:", "-T", "lucas@laptop:~/api")  # as a shell sets it
    with pytest.raises(
        ProgramRunningError, match=r"^'sleep' is running in api \(lucas@laptop:~/api\)$"
    ):
        keeper.kill(keeper.session("api"), only_at_prompt=True)
    tmux(keeper, "send-keys", "-t", "=api:", "C-c", "")
    eventually(lambda: keeper.listing().sessions[0].in_foreground)
    keeper.kill(keeper.session("api"), only_at_prompt=True)
    assert keeper.sessions() == []


def test_kill_only_detached_by_the_clients_right_then(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """A client in control mode counts as attached, and not once it ended: so a Terminal View
    whose own client detached first closes the Terminal only where no other client shows it."""
    session = new(keeper, "api", tmp_path, SHELL="/bin/sh")

    async def shown_then_closed() -> None:
        stream = keeper.stream(session, (80, 24))
        async with stream:
            await anext(stream.events())  # the first Screen: attached by then
            with pytest.raises(
                AttachedElsewhereError, match=r"^terminal api is attached elsewhere$"
            ):
                keeper.kill(session, only_detached=True, only_at_prompt=True)
        keeper.kill(session, only_detached=True)  # at once, its client gone

    asyncio.run(asyncio.wait_for(shown_then_closed(), 30))
    assert keeper.sessions() == []


def test_kill_only_detached_before_what_runs(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path, "sleep", "60")
    tmux(keeper, "new-session", "-d", "-s", "beside", "-c", str(tmp_path))
    # A plain client, attached from inside another session, as `terminal attach` attaches.
    tmux(
        keeper,
        "send-keys",
        "-t",
        "=beside:",
        f"TMUX= {keeper.binary} -L {keeper.socket} attach -t =api",
        "Enter",
    )
    eventually(lambda: keeper.session("api").attached == 1)
    with pytest.raises(AttachedElsewhereError):
        keeper.kill(keeper.session("api"), only_detached=True, only_at_prompt=True)
    assert keeper.session("api").attached == 1


def test_many_terminals_list_quickly(keeper: TmuxKeeper, tmp_path: Path) -> None:
    for batch in range(0, 200, 25):  # tmux limits the length of one command list
        commands: list[str] = []
        for n in range(batch, batch + 25):
            commands += ["new-session", "-d", "-s", f"t{n}", "-c", str(tmp_path), ";"]
        tmux(keeper, *commands[:-1])
    start = time.monotonic()
    assert len(keeper.sessions()) == 200
    assert time.monotonic() - start < 2


STUBBORN = 'trap "" HUP TERM; sleep 1001 & echo $! > pids; echo $$ >> pids; wait'


def stubborn(keeper: TmuxKeeper, tmp_path: Path) -> list[int]:
    """A Terminal whose shell and background job ignore SIGHUP and SIGTERM; their PIDs."""
    new(keeper, "stubborn", tmp_path, "sh", "-c", STUBBORN)
    return [int(pid) for pid in written(tmp_path / "pids", lines=2).split()]


def pane_tty(keeper: TmuxKeeper, name: str) -> str:
    return tmux(
        keeper, "display-message", "-p", "-t", keeper.session(name).key, "#{pane_tty}"
    ).strip()


def test_what_a_session_shows(keeper: TmuxKeeper, tmp_path: Path) -> None:
    api, web = new(keeper, "api", tmp_path), new(keeper, "web", tmp_path)
    new(keeper, "other", tmp_path)
    assert keeper.shows(api, pane_tty(keeper, "api"))  # its own pane
    assert not keeper.shows(api, pane_tty(keeper, "web"))
    assert not keeper.shows(api, "/dev/pts/nonexistent")
    # web attached inside api: api shows the pane of web too, so attaching api there would loop.
    attach = shlex.join(keeper.attach_command(web))
    tmux(keeper, "send-keys", "-t", api.key, attach, "Enter")
    eventually(lambda: keeper.session("web").attached == 1)
    assert keeper.shows(api, pane_tty(keeper, "web"))
    assert not keeper.shows(web, pane_tty(keeper, "api"))
    assert not keeper.shows(api, pane_tty(keeper, "other"))


def test_a_dead_pane_shows_nothing(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """tmux keeps the name of the pty it closed, which the next pane, of any program, may get:
    attaching there loops nothing."""
    build = new(keeper, "build", tmp_path, "sh", "-c", "exit 3")
    tty = tmux(keeper, "display-message", "-p", "-t", build.key, "#{pane_tty}").strip()
    ending(keeper, "build")
    assert tmux(keeper, "display-message", "-p", "-t", build.key, "#{pane_tty}").strip() == tty
    assert not keeper.shows(build, tty)


def test_nothing_shows_without_a_server(keeper: TmuxKeeper, tmp_path: Path) -> None:
    api = new(keeper, "api", tmp_path)
    tmux(keeper, "kill-server")
    assert not keeper.shows(api, "/dev/pts/0")


def test_kill_hangs_up(keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped) -> None:
    pids = stubborn(keeper, tmp_path)
    reaped.extend(pids)
    keeper.kill(keeper.session("stubborn"))
    assert keeper.sessions() == []
    time.sleep(0.2)
    assert any(not gone(pid) for pid in pids)  # what ignores SIGHUP outlives its Terminal


def test_kill_with_force(keeper: TmuxKeeper, tmp_path: Path) -> None:
    pids = stubborn(keeper, tmp_path)
    keeper.kill(keeper.session("stubborn"), force=True)
    assert keeper.sessions() == []
    eventually(lambda: all(map(gone, pids)))


# How Terminals end: a command stays, showing its last screen; a shell that exited closes; one a
# signal ended stays.


def ending(keeper: TmuxKeeper, name: str) -> Ending:
    """How the program of the Terminal named `name` ended, once it did."""
    found = eventually(lambda: keeper.session(name).ending)
    assert found is not None
    return found


def closed(keeper: TmuxKeeper, name: str) -> bool:
    """Whether the session named `name` is gone, once it is."""
    return eventually(lambda: name not in {session.name for session in keeper.sessions()})


@pytest.mark.parametrize("status", [0, 3, 127])
def test_a_command_that_exits_stays_with_its_screen(
    keeper: TmuxKeeper, tmp_path: Path, status: int
) -> None:
    before = time.time()
    new(keeper, "build", tmp_path, "sh", "-c", f"echo built; sleep 0.2; exit {status}")
    found = ending(keeper, "build")
    assert (found.exit_status, found.exit_signal) == (status, None)
    if says_signals(keeper):
        assert found.ended_at is not None
        assert before - 1 <= found.ended_at.timestamp() <= time.time() + 1
    else:
        assert found.ended_at is None
    assert "built" in everything(keeper, "build")
    time.sleep(0.3)
    assert keeper.session("build").ending == found  # it stays


@pytest.mark.parametrize("wrapper", ["env", "systemd-run"])
def test_the_program_started_while_a_wrapper_starts_it(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapper: str
) -> None:
    """tmux gives the wrapper that starts the program of a pane until it becomes the program:
    caught at that moment, as by tmux listing it instead. The Keeper gives what it started."""
    new(keeper, "api", tmp_path, "sleep", "30")
    eventually(lambda: keeper.session("api").program == "sleep")
    client = keeper._client  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def starting(
        *args: str, env: Mapping[str, str] | None = None, scoped: bool = False
    ) -> subprocess.CompletedProcess[str]:
        result = client(*args, env=env, scoped=scoped)
        if args[0] == "list-panes":
            for separator in ("\t\x1f\t", "\t\\037\t"):
                result.stdout = result.stdout.replace(
                    f"{separator}sleep{separator}", f"{separator}{wrapper}{separator}"
                )
        return result

    monkeypatch.setattr(keeper, "_client", starting)
    assert keeper.session("api").program == "sleep"


def test_an_ended_command_has_the_program_it_started(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """tmux gives a dead pane the wrapper it started, not what ran in it."""
    new(keeper, "build", tmp_path, "/bin/sh", "-c", "exit 3")
    ending(keeper, "build")
    assert keeper.session("build").program == "sh"


def test_a_shell_killed_has_the_shell_as_its_program(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Ended by a signal, a shell stays, as a command does; e.g. killed before it was seen."""
    created = new(keeper, "api", tmp_path, SHELL="/bin/sh")
    assert created.pid is not None
    signal_own(created.pid, signal.SIGKILL)
    assert ending(keeper, "api").exit_signal in (signal.SIGKILL, None)  # tmux before 3.3 says none
    assert keeper.session("api").program == "sh"


def test_a_session_started_by_hand_has_no_started_program(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Only `create` sets it; tmux gives what runs, as ever."""
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path), "sleep 30")
    eventually(lambda: keeper.session("mine").program == "sleep")
    assert "@hephaistos_started" not in tmux(keeper, "show-options", "-p", "-t", "mine")


def test_a_command_that_ends_at_once_stays(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Also when it ends before tmux is done creating it: e.g. a typo, whose message shows."""
    created = new(keeper, "typo", tmp_path, "no-such-program-hephaistos")
    assert created.name == "typo"
    assert ending(keeper, "typo").exit_status == 127
    assert "no-such-program-hephaistos" in everything(keeper, "typo")


@pytest.mark.parametrize(
    "keys",
    [
        ["exit", "Enter"],  # status 0
        ["false; exit", "Enter"],  # the status of the last command, 1
        ["exit 3", "Enter"],
        ["false", "Enter", "C-d"],  # Ctrl+D after a failed command: status 1
        ["exec sh -c 'exit 5'", "Enter"],  # a program that replaced the shell
    ],
)
def test_a_shell_that_exits_closes(keeper: TmuxKeeper, tmp_path: Path, keys: list[str]) -> None:
    """As a terminal emulator closes the tab, whatever the status: only a signal keeps it."""
    new(keeper, "sh", tmp_path, SHELL="/bin/sh")
    new(keeper, "other", tmp_path, SHELL="/bin/sh")
    prompted(keeper, "sh")
    for key in keys:
        tmux(keeper, "send-keys", "-t", "=sh:", key)
    assert closed(keeper, "sh")
    assert [session.name for session in keeper.sessions()] == ["other"]


@pytest.mark.parametrize("command", [False, True])
def test_one_a_signal_ended_stays(keeper: TmuxKeeper, tmp_path: Path, command: bool) -> None:  # noqa: FBT001
    """A shell or a command: so that one killed, e.g. by the OOM killer, is seen."""
    run = ("sh", "-c", "exec sleep 600") if command else ()
    session = new(keeper, "victim", tmp_path, *run, SHELL="/bin/sh")
    assert session.pid is not None
    signal_own(session.pid, signal.SIGKILL)
    found = ending(keeper, "victim")
    assert found.exit_status is None
    assert found.exit_signal == (signal.SIGKILL if says_signals(keeper) else None)
    time.sleep(0.3)
    assert keeper.session("victim").ending == found


def test_a_session_made_by_hand_counts_as_a_shell(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "ours", tmp_path, "sh", "-c", "exit 1")  # our server runs, with our config
    tmux(keeper, "new-session", "-d", "-s", "mine", "sh -c 'sleep 0.2; exit 1'")
    assert closed(keeper, "mine")
    assert ending(keeper, "ours").exit_status == 1


def test_a_pane_split_by_hand_closes_alone(keeper: TmuxKeeper, tmp_path: Path, gate: Gate) -> None:
    """A shell in a pane added by hand closes when it exits, as tmux does; the Terminal stays."""
    new(keeper, "api", tmp_path, "sleep", "600")
    tmux(keeper, "split-window", "-t", "=api:", "sh", "-c", f"read _ < {gate.quoted}; exit 1")
    assert keeper.session("api").panes == 2
    gate.open()
    assert eventually(lambda: keeper.session("api").panes == 1)
    assert keeper.session("api").ending is None


def test_a_command_split_by_hand_keeps_the_first_pane(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """The first pane counts: one of a command that ended stays so beside a pane added by hand."""
    new(keeper, "build", tmp_path, "sh", "-c", "sleep 0.5; exit 2")
    tmux(keeper, "split-window", "-t", "=build:", "sleep 600")
    assert ending(keeper, "build").exit_status == 2
    assert keeper.session("build").panes == 2


def test_ended_ones_are_renamed_and_killed(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "a", tmp_path, "true")
    new(keeper, "b", tmp_path, "true")
    ending(keeper, "a")
    ending(keeper, "b")
    keeper.rename("a", "c")
    assert keeper.session("c").ending is not None
    ended = keeper.session("b")
    keeper.kill(keeper.session("c"))
    keeper.kill(ended, force=True)  # with no process left to SIGKILL
    assert keeper.sessions() == []
    with pytest.raises(NoSuchSessionError):
        keeper.kill(ended)


def test_kill_with_force_of_an_ended_one_ends_what_it_left(
    keeper: TmuxKeeper, tmp_path: Path, reaped: Reaped
) -> None:
    """A command may end and leave a process behind, e.g. started with `setsid`, which keeps
    running in its scope; `force` ends that too, where tmux still says its process. tmux 3.8
    forgets the process of a dead pane, and so its kin, which `reaped` ends then."""
    script = f"setsid sleep 1002 & echo $! > {tmp_path}/pid; exit 4"
    new(keeper, "left", tmp_path, "sh", "-c", script)
    reaped.append(int(written(tmp_path / "pid")))
    assert ending(keeper, "left").exit_status == 4
    keeper.kill(keeper.session("left"), force=True)
    assert keeper.sessions() == []


def test_shells_that_exit_close_one_after_another(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """Also with a tmux that misses the end of some (tmux before 3.6, built with utempter, e.g.
    that of Ubuntu): about one in five stayed dead, blank, without the job that reaps for it."""
    for n in range(15):
        new(keeper, f"sh{n}", tmp_path, SHELL="/bin/sh")
        prompted(keeper, f"sh{n}")
        tmux(keeper, "send-keys", "-t", f"=sh{n}:", "exit 3", "Enter")
        assert closed(keeper, f"sh{n}")


def reaping_jobs(keeper: TmuxKeeper) -> list[str]:
    """What the children of the server run that reap for it."""
    server = tmux(keeper, "display-message", "-p", "#{pid}").strip()
    found = subprocess.run(
        ["ps", "--ppid", server, "-o", "args="], capture_output=True, encoding="utf-8", check=False
    )
    return [line for line in found.stdout.splitlines() if "kill -s CHLD" in line]


def test_one_job_reaps_for_an_old_tmux(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "api", tmp_path)
    expected = 1 if installation(keeper.binary).may_miss_exits else 0
    tmux(keeper, "source-file", str(keeper.config_file))  # as when the config changes
    tmux(keeper, "set-option", "-g", CONFIG_OPTION, "outdated")
    keeper.sessions()  # loads it again
    assert eventually(lambda: len(reaping_jobs(keeper)) == expected or None) is not None
    time.sleep(0.2)
    assert len(reaping_jobs(keeper)) == expected


def test_the_config_reaps_only_where_asked() -> None:
    assert "kill -s CHLD" not in config_text(10)
    assert "kill -s CHLD" in config_text(10, reaping=True)
    assert config_digest(config_text(10)) != config_digest(config_text(10, reaping=True))


def test_the_config_closes_dead_panes_by_ctrl_d_and_says_so_where_asked() -> None:
    binding = 'bind -n C-d if-shell -F "#{pane_dead}" kill-pane "send-keys C-d"'
    assert binding in config_text(10)
    assert "remain-on-exit-format" not in config_text(10)
    assert "press Ctrl+D to close it" in config_text(10, hinting=True)
    assert config_digest(config_text(10)) != config_digest(config_text(10, hinting=True))


@pytest.mark.parametrize(
    ("text", "hints"),
    [("tmux 3.2a", False), ("tmux 3.3", True), ("tmux 3.4", True), ("tmux master", True)],
)
def test_hints_from_3_3(text: str, hints: bool) -> None:  # noqa: FBT001
    assert Installation("tmux", text).hints is hints


def last_line(keeper: TmuxKeeper, name: str) -> str:
    """The line tmux shows in the dead pane of the Terminal named `name`, once it ended."""
    ending(keeper, name)
    return eventually(lambda: everything(keeper, name).strip().splitlines()[-1])


def check_last_line(keeper: TmuxKeeper, shown: str, said: str, old: str) -> None:
    """With tmux 3.3 or later, our line: `said`, when, and the hint; else that of tmux, `old`."""
    if installation(keeper.binary).hints:
        when = r"\d{4}-\d\d-\d\d \d\d:\d\d"
        assert re.fullmatch(rf"{said} at {when}; press Ctrl\+D to close it", shown), shown
    else:
        assert shown.startswith(f"Pane is dead ({old}"), shown
        assert "Ctrl+D" not in shown


@pytest.mark.parametrize(
    ("script", "said", "old"),
    [
        ("echo built; exit 0", "Command finished", "status 0"),
        ("echo built; exit 3", "Command exited with status 3", "status 3"),
        ("kill -9 $$", "Command was killed by signal 9", ""),  # 3.2a gives no status, nor signal
    ],
)
def test_a_dead_pane_says_what_ended_how_and_when(
    keeper: TmuxKeeper, tmp_path: Path, script: str, said: str, old: str
) -> None:
    """And that Ctrl+D closes it; tmux before 3.3 shows its own line, without either."""
    new(keeper, "build", tmp_path, "sh", "-c", script)
    check_last_line(keeper, last_line(keeper, "build"), said, old)


def test_a_dead_pane_says_a_shell_ended_by_a_signal(keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(keeper, "sh", tmp_path)
    pid = eventually(lambda: keeper.session("sh").pid)
    assert pid is not None
    signal_own(pid, signal.SIGKILL)
    check_last_line(keeper, last_line(keeper, "sh"), "Shell was killed by signal 9", "")


def test_the_date_on_the_line_is_that_of_the_end(keeper: TmuxKeeper, tmp_path: Path) -> None:
    if not installation(keeper.binary).hints:
        pytest.skip("tmux before 3.3 shows its own line")
    new(keeper, "build", tmp_path, "sh", "-c", "exit 3")
    found = ending(keeper, "build")
    assert found.ended_at is not None
    expected = found.ended_at.astimezone().strftime("%Y-%m-%d %H:%M")
    assert f" at {expected};" in last_line(keeper, "build")


def test_a_server_started_by_hand_keeps_ended_commands_once_ours_is_loaded(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    tmux(keeper, "new-session", "-d", "-s", "mine", "-c", str(tmp_path))
    assert option(keeper, "remain-on-exit") == "off"  # the default of tmux

    def ctrl_d() -> list[str]:  # the whole table: tmux 3.7 lists nothing for a key given
        bound = tmux(keeper, "list-keys", "-T", "root").splitlines()
        return [line for line in bound if line.split()[3:4] == ["C-d"]]

    assert ctrl_d() == []  # the default of tmux
    keeper.sessions()
    assert option(keeper, "remain-on-exit") == "on"
    assert "kill-pane" in " ".join(ctrl_d())  # Ctrl+D closes them
    new(keeper, "build", tmp_path, "sh", "-c", "exit 6")
    assert ending(keeper, "build").exit_status == 6


def test_ended_and_running_ones_list_together(keeper: TmuxKeeper, tmp_path: Path) -> None:
    for n in range(10):
        new(keeper, f"t{n}", tmp_path, *(("sh", "-c", f"exit {n}") if n % 2 else ("sleep", "600")))
    eventually(lambda: sum(s.ending is not None for s in keeper.sessions()) == 5)
    listing = keeper.listing()
    assert listing.unreadable == {}
    statuses = {
        s.name: None if s.ending is None else s.ending.exit_status for s in listing.sessions
    }
    assert statuses == {f"t{n}": n if n % 2 else None for n in range(10)}


def fake_tmux(tmp_path: Path, script: str) -> str:
    return str(shell_script(tmp_path / "tmux", script))


def with_binary(keeper: TmuxKeeper, binary: str, timeout: float = 5.0) -> TmuxKeeper:
    return keeper_like(keeper, binary=binary, history_limit=10, timeout=timeout)


def test_no_decision_rests_on_the_messages_of_tmux(keeper: TmuxKeeper, tmp_path: Path) -> None:
    """With every message of tmux replaced by nonsense, each failure means the same."""
    real = keeper.binary
    script = (
        f'"{real}" "$@" 2>/dev/null; status=$?; [ $status = 0 ] || echo "x y z" >&2; exit $status'
    )
    garbled = with_binary(keeper, fake_tmux(tmp_path, script))
    assert garbled.sessions() == []  # no server
    assert not garbled.running()
    new(garbled, "api", tmp_path)
    new(garbled, "web", tmp_path)
    with pytest.raises(NameTakenError):
        new(garbled, "api", tmp_path)
    with pytest.raises(NameTakenError):
        garbled.rename("api", "web")
    garbled.kill(garbled.session("web"))
    assert [session.name for session in garbled.sessions()] == ["api"]
    garbled.kill(garbled.session("api"))
    assert garbled.sessions() == []  # a server without sessions
    assert garbled.running()
    tmux(keeper, "kill-server")
    eventually(lambda: not garbled.running())  # its socket left behind, refusing connections
    assert keeper.socket_path.exists()
    assert garbled.sessions() == []


def test_a_session_gone_between_listing_and_acting(
    keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new(keeper, "api", tmp_path)
    listed = keeper.session("api")
    tmux(keeper, "kill-session", "-t", listed.key)  # by another process, meanwhile

    def as_listed_before(_: str, **__: bool) -> Session:
        return listed

    monkeypatch.setattr(keeper, "session", as_listed_before)
    for only_at_prompt in (False, True):
        with pytest.raises(NoSuchSessionError):
            keeper.kill(listed, only_at_prompt=only_at_prompt)
    keeper.kill(listed, force=True)  # gone: as forced
    with pytest.raises(NoSuchSessionError):
        keeper.rename("api", "web")
    assert keeper.adopt(listed, uuid.uuid4()) is None


def test_tmux_missing(keeper: TmuxKeeper, tmp_path: Path) -> None:
    missing = with_binary(keeper, str(tmp_path / "no-tmux"))
    with pytest.raises(KeeperError, match=r"tmux is not installed .*terminals\.tmux\.path"):
        missing.sessions()


def test_tmux_too_old(keeper: TmuxKeeper, tmp_path: Path) -> None:
    old = with_binary(keeper, fake_tmux(tmp_path, "echo tmux 3.1"))
    with pytest.raises(KeeperError, match=r"tmux 3\.1 is too old: terminals need tmux 3\.2a"):
        old.sessions()


def test_an_unknown_version_counts_as_new(keeper: TmuxKeeper, tmp_path: Path) -> None:
    real = keeper.binary
    script = f'[ "$1" = -V ] && echo tmux master && exit; exec {real} "$@"'
    master = with_binary(keeper, fake_tmux(tmp_path, script))
    assert master.sessions() == []


def test_a_tmux_hanging_on_its_version(tmp_path: Path) -> None:
    """Said as for any command of tmux, not as Python says a timeout."""
    with pytest.raises(KeeperError, match=r"^tmux timed out after 0\.3 s$"):
        installation(fake_tmux(tmp_path, "exec sleep 10"), timeout=0.3)


def test_a_hanging_tmux(keeper: TmuxKeeper, tmp_path: Path) -> None:
    script = '[ "$1" = -V ] && echo tmux 3.4 && exit; exec sleep 10'
    hanging = with_binary(keeper, fake_tmux(tmp_path, script), timeout=0.3)
    with pytest.raises(KeeperError, match=r"tmux timed out after 0\.3 s"):
        hanging.sessions()


def test_scopes_of_their_own(systemd_keeper: TmuxKeeper, tmp_path: Path) -> None:
    created = new(systemd_keeper, "api", tmp_path, "sleep", "60")
    server = scope_of(int(tmux(systemd_keeper, "display-message", "-p", "#{pid}")))
    assert server is not None
    assert server != scope_of(os.getpid())

    def own() -> str:
        unit = scope_of(created.pid)
        return unit if unit is not None and unit not in (server, scope_of(os.getpid())) else ""

    # Never one that tmux makes, as on Ubuntu, see `NO_BUS`.
    unit = eventually(own)
    assert unit == f"{systemd_keeper.socket}-terminal-{created.terminal_id}.scope"
    systemd_keeper.kill(systemd_keeper.session("api"))

    def ended() -> bool:
        command = ["systemctl", "--user", "is-active", unit]
        result = subprocess.run(command, capture_output=True, encoding="utf-8", check=False)
        return result.stdout.strip() != "active"

    eventually(ended)


def test_the_server_has_no_session_bus(systemd_keeper: TmuxKeeper, tmp_path: Path) -> None:
    new(systemd_keeper, "api", tmp_path, "sleep", "60")
    pid = tmux(systemd_keeper, "display-message", "-p", "#{pid}").strip()
    assert processes.has_variable(int(pid), BUS_VARIABLE, NO_BUS)


def test_the_server_and_terminals_with_systemd_have_the_files_and_run_of_the_test(
    systemd_keeper: TmuxKeeper, tmp_path: Path
) -> None:
    """Not the homes of the manager, the real ones (`systemd_keeper`)."""
    created = new(systemd_keeper, "api", tmp_path, "sleep", "60")
    server = tmux(systemd_keeper, "display-message", "-p", "#{pid}").strip()
    assert created.pid is not None
    for which, pid in (("server", server), ("program", created.pid)):
        environ = _environ_once_started(int(pid))
        found: dict[str, str] = {}
        for variable in filter(None, environ.split(b"\0")):
            name, _, value = os.fsdecode(variable).partition("=")
            found[name] = value
        assert {name: found.get(name) for name in guards.TESTED} == {
            name: os.environ.get(name) for name in guards.TESTED
        }, f"the {which}, pid {pid}, environ {len(environ)} bytes; {_seen(systemd_keeper, pid)}"


def _environ_once_started(pid: int, timeout: float = 20.0) -> bytes:
    """The environment of a process once it shows one: while it executes a program, as the
    program of a Terminal may still after tmux made its pane, Linux shows none
    (`processes.SETTLING`). Empty for a zombie, once gone, or after `timeout` seconds: not
    failing itself, so that the test says what it saw."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            environ = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:  # gone
            return b""
        if environ or process_state(pid) in {"Z", ""} or time.monotonic() > deadline:
            return environ
        time.sleep(0.02)


def _seen(keeper: TmuxKeeper, pid: int | str) -> str:
    """What a process whose environment lacks variables is, for the message of a failure: its
    state, e.g. a zombie, whose environ reads empty, and the panes as tmux sees them, e.g. one
    whose program ended. Without failing itself, as a server gone answers nothing."""
    panes = "#{pane_pid} #{pane_dead} #{pane_dead_status} #{pane_current_command}"
    try:
        listed = subprocess.run(
            [keeper.binary, "-L", keeper.socket, "list-panes", "-a", "-F", panes],
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        answer = str(error)
    else:
        answer = listed.stdout.strip() or f"exit {listed.returncode}: {listed.stderr.strip()}"
    return f"state {process_state(int(pid))!r}; panes: {answer}"


def test_a_terminal_has_the_session_bus_of_its_creator(
    systemd_keeper: TmuxKeeper, tmp_path: Path
) -> None:
    script = f'printf "%s\\n" "${{{BUS_VARIABLE}-unset}}" > out; exec sleep 60'
    new(systemd_keeper, "api", tmp_path, "sh", "-c", script, **{BUS_VARIABLE: "unix:path=/mine"})
    assert written(tmp_path / "out") == "unix:path=/mine\n"


def test_a_terminal_has_the_session_bus_of_the_manager_where_its_creator_has_none(
    systemd_keeper: TmuxKeeper, tmp_path: Path
) -> None:
    assert systemd_keeper.user_manager is not None
    expected = systemd_keeper.user_manager.environment.get(BUS_VARIABLE, "unset")
    script = f'printf "%s\\n" "${{{BUS_VARIABLE}-unset}}" > out; exec sleep 60'
    new(systemd_keeper, "api", tmp_path, "sh", "-c", script)
    assert written(tmp_path / "out") == f"{expected}\n"


def test_a_terminal_has_no_session_bus_where_none_is_known(
    keeper: TmuxKeeper, tmp_path: Path
) -> None:
    assert (
        keeper.user_manager is None
    )  # and the server has the bus of the tests, which leads nowhere
    script = f'printf "%s\\n" "${{{BUS_VARIABLE}-unset}}" > out; exec sleep 60'
    new(keeper, "api", tmp_path, "sh", "-c", script)
    assert written(tmp_path / "out") == "unset\n"


def test_kill_with_force_spares_the_server(systemd_keeper: TmuxKeeper, tmp_path: Path) -> None:
    other = new(systemd_keeper, "other", tmp_path, "sleep", "60")
    # Started by hand: without our scope, and in that of the server where tmux makes none (as the
    # tmux from conda).
    tmux(systemd_keeper, "new-session", "-d", "-s", "mine", "sleep 60")
    systemd_keeper.kill(systemd_keeper.session("mine"), force=True)
    assert [session.name for session in systemd_keeper.sessions()] == ["other"]
    assert other.pid is not None
    assert not gone(other.pid)


def test_systemds_environment(
    systemd_keeper: TmuxKeeper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/a/venv")  # e.g. from `uv run`
    script = 'printf "%s\\n" "${VIRTUAL_ENV-unset}" > out; exec sleep 60'
    new(systemd_keeper, "api", tmp_path, "sh", "-c", script)
    assert written(tmp_path / "out") == "unset\n"


def test_kill_with_force_in_a_scope(systemd_keeper: TmuxKeeper, tmp_path: Path) -> None:
    pids = stubborn(systemd_keeper, tmp_path)
    systemd_keeper.kill(systemd_keeper.session("stubborn"), force=True)
    eventually(lambda: all(map(gone, pids)))


def test_what_is_left_in_a_scope_systemd_cannot_be_asked_about(tmp_path: Path) -> None:
    """Is unknown, never none: a process in the scope may have removed `HEPHAISTOS_TERMINAL`.
    Only one that never ran in a scope is found by that variable. The error states the fact, and
    whether it lasts: no user manager reached lasts; one that did not answer in time, or failed
    once it answered, may pass."""
    failing = UserManager("systemd-run", {}, systemctl="false")

    def unanswered() -> UserManager:
        raise scopes_module.UnansweredError("show-environment")

    terminal = uuid.uuid4()
    late = f"systemctl --user timed out after {scopes_module.TIMEOUT:g} s"
    for detect, why, lasting in [
        (lambda: None, "systemctl --user cannot connect to the user manager", True),
        (unanswered, late, False),
        (lambda: failing, "systemctl failed", False),
    ]:
        keeper = TmuxKeeper(
            binary="tmux",
            socket="unused",
            config_file=tmp_path / "unused",
            history_limit=0,
            detect_user_manager=detect,
        )
        message = f"cannot list the processes left in terminal {terminal}: {why}"
        for asked in (keeper.leftovers, keeper.kill_leftovers):
            with pytest.raises(LeftoversUnknownError, match=f"^{re.escape(message)}$") as unknown:
                asked(terminal, scoped=True)
            assert unknown.value.lasting is lasting
        assert keeper.leftovers(terminal, scoped=False) == []
        keeper.check_leftovers(terminal, scoped=False)
        if why == "systemctl failed":  # known only once asked about the scope
            keeper.check_leftovers(terminal, scoped=True)
        else:
            with pytest.raises(LeftoversUnknownError, match=f"^{re.escape(message)}$"):
                keeper.check_leftovers(terminal, scoped=True)
