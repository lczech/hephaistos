from pathlib import Path

from hephaistos.desktop import apparmor

ELECTRON = Path("/home/me/my repos/hephaistos/gui/node_modules/electron/dist/electron")


def test_needed_where_user_namespaces_are_restricted() -> None:
    assert not apparmor.needed()  # no such setting
    apparmor.RESTRICTION.write_text("0\n", encoding="utf-8")
    assert not apparmor.needed()
    apparmor.RESTRICTION.write_text("1\n", encoding="utf-8")
    assert apparmor.needed()


def test_the_profile_lets_this_electron_create_user_namespaces() -> None:
    text = apparmor.profile_text(ELECTRON)
    assert f'profile hephaistos-desktop "{ELECTRON}" flags=(unconfined) {{' in text.splitlines()
    assert "  userns," in text.splitlines()
    installed = apparmor.INSTALLED
    assert not apparmor.is_installed(ELECTRON)
    installed.parent.mkdir()
    installed.write_text(text, encoding="utf-8")
    assert apparmor.is_installed(ELECTRON)
    assert not apparmor.is_installed(ELECTRON.with_name("moved"))


def test_a_profile_not_utf8_is_not_ours() -> None:
    apparmor.INSTALLED.parent.mkdir()
    apparmor.INSTALLED.write_bytes(apparmor.profile_text(ELECTRON).encode() + b"# raw-\xff\n")
    assert apparmor.is_installed(ELECTRON)  # comments are ignored, also those not UTF-8
    apparmor.INSTALLED.write_bytes(b"raw-\xff\n")
    assert not apparmor.is_installed(ELECTRON)


def test_an_electron_reached_through_a_link_counts_as_the_linked_one(tmp_path: Path) -> None:
    electron = tmp_path / "main" / "dist" / "electron"
    electron.parent.mkdir(parents=True)
    electron.touch()
    borrowed = tmp_path / "worktree" / "dist"
    borrowed.parent.mkdir()
    borrowed.symlink_to(electron.parent)
    apparmor.INSTALLED.parent.mkdir()
    apparmor.INSTALLED.write_text(apparmor.profile_text(borrowed / "electron"), encoding="utf-8")
    assert f'"{electron.resolve()}"' in apparmor.INSTALLED.read_text(encoding="utf-8")
    assert apparmor.is_installed(electron)
    assert apparmor.is_installed(borrowed / "electron")


def test_only_its_rules_count_not_its_comments() -> None:
    text = apparmor.profile_text(ELECTRON)
    apparmor.INSTALLED.parent.mkdir()
    apparmor.INSTALLED.write_text(
        text.replace("# Written by", "# Once written by"), encoding="utf-8"
    )
    assert apparmor.is_installed(ELECTRON)
    apparmor.INSTALLED.write_text(text.replace("  userns,\n", ""), encoding="utf-8")
    assert not apparmor.is_installed(ELECTRON)


def test_installing_and_removing_take_two_commands_each() -> None:
    source = Path("/home/me/.local/state/x/hephaistos-desktop.apparmor")
    installed = str(apparmor.INSTALLED)
    assert apparmor.commands(source) == [
        ["install", "-m", "644", str(source), installed],
        ["apparmor_parser", "-r", installed],
    ]
    assert apparmor.script(apparmor.commands(Path("/a b/p"))) == (
        f"install -m 644 '/a b/p' {installed} && apparmor_parser -r {installed}"
    )
    assert apparmor.removal_commands() == [
        ["apparmor_parser", "-R", installed],
        ["rm", installed],
    ]
