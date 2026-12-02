import os
import socket
import stat
from pathlib import Path

import pytest

from hephaistos.core.utils import paths as paths_module
from hephaistos.core.utils.paths import (
    PRIVATE_MODE,
    ForeignDirectoryError,
    MissingDirectoryError,
    MountInfo,
    Paths,
    absolute,
    code_directory,
    displayed,
    machine_key,
    make_private,
    mount_of,
    parse_mountinfo,
    paths_text,
    private_directory,
    read_stripped,
    shell_path,
    stat_or_none,
    tree_size,
    write_atomically,
)
from hephaistos.core.utils.text import NotUTF8Error

MOUNTINFO = r"""
28 33 0:25 / /sys rw,nosuid shared:7 - sysfs sysfs rw
33 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw
40 33 0:50 / /home rw,relatime shared:20 - nfs4 server:/home rw,vers=4.2
41 40 0:51 / /home/user/my\040data rw shared:21 - lustre 10.0.0.1@tcp:/scratch rw
42 33 259:3 / /mnt rw - ext4 /dev/sda1 rw
43 33 0:60 / /mnt rw - tmpfs tmpfs rw
"""


def test_hephaistos_home_holds_everything(tmp_path: Path) -> None:
    paths = Paths.from_environment({"HEPHAISTOS_HOME": str(tmp_path)})
    key = machine_key()
    assert paths.config_dir == tmp_path
    assert paths.data_dir == tmp_path / "data" / key
    assert paths.state_dir == tmp_path / "state" / key
    assert paths.database == tmp_path / "data" / key / "hephaistos.db"


def test_directories_not_utf8_are_refused(tmp_path: Path, raw: str) -> None:
    """The Desktop gets them through its environment, where Node would replace those bytes."""
    with pytest.raises(NotUTF8Error, match=r"^HEPHAISTOS_HOME .*/raw-\\xff is not UTF-8"):
        Paths.from_environment({"HEPHAISTOS_HOME": str(tmp_path / raw)})
    with pytest.raises(NotUTF8Error, match=r"^the directory .*/raw-\\xff/hephaistos/.* is not"):
        Paths.from_environment({"XDG_DATA_HOME": str(tmp_path / raw)})


def test_xdg_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = Paths.from_environment({})
    key = machine_key()
    assert paths.config_dir == tmp_path / ".config/hephaistos"
    assert paths.data_dir == tmp_path / ".local/share/hephaistos" / key
    assert paths.state_dir == tmp_path / ".local/state/hephaistos" / key


def test_xdg_variables_and_relative_ones_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = Paths.from_environment({"XDG_DATA_HOME": "/local/data", "XDG_STATE_HOME": "relative"})
    assert paths.data_dir == Path("/local/data/hephaistos", machine_key())
    assert paths.state_dir == tmp_path / ".local/state/hephaistos" / machine_key()


def test_machine_key_is_the_os_machine_id_else_the_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(paths_module, "os_machine_id", lambda: "4c4c4544")
    assert machine_key() == "4c4c4544"
    monkeypatch.setattr(paths_module, "os_machine_id", lambda: None)
    assert machine_key() == socket.gethostname()


def test_parse_mountinfo() -> None:
    mounts = parse_mountinfo(MOUNTINFO)
    assert mounts[3] == MountInfo(Path("/home/user/my data"), "lustre")
    assert [mount.is_network for mount in mounts] == [False, False, True, True, False, False]


def test_mount_of_takes_deepest_mount() -> None:
    mounts = parse_mountinfo(MOUNTINFO)
    assert mount_of(Path("/usr/bin"), mounts).fstype == "ext4"
    assert mount_of(Path("/home/user/x"), mounts).fstype == "nfs4"
    assert mount_of(Path("/home/user/my data/y"), mounts).fstype == "lustre"
    assert mount_of(Path("/homework"), mounts).fstype == "ext4"


def test_mount_of_takes_later_mount_on_same_point() -> None:
    assert mount_of(Path("/mnt/x"), parse_mountinfo(MOUNTINFO)).fstype == "tmpfs"


def test_paths_text_keeps_paths_not_utf8(tmp_path: Path, raw: str) -> None:
    """One mount so named, anywhere, is no reason to fail finding another."""
    info = tmp_path / "mountinfo"
    info.write_bytes(MOUNTINFO.encode() + b"50 33 0:61 / /mnt/raw-\xff rw - tmpfs tmpfs rw\n")
    mounts = parse_mountinfo(paths_text(info))
    assert mount_of(Path("/mnt/x"), mounts).fstype == "tmpfs"
    assert mount_of(Path(f"/mnt/{raw}/y"), mounts).mount_point == Path(f"/mnt/{raw}")


def test_small_files_not_utf8_read_as_unreadable(tmp_path: Path) -> None:
    (tmp_path / "machine-id").write_bytes(b"\xff\n")
    assert read_stripped(tmp_path / "machine-id") == ""


def test_mount_of_this_machine() -> None:
    assert mount_of(Path("/")).mount_point == Path("/")


def test_absolute_keeps_symlinks_from_pwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.chdir(tmp_path / "link")
    assert absolute(Path("a/../b"), {"PWD": str(tmp_path / "link")}) == tmp_path / "link" / "b"
    assert absolute(Path(), {"PWD": str(tmp_path / "link")}) == tmp_path / "link"


