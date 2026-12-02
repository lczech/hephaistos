import contextlib
import logging
import os
import subprocess
from pathlib import Path

import pytest

from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import scopes
from hephaistos.core.utils.ids import new_id
from hephaistos.core.utils.scopes import UserManager
from support import Spawn, eventually, executable, shell_script


def test_environment_plain_and_escaped() -> None:
    text = r"""HOME=/home/u
EMPTY=
URLS=$'https://a.example https://b.example '
QUOTED=$'a \'quote\'\tone\nline'
UNICODE=$'café'
no equals sign
=no name
"""
    separated = "SEPARATED=a\u2028b\n"  # a line end to `splitlines`, not to systemctl
    assert scopes.parse_environment(text + separated) == {
        "HOME": "/home/u",
        "EMPTY": "",
        "URLS": "https://a.example https://b.example ",
        "QUOTED": "a 'quote'\tone\nline",
        "UNICODE": "café",
        "SEPARATED": "a\u2028b",
    }


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("V=/home/u", "/home/u"),  # nothing special: as it is
        ("V=café", "café"),  # 255: UTF-8 left plain
        ("V=$'café'", "café"),  # 239: quoted for its bytes past ASCII, which it leaves
        ("V=$'a b'", "a b"),  # whitespace
        ("V=$'*.txt;x'", "*.txt;x"),  # characters special to the shell
        ("V=$'it\\'s \"quoted\"'", 'it\'s "quoted"'),  # `'` escaped, `"` not
        ("V=$'a\\\\b'", "a\\b"),  # a backslash
        ("V=$'a\\tb\\nc'", "a\tb\nc"),  # tab and newline
        ("V=$'a\\rb'", "a\rb"),  # 255: another control character, escaped
        ("V=$'a\rb'", "a\rb"),  # 239: as it is
        ("V=$'raw-\\377'", "raw-\udcff"),  # 255: a byte that is not UTF-8, in octal
    ],
)
def test_environment_as_systemd_writes_it(line: str, value: str) -> None:
    """Lines as `shell_maybe_quote(…, ESCAPE_POSIX)` of systemd 239 and 255 writes them."""
    assert scopes.parse_environment(f"{line}\n") == {"V": value}


def test_command_runs_in_a_scope() -> None:
    found = UserManager("/usr/bin/systemd-run", {})
    assert found.command(["sh", "-l"], unit="u", description="d") == [
        "/usr/bin/systemd-run",
        *("--user", "--scope", "--quiet", "--collect", "--unit=u", "--description=d"),
        *("--", "sh", "-l"),
    ]
    assert "--unit=u" not in found.command(["sh"], unit=None, description="d")
    literal = UserManager("/usr/bin/systemd-run", {}, literal=True)
    assert "--expand-environment=no" in literal.command(["sh"], unit=None, description="d")


def test_none_where_systemctl_fails() -> None:
    assert scopes.detect() is None  # systemctl fails in the tests, as without a user manager


def test_a_failure_is_logged_once_in_a_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Asked again each second, e.g. by a Daemon looking at a Terminal closing where systemd
    never answers, as over SSH: each kind of failure is logged once, and its end once."""
    systemctl = tmp_path / "systemctl"
    executable((tmp_path / "systemd-run"), "#!/bin/sh\necho systemd 255\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    # Short only where systemctl never answers: the stand-ins that answer, and `_version`, keep
    # the real timeout, as under load even they may take longer.
    unanswered = 0.3

    def answering(body: str) -> None:
        shell_script(systemctl, body)

    with caplog.at_level(logging.INFO, logger=scopes.log.name):
        for body, timeout in (
            ("echo 'No medium found' >&2; exit 1", scopes.TIMEOUT),
            ("exec sleep 10", unanswered),
            ("echo A=1", scopes.TIMEOUT),
        ):
            answering(body)
            monkeypatch.setattr(scopes, "TIMEOUT", timeout)
            for _ in range(3):
                with contextlib.suppress(scopes.UnansweredError):  # where it did not answer
                    scopes.detect()
        answering("exit 1")
        scopes.detect()
    logged = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == scopes.log.name]
    assert logged == [
        (logging.INFO, "not using systemd scopes: No medium found"),
        (
            logging.WARNING,
            f"systemctl --user timed out after {unanswered:g} s; not using systemd scopes",
        ),
        (logging.INFO, "systemctl --user responds again; using systemd scopes"),
        (logging.INFO, "not using systemd scopes: exit code 1"),
    ]


def test_unanswered_in_time_is_not_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A user manager that does not answer in time, e.g. under heavy load, may answer later; one
    that systemctl cannot reach, as it fails, is none."""
    for name, body in (("systemctl", "exec sleep 10"), ("systemd-run", "echo systemd 255")):
        shell_script((tmp_path / name), body)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(scopes, "TIMEOUT", 0.3)
    with pytest.raises(scopes.UnansweredError):
        scopes.detect()


