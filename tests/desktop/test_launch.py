import os
from pathlib import Path

import pytest

from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.text import NotUTF8Error
from hephaistos.desktop import launch
from support import Reaped, desktop_checkout

NPM = "uv run npm --prefix gui"


def test_found_in_a_checkout_or_says_how_to_make_it(tmp_path: Path) -> None:
    with pytest.raises(launch.DesktopError, match="does not run from a checkout"):
        launch.find(None)
    bare = desktop_checkout(tmp_path, None)
    with pytest.raises(launch.DesktopError) as missing:
        launch.find(bare)
    assert str(missing.value) == (
        f"Electron is not installed: `cd {bare} && {NPM} ci && {NPM} run fetch-electron`"
    )
    unbuilt = desktop_checkout(tmp_path / "other", "true", built=False)
    with pytest.raises(launch.DesktopError, match=f"is not built: `cd .* && {NPM} run build`"):
        launch.find(unbuilt)
    assert launch.find(desktop_checkout(tmp_path / "ready", "true")).checkout.name == "checkout"


def test_paths_not_utf8_are_refused(paths: Paths, tmp_path: Path, raw: str) -> None:
    """Electron gets them as arguments and in its environment, where Node would replace those
    bytes, naming other files."""
    with pytest.raises(NotUTF8Error, match=r"^the checkout of hephaistos .*raw-\\xff"):
        launch.find(desktop_checkout(tmp_path / raw, "true"))
    with pytest.raises(NotUTF8Error, match=r"^the path of hephaistos .*raw-\\xff"):
        launch.environment({}, paths, tmp_path / raw)


def test_its_environment_names_hephaistos_its_user_data_and_the_token(paths: Paths) -> None:
    env = {"HOME": "/home/me", "ELECTRON_RUN_AS_NODE": "1"}
    made = launch.environment(env, paths, Path("/bin/hephaistos"))
    assert made == {
        "HOME": "/home/me",
        "HEPHAISTOS_EXECUTABLE": "/bin/hephaistos",
        "HEPHAISTOS_DESKTOP_USER_DATA_DIR": str(paths.state_dir / "desktop"),
        "HEPHAISTOS_TOKEN_FILE": str(paths.data_dir / "server.token"),
    }
    assert (paths.state_dir / "desktop").stat().st_mode & 0o777 == 0o700


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch, "STARTUP", 0.5)


@pytest.mark.usefixtures("quick")
def test_opening_starts_electron_apart_from_this_process(
    paths: Paths, tmp_path: Path, reaped: Reaped
) -> None:
    marker = tmp_path / "started"
    script = f'echo "$1 $HEPHAISTOS_TOKEN_FILE" > {marker}; exec sleep 30'
    desktop = launch.find(desktop_checkout(tmp_path, script))
    pid = launch.open_desktop(desktop, paths, Path("/bin/hephaistos"), os.environ)
    assert pid is not None
    reaped.append(pid)
    assert os.getsid(pid) == pid
    assert marker.read_text(encoding="utf-8").split() == [
        str(desktop.checkout / "gui"),
        str(paths.data_dir / "server.token"),
    ]


@pytest.mark.usefixtures("quick")
def test_an_open_desktop_comes_to_the_front(paths: Paths, tmp_path: Path) -> None:
    desktop = launch.find(desktop_checkout(tmp_path, "exit 0"))
    assert launch.open_desktop(desktop, paths, Path("/bin/hephaistos"), os.environ) is None


@pytest.mark.usefixtures("quick")
def test_says_why_electron_ended_at_start(paths: Paths, tmp_path: Path) -> None:
    script = "echo 'FATAL: The SUID sandbox helper binary was found' >&2; exit 133"
    desktop = launch.find(desktop_checkout(tmp_path, script))
    with pytest.raises(launch.DesktopError) as ended:
        launch.open_desktop(desktop, paths, Path("/bin/hephaistos"), os.environ)
    assert str(ended.value).splitlines() == [
        f"the desktop app exited on start (exit code 133); in {paths.state_dir / 'desktop.log'}:",
        "FATAL: The SUID sandbox helper binary was found",
    ]


@pytest.mark.usefixtures("quick")
@pytest.mark.parametrize(
    ("size", "kept"), [(launch.LOG_LIMIT, True), (launch.LOG_LIMIT + 1, False)]
)
def test_a_long_log_starts_anew(paths: Paths, tmp_path: Path, size: int, *, kept: bool) -> None:
    log = paths.desktop_log
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("x" * (size - 4) + "old\n", encoding="utf-8")
    desktop = launch.find(desktop_checkout(tmp_path, "echo new; exit 1"))
    with pytest.raises(launch.DesktopError):
        launch.open_desktop(desktop, paths, Path("/bin/hephaistos"), os.environ)
    assert log.read_text(encoding="utf-8").endswith("old\nnew\n" if kept else "new\n")
    assert (log.stat().st_size > size) is kept


@pytest.mark.usefixtures("quick")
def test_a_log_removed_as_it_is_looked_at_starts_anew(
    paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = launch.find(desktop_checkout(tmp_path, "echo new; exit 1"))

    def found(_: Path) -> bool:  # then removed before its size is read, e.g. by the user
        return True

    monkeypatch.setattr(Path, "is_file", found)
    with pytest.raises(launch.DesktopError):
        launch.open_desktop(desktop, paths, Path("/bin/hephaistos"), os.environ)
    assert paths.desktop_log.read_text(encoding="utf-8") == "new\n"
