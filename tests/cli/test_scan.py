import dataclasses
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hephaistos.cli import tty
from hephaistos.cli.main import app
from hephaistos.core import config
from hephaistos.core.utils.errors import HephaistosError
from support import clone, create, git

runner = CliRunner()


@pytest.fixture
def root(paths: object, tmp_path: Path) -> Path:
    """A set-up Machine, and a directory with clones of two projects, one with a Worktree."""
    del paths
    runner.invoke(app, ["setup", "--name", "laptop"])
    root = tmp_path / "Repos"
    first = create(root / "proj", origin="git@host:me/proj.git")
    git(first, "worktree", "add", "--quiet", str(root / "proj-feature"))
    create(root / "other")
    create(root / "org" / "other")
    clone(first, root / "copy")
    return root


def _lines(*args: str, input: str | None = None) -> list[str]:  # noqa: A002 - as CliRunner names it
    result = runner.invoke(app, ["scan", *args], input=input)
    assert result.exit_code == 0, result.output
    return result.output.splitlines()


def test_plan_needs_a_terminal_or_yes(root: Path) -> None:
    result = runner.invoke(app, ["scan", str(root)])
    assert isinstance(result.exception, HephaistosError)
    assert str(result.exception).startswith("this command asks for confirmation only")
    lines = result.output.splitlines()
    assert [line.split()[:3] for line in lines[:5]] == [
        ["path", "action", "repository"],
        [str(root / "copy"), "new", "proj"],
        [str(root / "org" / "other"), "skip", "-"],
        [str(root / "other"), "skip", "-"],
        [str(root / "proj"), "join", "proj"],
    ]
    assert "To register the skipped ones by hand:" in lines
    assert f"  hephaistos clone register {root / 'other'} --repo <name>" in lines
    assert lines[-1] == "Not listed: 1 worktree of a clone above (-v lists them)"


def test_verbose_lists_everything(root: Path) -> None:
    result = runner.invoke(app, ["scan", str(root), "-v"])
    rows = [line.split()[:2] for line in result.output.splitlines()[1:7]]
    assert [str(root / "proj-feature"), "worktree"] in rows
    assert "Not listed" not in result.output


def test_register_with_yes_then_nothing_to_register(root: Path) -> None:
    lines = _lines(str(root), "--yes")
    assert lines[-1] == "Registered 2 clones (1 new repository)"
    lines = _lines(str(root), "--yes")
    assert lines[-1] == "Nothing to register"
    result = runner.invoke(app, ["clone", "list"])
    assert len(result.output.splitlines()) == 3


def test_register_after_asking(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tty, "interactive", lambda: True)
    lines = _lines(str(root / "org"), input="\n")
    assert lines[-2:] == [
        "Register 1 clone (1 new repository)? [Y/n]: ",
        "Registered 1 clone (1 new repository)",
    ]
    result = runner.invoke(app, ["scan", str(root / "proj")], input="n\n")
    assert result.exit_code == 1
    assert "Added" not in result.output


def test_a_clone_at_a_path_not_utf8_is_skipped(root: Path) -> None:
    odd = clone(root / "proj", root / os.fsdecode(b"odd\xff"))
    result = runner.invoke(app, ["scan", str(root), "-v", "--yes"])
    assert result.exit_code == 0, result.output
    [row] = [line for line in result.output.splitlines() if "odd" in line]
    assert row.split()[:2] == [f"{root}/odd\\xff", "skip"]
    assert "is not UTF-8, as clones need; rename its directory" in row
    result = runner.invoke(app, ["clone", "register", str(odd), "--yes"])
    assert result.exit_code == 1
    assert str(result.exception).endswith("is not UTF-8, as clones need; rename its directory")


@pytest.mark.usefixtures("root")
def test_nothing_found(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _lines(str(empty)) == [f"No git clones found under {empty} (depth 3)"]
    config.activate(dataclasses.replace(config.DEFAULTS, scan=config.Scan(depth=1)))
    assert _lines(str(empty)) == [f"No git clones found under {empty} (depth 1)"]
    assert _lines(str(empty), "-d", "0") == [f"No git clones found under {empty} (depth 0)"]


def test_new_worktree_is_observed(root: Path) -> None:
    _lines(str(root), "--yes")
    git(root / "proj", "worktree", "add", "--quiet", str(root / "proj-fix"))
    lines = _lines(str(root), "--yes")
    assert lines[-1] == "Observed 1 new worktree"
    result = runner.invoke(app, ["worktree", "list"])
    assert "proj-fix" in result.output


def test_import_history_counts_only_what_the_reflogs_held(tmp_path: Path) -> None:
    runner.invoke(app, ["setup", "--name", "laptop"])
    root = tmp_path / "Repos"
    first = create(root / "a", commits=2)
    git(first, "worktree", "add", "--quiet", str(root / "a-side"))  # added now: not history
    create(root / "b", commits=2)
    lines = _lines(str(root), "--yes", "--import-history")
    assert lines[-1].endswith("; imported 4 events of their history")
    committed = runner.invoke(app, ["event", "list", "--kind", "clone.committed"]).output
    assert len(committed.splitlines()) == 1 + 4  # with the header


def test_a_clone_on_a_branch_not_utf8_is_skipped(root: Path, raw: str) -> None:
    odd = clone(root / "proj", root / "odd")
    git(odd, "switch", "--quiet", "--create", raw)
    result = runner.invoke(app, ["scan", str(root), "-v", "--yes"])
    assert result.exit_code == 0, result.output
    [row] = [line for line in result.output.splitlines() if "odd" in line]
    assert row.split()[:2] == [f"{root}/odd", "skip"]
    assert "branch raw-\\xff is not UTF-8; rename it with `git branch -m`" in row