def test_none_without_systemd_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert scopes.detect() is None


@pytest.mark.parametrize(
    ("version", "literal"),
    [
        ("systemd 258 (258.1-1ubuntu1)\n+PAM +AUDIT", True),
        ("systemd 254 (254)", True),
        ("systemd 249 (249.11-0ubuntu3)", False),  # has no `--expand-environment`
        ("", False),  # says no version
    ],
)
def test_the_managers_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str, *, literal: bool
) -> None:
    fake = tmp_path
    (fake / "systemctl").write_text(
        "#!/bin/sh\nprintf 'A=1\\nB=$%s\\n' \"'x y'\"\n", encoding="utf-8"
    )
    (fake / "systemd-run").write_text(f"#!/bin/sh\nprintf '%s\\n' '{version}'\n", encoding="utf-8")
    for name in ("systemctl", "systemd-run"):
        (fake / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    found = scopes.detect()
    assert found == UserManager(
        str(fake / "systemd-run"), {"A": "1", "B": "x y"}, str(fake / "systemctl"), literal=literal
    )


#: A user manager that shows the units of the file `$0.units` for any pattern, in the blocks of
#: `systemctl show`, each property on a line, its properties not in the order asked; it logs what
#: it is asked.
FAKE_SYSTEMCTL = """#!/bin/sh
shift  # --user
echo "$*" >> "$0.log"
case "$1" in show) cat "$0.units" ;; esac
"""


def fake_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *units: str) -> Path:
    """A fake systemctl, showing `units`, each `Id ActiveState TasksCurrent [populated]`, a
    `TasksCurrent` of `-` shown as systemd shows none counted (`[not set]`); one given whether
    its cgroup is populated has one, in /m/app.slice, as systemd would lay it out (which
    `stop_empty` must not assume)."""
    monkeypatch.setattr(scopes, "CGROUPS", tmp_path / "cgroup")
    blocks: list[str] = []
    for unit in units:
        name, state, tasks, *populated = unit.split()
        counted = "[not set]" if tasks == "-" else tasks
        lines = [f"TasksCurrent={counted}", f"Id={name}", f"ActiveState={state}"]
        if populated:
            cgroup = tmp_path / "cgroup" / "m" / "app.slice" / name
            cgroup.mkdir(parents=True)
            (cgroup / "cgroup.events").write_text(
                f"populated {populated[0]}\nfrozen 0\n", encoding="utf-8"
            )
            lines.insert(0, f"ControlGroup=/m/app.slice/{name}")
        blocks.append("\n".join(lines) + "\n")
    systemctl = tmp_path / "systemctl"
    executable(systemctl, FAKE_SYSTEMCTL)
    Path(f"{systemctl}.units").write_text("\n".join(blocks), encoding="utf-8")
    return systemctl


