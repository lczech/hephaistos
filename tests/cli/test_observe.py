import dataclasses
import re
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hephaistos.cli.clone import status_fields, status_text
from hephaistos.cli.main import app
from hephaistos.core.observers import clones as observer
from hephaistos.core.state.checkouts import CheckoutState
from hephaistos.core.utils.ids import Timestamp
from support import cli_json, clone, create, git

runner = CliRunner()


@pytest.fixture
def repo(paths: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A set-up Machine with Clone `repo` of Repository `proj`, as the working directory."""
    del paths
    runner.invoke(app, ["setup", "--name", "laptop"])
    runner.invoke(app, ["repo", "register", "proj"])
    repo = clone(create(tmp_path / "origin"), tmp_path / "repo")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PWD", str(repo))
    runner.invoke(app, ["clone", "register", "--repo", "proj"])
    return repo


@pytest.mark.usefixtures("repo")
def test_no_changes() -> None:
    result = runner.invoke(app, ["observe"])
    assert result.exit_code == 0, result.output
    assert result.output == "No changes (1 clone observed)\n"
    assert runner.invoke(app, ["observe", "clones"]).output == "No changes (1 clone observed)\n"


def test_events_are_listed(repo: Path) -> None:
    git(repo, "branch", "feature")
    result = runner.invoke(app, ["observe", "--clone", "."])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == [
        "id",
        "recorded",
        "priority",
        "kind",
        "repository",
        "machine",
        "subject",
        "summary",
    ]
    start = git(repo, "rev-parse", "--short=7", "HEAD")
    assert lines[1].split()[1:] == [
        "now",
        "normal",
        "clone.branch_created",
        "proj",
        "laptop",
        str(repo),
        "feature",
        "from",
        start,
    ]
    [event] = cli_json("event", "list", "-n", "1")
    assert event["payload"]["branch"] == "feature"


def test_refresh(repo: Path) -> None:
    (repo / "new").write_text("x", encoding="utf-8")
    listed = runner.invoke(app, ["clone", "list"]).output.splitlines()[1]
    assert listed.split()[2] == "clean"
    listed = runner.invoke(app, ["clone", "list", "--refresh"]).output.splitlines()[1]
    assert listed.split()[2] == "?1"

    git(repo, "branch", "feature")
    shown = runner.invoke(app, ["clone", "show", "--refresh"]).output
    fields = [re.split(r"\s{2,}", line, maxsplit=1) for line in shown.splitlines()]
    for field in (["status", "?1"], ["upstream", "origin/main"], ["branches", "feature, main"]):
        assert field in fields
    assert cli_json("clone", "show")["untracked"] == 1


BASE = CheckoutState(
    observed_at=Timestamp(0),
    observed_by=uuid.UUID(int=0),
    present=True,
    error=None,
    head=None,
    branch="main",
    upstream="origin/main",
    ahead=0,
    behind=0,
    staged=0,
    unstaged=0,
    untracked=0,
    unmerged=0,
    head_log=None,
)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "clean"),
        ({"staged": 2, "unstaged": 3, "untracked": 1, "unmerged": 1}, "+2 ~3 ?1 !1"),
        ({"ahead": 1, "behind": 2}, "↑1 ↓2"),
        ({"upstream": None, "ahead": None, "behind": None}, "clean"),
        ({"staged": None, "unstaged": None, "untracked": None, "unmerged": None}, "bare"),
        ({"present": False, "staged": 2}, "missing"),
        ({"error": "broken"}, "failed"),
    ],
)
def test_status_text(changes: dict[str, object], expected: str) -> None:
    assert status_text(dataclasses.replace(BASE, **changes)) == expected


def test_status_fields_name_the_counts_as_git_status_does() -> None:
    """Its headings: "Changes not staged for commit", "Unmerged paths"."""
    state = dataclasses.replace(BASE, staged=2, unstaged=3, untracked=1, unmerged=1)
    fields = dict(status_fields(state))
    assert {key: fields[key] for key in ("staged", "unstaged", "untracked", "unmerged")} == {
        "staged": "2",
        "unstaged": "3",
        "untracked": "1",
        "unmerged": "1",
    }


def test_says_why_clones_were_skipped(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = observer.clone_observation

    def unregistered_meanwhile(known: observer.Known) -> observer.CloneObservation:
        assert runner.invoke(app, ["clone", "unregister", str(repo)]).exit_code == 0
        return real(known)

    monkeypatch.setattr(observer, "clone_observation", unregistered_meanwhile)
    result = runner.invoke(app, ["observe"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1] == (
        "1 clone skipped: moved, unregistered or observed by another process meanwhile"
    )
