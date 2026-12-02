from pathlib import Path

from hephaistos.core.utils.installation import Difference
from hephaistos.desktop import entry


def test_the_entry_runs_this_hephaistos_with_its_directories() -> None:
    env = {"HEPHAISTOS_HOME": "/data/scratch", "XDG_DATA_HOME": "", "OTHER": "x"}
    lines = entry.entry_text(Path("/home/me/.local/bin/hephaistos"), env).splitlines()
    assert lines[1:3] == ["[Desktop Entry]", "Type=Application"]
    assert (
        "Exec=env HEPHAISTOS_HOME=/data/scratch /home/me/.local/bin/hephaistos desktop open"
        in lines
    )
    assert "StartupWMClass=hephaistos" in lines
    assert "Icon=hephaistos" in lines


def test_exec_arguments_are_quoted_as_the_specification_asks() -> None:
    # The escapes of a string value come first, so the backslashes of the quoting are doubled.
    path = Path('/opt/my "tools" $x\\y/50%/hephaistos')
    lines = entry.entry_text(path, {}).splitlines()
    assert r'Exec="/opt/my \\"tools\\" \\$x\\\\y/50%%/hephaistos" desktop open' in lines


def test_installs_and_removes_its_files(tmp_path: Path) -> None:
    files = entry.Files.from_environment({"XDG_DATA_HOME": str(tmp_path)})
    assert files.entry == tmp_path / "applications" / "hephaistos.desktop"
    icon = tmp_path / "icon.svg"
    icon.write_text("<svg/>", encoding="utf-8")
    assert entry.install(files, "text", icon)
    assert not entry.install(files, "text", icon)
    assert entry.install(files, "other", icon)
    assert files.icon.read_text(encoding="utf-8") == "<svg/>"
    assert entry.uninstall(files)
    assert not entry.uninstall(files)


def test_another_command_means_another_installation(tmp_path: Path) -> None:
    files = entry.Files.from_environment({"XDG_DATA_HOME": str(tmp_path)})
    mine = entry.entry_text(Path("/bin/hephaistos"), {})
    assert entry.installation_differences(files, mine) == []
    files.entry.parent.mkdir(parents=True)
    # Changed only by an update of hephaistos: the same installation.
    files.entry.write_text(mine.replace("Comment=", "Comment=old "), encoding="utf-8")
    assert entry.installation_differences(files, mine) == []
    scratch = entry.entry_text(Path("/bin/hephaistos"), {"HEPHAISTOS_HOME": "/scratch"})
    assert entry.installation_differences(files, scratch) == [
        Difference(
            "command",
            "/bin/hephaistos desktop open",
            "env HEPHAISTOS_HOME=/scratch /bin/hephaistos desktop open",
        )
    ]


def test_an_entry_quoted_without_the_string_escapes_is_the_same_installation(
    tmp_path: Path,
) -> None:
    # An entry whose quoting backslashes are not doubled.
    files = entry.Files.from_environment({"XDG_DATA_HOME": str(tmp_path)})
    mine = entry.entry_text(Path('/opt/$x "y"/hephaistos'), {})
    files.entry.parent.mkdir(parents=True)
    files.entry.write_text(mine.replace("\\\\", "\\"), encoding="utf-8")
    assert files.entry.read_text(encoding="utf-8") != mine
    assert entry.installation_differences(files, mine) == []


def test_an_entry_not_utf8_is_another_installation(tmp_path: Path) -> None:
    files = entry.Files.from_environment({"XDG_DATA_HOME": str(tmp_path)})
    files.entry.parent.mkdir(parents=True)
    files.entry.write_bytes(b"[Desktop Entry]\nExec=/bin/raw-\xff desktop open\n")
    mine = entry.entry_text(Path("/bin/hephaistos"), {})
    assert entry.installation_differences(files, mine) == [
        Difference("command", "/bin/raw-\ufffd desktop open", "/bin/hephaistos desktop open")
    ]