def test_stop_empty_stops_only_empty_active_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By `TasksCurrent`; where systemd counts none, by the `cgroup.events` of the unit."""
    systemctl = fake_manager(
        tmp_path,
        monkeypatch,
        "ours-a.scope active 0",
        "ours-b.scope active 2",
        "ours-starting.scope activating 0",  # still starting: empty for a moment
        "ours-uncounted.scope active - 0",
        "ours-uncounted-busy.scope active - 1",
        "ours-nothing.scope active -",  # neither: never taken for empty
    )
    found = UserManager("systemd-run", {}, str(systemctl))
    assert found.stop_empty("ours-*.scope") == ["ours-a.scope", "ours-uncounted.scope"]
    assert Path(f"{systemctl}.log").read_text(encoding="utf-8").splitlines() == [
        "show --property=Id,ActiveState,TasksCurrent,ControlGroup -- ours-*.scope",
        "stop -- ours-a.scope ours-uncounted.scope",
    ]


def test_stop_empty_asks_no_more_where_none_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    systemctl = fake_manager(tmp_path, monkeypatch, "ours-b.scope active 1")
    assert UserManager("systemd-run", {}, str(systemctl)).stop_empty("ours-*.scope") == []
    assert (
        len(Path(f"{systemctl}.log").read_text(encoding="utf-8").splitlines()) == 1
    )  # the show alone


def test_stop_empty_where_none_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """systemctl prints nothing then, and succeeds."""
    systemctl = fake_manager(tmp_path, monkeypatch)
    assert UserManager("systemd-run", {}, str(systemctl)).stop_empty("ours-*.scope") == []


def test_stop_empty_where_systemctl_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_manager(tmp_path, monkeypatch, "ours-a.scope active 0")
    assert UserManager("systemd-run", {}, "/nonexistent/systemctl").stop_empty("ours-*.scope") == []


@pytest.mark.tmux  # its fixture ends a tmux server
def test_stop_empty_spares_a_scope_in_use_with_systemd(
    systemd_keeper: TmuxKeeper, spawned: Spawn
) -> None:
    """As the real user manager shows it: its process counted, and the scope left running."""
    found = systemd_keeper.user_manager
    assert found is not None
    unit = f"hephaistos-test-{new_id()}"
    command = found.command(["sleep", "600"], unit=unit, description="a test of stop_empty")
    spawned(command, env=found.environment)  # becomes sleep, in its scope

    def active() -> bool:
        shown = subprocess.run(
            ["systemctl", "--user", "is-active", "--", f"{unit}.scope"],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        return shown.stdout.strip() == "active"

    eventually(active)
    assert found.stop_empty("hephaistos-test-*.scope") == []
    assert active()


#: A user manager whose units run in /m/app.slice, but `gone.scope`, which has no cgroup, and
#: `failing.scope`, which it fails to show.
UNITS_SYSTEMCTL = """#!/bin/sh
shift  # --user
echo "$*" >> "$0.log"
for unit; do :; done  # the last argument
case "$1 $unit" in
"show gone.scope") echo ;;
"show failing.scope") echo 'Failed to connect to bus' >&2; exit 1 ;;
show*) echo "/m/app.slice/$unit" ;;
esac
"""


def test_the_cgroup_and_processes_of_a_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scopes, "CGROUPS", tmp_path / "cgroup")
    unit = tmp_path / "cgroup" / "m" / "app.slice" / "ours.scope"
    (unit / "inner").mkdir(parents=True)
    (unit / "cgroup.procs").write_text("12\n10\n", encoding="utf-8")
    (unit / "inner" / "cgroup.procs").write_text("11\n10\n", encoding="utf-8")
    systemctl = tmp_path / "systemctl"
    executable(systemctl, UNITS_SYSTEMCTL)
    found = UserManager("systemd-run", {}, str(systemctl))
    assert found.cgroup("ours.scope") == unit
    assert scopes.processes(unit) == [10, 11, 12]
    assert found.cgroup("gone.scope") is None
    assert found.cgroup("other.scope") is None  # named, but its cgroup is gone already
    with pytest.raises(scopes.UnansweredError):
        found.cgroup("failing.scope")  # unknown, unlike one gone
    assert scopes.processes(tmp_path / "cgroup" / "nothing") == []
    found.kill("ours.scope")
    assert Path(f"{systemctl}.log").read_text(encoding="utf-8").splitlines()[-1] == (
        "kill --signal=SIGKILL -- ours.scope"
    )