def test_absolute_ignores_stale_pwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert absolute(Path("x"), {"PWD": "/elsewhere"}) == tmp_path.resolve() / "x"
    assert absolute(Path("/a/./b")) == Path("/a/b")


def test_absolute_in_a_deleted_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(MissingDirectoryError, match="no longer exists"):
        absolute(Path("x"))
    assert absolute(Path("/a/./b")) == Path("/a/b")


def test_displayed_keeps_symlinks(tmp_path: Path) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    target = (tmp_path / "real").resolve()
    assert displayed(tmp_path / "link" / "sub", target) == tmp_path / "link"
    assert displayed(tmp_path / "link", target) == tmp_path / "link"


def test_displayed_falls_back_to_target(tmp_path: Path) -> None:
    # A symlink below the target: its levels cannot be removed from the typed path.
    (tmp_path / "real" / "deep" / "er").mkdir(parents=True)
    (tmp_path / "real" / "short").symlink_to(tmp_path / "real" / "deep" / "er")
    target = (tmp_path / "real").resolve()
    assert displayed(tmp_path / "real" / "short", target) == target


def test_shell_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "me"
    monkeypatch.setenv("HOME", str(home))
    assert shell_path(home) == "~"
    assert shell_path(home / "Repos" / "x") == "~/Repos/x"
    assert shell_path(home / "my repo") == "~/'my repo'"
    assert shell_path(Path("/srv/o'clock")) == """'/srv/o'"'"'clock'"""
    assert shell_path(tmp_path / "meet") == str(tmp_path / "meet")


def test_our_directories_are_private(paths: Paths, tmp_path: Path) -> None:
    created = private_directory(paths.data_dir)
    assert stat.S_IMODE(created.stat().st_mode) == PRIVATE_MODE
    assert paths.make_private() == []  # the state directory does not exist yet
    paths.state_dir.mkdir(parents=True)
    paths.state_dir.chmod(0o755)
    assert paths.make_private() == [paths.state_dir]
    assert stat.S_IMODE(paths.state_dir.stat().st_mode) == PRIVATE_MODE

    elsewhere = tmp_path / "local disk"
    elsewhere.mkdir(mode=0o750)
    linked = tmp_path / "linked"
    linked.symlink_to(elsewhere)
    assert make_private(linked)  # followed
    assert stat.S_IMODE(elsewhere.stat().st_mode) == PRIVATE_MODE


def test_another_users_directory_is_refused(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    private_directory(paths.data_dir)
    monkeypatch.setattr(os, "getuid", lambda: 4321)  # as if another user held the directory
    with pytest.raises(ForeignDirectoryError, match="belongs to another user"):
        paths.make_private()


def test_code_directory_is_this_checkout() -> None:
    directory, checkout = code_directory()
    assert checkout
    assert (directory / "src" / "hephaistos" / "core" / "utils" / "paths.py").is_file()


def test_tree_size_counts_files_below_without_links(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"x" * 10)
    (tmp_path / "sub" / "deeper").mkdir(parents=True)
    (tmp_path / "sub" / "deeper" / "b").write_bytes(b"x" * 5)
    (tmp_path / "link").symlink_to(tmp_path / "a")
    (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)
    assert tree_size(tmp_path) == 15
    assert tree_size(tmp_path / "gone") == 0


def test_stat_or_none_says_what_is_at_a_path(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    info = stat_or_none(tmp_path)
    assert info is not None
    assert stat.S_ISDIR(info.st_mode)
    for nothing in ("gone", "file/below", "loop", "null\0byte"):
        assert stat_or_none(tmp_path / nothing) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root may search any directory")
def test_stat_or_none_raises_where_it_cannot_tell(tmp_path: Path) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o600)  # readable, but not searchable
    try:
        with pytest.raises(PermissionError):
            stat_or_none(closed / "inside")
    finally:
        closed.chmod(0o700)


def test_written_atomically_with_its_mode_from_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "secret"
    target.write_text("old\n", encoding="utf-8")
    seen: list[tuple[int, str]] = []  # the mode of each new file, and the old content then
    replace = Path.replace

    def replaced(self: Path, to: Path) -> Path:
        seen.append((stat.S_IMODE(self.stat().st_mode), target.read_text(encoding="utf-8")))
        return replace(self, to)

    monkeypatch.setattr(Path, "replace", replaced)
    write_atomically(target, "new\n", mode=0o600)
    assert (target.read_text(encoding="utf-8"), seen) == ("new\n", [(0o600, "old\n")])
    write_atomically(target, b"bytes")
    umask = os.umask(0)
    os.umask(umask)
    assert (target.read_bytes(), seen[1]) == (b"bytes", (0o666 & ~umask, "new\n"))
    assert [path.name for path in tmp_path.iterdir()] == ["secret"]


def test_written_atomically_leaves_nothing_where_it_fails(tmp_path: Path) -> None:
    (tmp_path / "directory").mkdir()
    with pytest.raises(IsADirectoryError):
        write_atomically(tmp_path / "directory", "x")
    assert [path.name for path in tmp_path.iterdir()] == ["directory"]


def test_written_atomically_without_replacing(tmp_path: Path) -> None:
    target = tmp_path / "secret"
    write_atomically(target, "first\n", mode=0o600, replace=False)
    with pytest.raises(FileExistsError):
        write_atomically(target, "second\n", replace=False)
    assert target.read_text(encoding="utf-8") == "first\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [path.name for path in tmp_path.iterdir()] == ["secret"]
