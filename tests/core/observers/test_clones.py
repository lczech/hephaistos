import dataclasses
import os
import shutil
from pathlib import Path

import pytest

from hephaistos.core import config
from hephaistos.core.db.sessions import read_session, write_session
from hephaistos.core.events import subjects
from hephaistos.core.events.kinds import Priority
from hephaistos.core.observers import clones as observer
from hephaistos.core.registry import clones, machines, repositories
from hephaistos.core.state import clones as state
from hephaistos.core.state.clones import CloneState
from hephaistos.core.state.worktrees import WorktreeState
from hephaistos.core.utils import git as git_facts
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.paths import Paths
from support import clone, create, foreign_clone, git, needs_git


def _kinds(result: observer.Result) -> list[str]:
    return [event.kind for event in result.events]


def _state(paths: Paths, repo: Path) -> CloneState:
    with read_session(paths) as session:
        return clones.find(session, repo).state


def test_nothing_changed(paths: Paths, repo: Path) -> None:
    observer.observe(paths)  # the first observation starts reading the reflogs
    before = _state(paths, repo)
    result = observer.observe(paths)
    assert (result.events, result.observed, result.skipped, result.updated) == ([], 1, 0, 0)
    after = _state(paths, repo)
    assert after.observed_at > before.observed_at
    assert after == dataclasses.replace(before, observed_at=after.observed_at)


def test_status_changes_update_state_without_events(paths: Paths, repo: Path) -> None:
    (repo / "new").write_text("x", encoding="utf-8")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "ahead")
    result = observer.observe(paths)
    assert (result.events, result.updated) == ([], 1)
    after = _state(paths, repo)
    assert (after.untracked, after.ahead, after.behind, after.upstream) == (1, 1, 0, "origin/main")


def test_branches_and_remotes(paths: Paths, repo: Path) -> None:
    git(repo, "branch", "feature")
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.branch_created"]
    assert result.events[0].payload["branch"] == "feature"
    assert result.events[0].priority == Priority.NORMAL

    git(repo, "branch", "--delete", "feature")
    git(repo, "remote", "set-url", "origin", "git@host:me/proj.git")
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.branch_deleted", "clone.remotes_changed"]
    assert result.events[1].payload == {
        "origin": {"old": str(repo.parent / "origin"), "new": "git@host:me/proj.git"}
    }


def test_missing_keeps_the_last_known_state_then_found(paths: Paths, repo: Path) -> None:
    git(repo, "switch", "--quiet", "--create", "feature")
    observer.observe(paths)
    moved = repo.rename(repo.parent / "moved")
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.missing"]
    assert result.events[0].priority == Priority.HIGH
    missing = _state(paths, repo)
    assert (missing.present, missing.branch) == (False, "feature")
    assert observer.observe(paths).events == []

    moved.rename(repo)
    assert _kinds(observer.observe(paths)) == ["clone.found"]
    assert _state(paths, repo).present


def test_directory_without_repository_is_missing(paths: Paths, repo: Path) -> None:
    shutil.rmtree(repo / ".git")
    assert _kinds(observer.observe(paths)) == ["clone.missing"]


def test_repository_gone_inside_another_is_missing(
    paths: Paths, repo: Path, tmp_path: Path
) -> None:
    git(tmp_path, "init", "--quiet")  # e.g. a home directory kept in git
    observer.observe(paths)
    shutil.rmtree(repo / ".git")
    assert _kinds(observer.observe(paths)) == ["clone.missing"]
    assert not _state(paths, repo).present


def test_path_now_a_worktree_fails(paths: Paths, repo: Path, tmp_path: Path) -> None:
    observer.observe(paths)
    shutil.rmtree(repo)
    other = create(tmp_path / "other")
    git(other, "worktree", "add", "--quiet", str(repo))
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.failed"]
    assert result.events[0].payload["error"] == f"it is now a worktree of {other}"


def test_other_repository_at_the_path_fails(paths: Paths, repo: Path) -> None:
    shutil.rmtree(repo)
    create(repo)
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.failed"]
    assert "shares no history" in result.events[0].payload["error"]
    assert _state(paths, repo).error is not None


def test_other_repository_at_the_path_keeps_the_last_known_state(paths: Paths, repo: Path) -> None:
    observer.observe(paths)
    known = _state(paths, repo)
    shutil.rmtree(repo)
    create(repo, commits=2)  # whose activity is not this Clone's
    assert _kinds(observer.observe(paths)) == ["clone.failed"]
    assert _kinds(observer.observe(paths)) == []
    failed = _state(paths, repo)
    assert failed.error is not None
    assert (failed.root_commits, failed.head, failed.head_log) == (
        known.root_commits,
        known.head,
        known.head_log,
    )


def test_shallow_clone_deepened(paths: Paths, tmp_path: Path) -> None:
    machines.set_up(paths, "laptop")
    origin = create(tmp_path / "origin", commits=3)
    repo = clone(origin, tmp_path / "repo", depth=1)
    with write_session(paths) as session:
        repositories.register(session, "proj")
        clones.register(session, "proj", clones.inspect(repo))
    observer.observe(paths)
    git(repo, "fetch", "--quiet", "--deepen=1")
    assert observer.observe(paths).events == []
    git(repo, "fetch", "--quiet", "--unshallow")
    assert observer.observe(paths).events == []
    found = _state(paths, repo)
    root = git(origin, "rev-list", "--max-parents=0", "HEAD")
    assert (found.error, found.root_commits) == (None, (root,))


def test_timeout_fails_then_recovers(
    paths: Paths, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=1e-6)
        )
    )
    result = observer.observe(paths)
    config.activate(config.DEFAULTS)
    assert _kinds(result) == ["clone.failed"]
    assert "timed out" in result.events[0].payload["error"]
    [warning] = [record for record in caplog.records if record.levelname == "WARNING"]
    assert warning.getMessage().startswith(f"observing {repo} failed: `git rev-parse` timed out")
    assert warning.exc_info is None
    assert _kinds(observer.observe(paths)) == ["clone.recovered"]


def test_unexpected_error_fails_only_its_clone(
    paths: Paths,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    other = create(tmp_path / "other")
    candidate = clones.inspect(other)
    with write_session(paths) as session:
        repositories.register(session, "other")
        clones.register(session, "other", candidate)
    observer.observe(paths)
    real = git_facts.snapshot

    def broken(location: git_facts.Location) -> git_facts.Snapshot:
        if location.top == repo.resolve():
            raise ValueError("a bug")
        return real(location)

    monkeypatch.setattr(git_facts, "snapshot", broken)
    git(other, "branch", "feature")
    result = observer.observe(paths)
    assert sorted(_kinds(result)) == ["clone.branch_created", "clone.failed"]
    [failed] = [event for event in result.events if event.kind == "clone.failed"]
    assert failed.payload["error"] == "unexpected ValueError: a bug"
    [logged] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert logged.getMessage() == f"observing {repo} failed unexpectedly"
    assert logged.exc_info is not None
    assert logged.exc_info[1] is not None
    assert str(logged.exc_info[1]) == "a bug"
    monkeypatch.setattr(git_facts, "snapshot", real)
    assert _kinds(observer.observe(paths)) == ["clone.recovered"]


def test_only_given_clones(paths: Paths, repo: Path, tmp_path: Path) -> None:
    other = create(tmp_path / "other")
    candidate = clones.inspect(other)
    with write_session(paths) as session:
        repositories.register(session, "other")
        clones.register(session, "other", candidate)
        repo_id = clones.find(session, repo).clone.id
    assert observer.observe(paths).observed == 2
    assert observer.observe(paths, [repo_id]).observed == 1


def test_clones_on_filesystems_of_other_machines_are_left_alone(
    paths: Paths, repo: Path, tmp_path: Path
) -> None:
    """Only the Machine that mounts a Filesystem writes the State of its Clones (ADR 001)."""
    observer.observe(paths)
    peer = foreign_clone(paths, "proj", clone(repo, tmp_path / "peer"))
    shutil.rmtree(tmp_path / "peer")  # missing, were it looked at here
    with read_session(paths) as session:
        [before] = clones.details(session, clone_id=peer.id)
    result = observer.observe(paths)
    assert (result.events, result.observed) == ([], 1)
    with read_session(paths) as session:
        [after] = clones.details(session, clone_id=peer.id)
    assert after.state == before.state


def test_fresher_observation_is_kept(
    paths: Paths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = observer.clone_observation

    def observe_while_another_process_writes(known: observer.Known) -> observer.CloneObservation:
        with write_session(paths) as session:
            clone_id = clones.find(session, known.path).clone.id
            state.update(session, clone_id, git_facts.snapshot(git_facts.locate(known.path)))
        return real(known)

    monkeypatch.setattr(observer, "clone_observation", observe_while_another_process_writes)
    git(repo, "branch", "feature")
    result = observer.observe(paths)
    assert (result.events, result.observed, result.skipped) == ([], 0, 1)
    with read_session(paths) as session:
        kinds = [row[0] for row in session.conn.execute("SELECT kind FROM events")]
    assert kinds.count("clone.branch_created") == 1


def test_clone_unregistered_meanwhile_is_skipped(
    paths: Paths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = observer.clone_observation

    def observe_while_it_is_unregistered(known: observer.Known) -> observer.CloneObservation:
        observed = real(known)
        with write_session(paths) as session:
            clones.unregister(session, clones.find_to_unregister(session, known.path))
        return observed

    monkeypatch.setattr(observer, "clone_observation", observe_while_it_is_unregistered)
    git(repo, "branch", "feature")
    result = observer.observe(paths)
    assert (result.events, result.observed, result.skipped) == ([], 0, 1)
    with read_session(paths) as session:
        kinds = [row[0] for row in session.conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds[-1] == "clone.unregistered"


def test_clone_moved_meanwhile_is_left_alone(
    paths: Paths, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observer.observe(paths)
    real = observer.clone_observation
    moved = tmp_path / "moved"

    def observe_while_the_clone_moves(known: observer.Known) -> observer.CloneObservation:
        repo.rename(moved)
        with read_session(paths) as session:
            planned = clones.moves(session, repo, moved)
        with write_session(paths) as session:
            clones.move(session, planned)
        return real(known)  # at the old path

    with monkeypatch.context() as fault:
        fault.setattr(observer, "clone_observation", observe_while_the_clone_moves)
        result = observer.observe(paths)
        assert (result.events, result.observed, result.skipped) == ([], 0, 1)
    assert observer.observe(paths).events == []
    assert _state(paths, moved).present


def _worktree(paths: Paths, path: Path) -> WorktreeState:
    with read_session(paths) as session:
        worktree = clones.find_checkout(session, path).worktree
    assert worktree is not None
    return worktree


def test_worktree_added_moved_and_removed(paths: Paths, repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "feature"))
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.branch_created", "worktree.added"]
    assert (result.observed, result.worktrees, result.updated) == (1, 1, 2)
    added = result.events[1]
    assert added.payload["branch"] == "feature"
    assert added.payload["clone_id"] == str(_state(paths, repo).clone_id)
    first = _worktree(paths, tmp_path / "feature")
    assert (first.name, first.branch, first.staged) == ("feature", "feature", 0)

    git(repo, "worktree", "move", str(tmp_path / "feature"), str(tmp_path / "moved"))
    (tmp_path / "moved" / "new").write_text("x", encoding="utf-8")
    result = observer.observe(paths)
    assert (_kinds(result), result.updated) == (["worktree.moved"], 1)
    assert result.events[0].payload["path"] == {
        "old": str(tmp_path / "feature"),
        "new": str(tmp_path / "moved"),
    }
    moved = _worktree(paths, tmp_path / "moved")
    assert (moved.id, moved.untracked) == (first.id, 1)

    shutil.rmtree(tmp_path / "moved")
    result = observer.observe(paths)
    assert (_kinds(result), result.updated) == (["worktree.removed"], 1)
    with read_session(paths) as session:
        assert clones.find(session, repo).worktrees == ()
        assert subjects.paths(session, result.events) == {first.id: tmp_path / "moved"}


def test_a_worktree_at_a_path_not_utf8_is_left_alone(
    paths: Paths, repo: Path, tmp_path: Path
) -> None:
    odd = tmp_path / os.fsdecode(b"odd\xff")
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "feature"))
    git(repo, "worktree", "add", "--quiet", "-b", "odd", str(odd))
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.branch_created", "clone.branch_created", "worktree.added"]
    assert result.problems == (
        f"worktree {tmp_path}/odd\\xff skipped: its path is not UTF-8; rename its directory",
    )
    feature = _worktree(paths, tmp_path / "feature")
    git(repo, "worktree", "move", str(tmp_path / "feature"), str(tmp_path / os.fsdecode(b"f\xff")))
    result = observer.observe(paths)
    assert _kinds(result) == []  # the stored Worktree, moved there, stays as it was
    assert _worktree(paths, tmp_path / "feature") == feature
    assert len(result.problems) == 2


def test_a_clone_at_a_path_not_utf8_is_refused(paths: Paths, tmp_path: Path) -> None:
    del paths
    odd = clone(create(tmp_path / "origin"), tmp_path / os.fsdecode(b"odd\xff"))
    with pytest.raises(HephaistosError, match=r"odd\\xff is not UTF-8, as clones need"):
        clones.inspect(odd)


def _second_clone(paths: Paths, tmp_path: Path) -> Path:
    """Another Clone of `proj`, observed in the same passes as `repo`."""
    other = clone(tmp_path / "origin", tmp_path / "other")
    candidate = clones.inspect(other)
    with write_session(paths) as session:
        clones.register(session, "proj", candidate)
    return other


def test_a_branch_not_utf8_fails_its_clone_alone(
    paths: Paths, repo: Path, tmp_path: Path, raw: str
) -> None:
    other = _second_clone(paths, tmp_path)
    observer.observe(paths)
    git(repo, "switch", "--quiet", "--create", raw)
    (other / "new").write_text("x", encoding="utf-8")
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.failed"]
    error = "branch raw-\\xff is not UTF-8; rename it with `git branch -m`"
    assert result.events[0].payload == {"error": error}
    assert (_state(paths, repo).error, _state(paths, repo).branch) == (error, "main")
    assert _state(paths, other).untracked == 1  # the other Clone is recorded all the same
    with pytest.raises(HephaistosError, match=r"^branch raw-\\xff is not UTF-8"):
        clones.inspect(repo)


def test_a_remote_url_not_utf8_fails_its_clone(paths: Paths, repo: Path, raw: str) -> None:
    observer.observe(paths)
    git(repo, "remote", "set-url", "origin", str(repo.parent / raw))
    observer.observe(paths)
    assert _state(paths, repo).error == (
        f"the URL of remote origin {repo.parent}/raw-\\xff is not UTF-8;"
        " set another with `git remote set-url`"
    )
    assert _state(paths, repo).remotes == {"origin": str(repo.parent / "origin")}


def test_a_remote_named_not_utf8_fails_its_clone(paths: Paths, repo: Path, raw: str) -> None:
    observer.observe(paths)
    git(repo, "remote", "add", raw, str(repo.parent / "origin"))
    observer.observe(paths)
    assert _state(paths, repo).error == (
        "remote raw-\\xff is not UTF-8; rename it with `git remote rename`"
    )


def test_an_error_of_git_naming_bytes_not_utf8_is_recorded(
    paths: Paths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As git may write them on stderr, kept by surrogateescape (`test_git`): backslashed."""
    observer.observe(paths)

    def fails(_location: git_facts.Location) -> git_facts.Snapshot:
        raise git_facts.GitError("git status failed: bad object raw-\udcff")

    monkeypatch.setattr(git_facts, "snapshot", fails)
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.failed"]
    assert _state(paths, repo).error == "git status failed: bad object raw-\\xff"


def test_a_worktree_named_not_utf8_by_git_is_left_alone(
    paths: Paths, repo: Path, tmp_path: Path, raw: str
) -> None:
    other = _second_clone(paths, tmp_path)
    observer.observe(paths)
    # git keeps the name of its administrative directory when a Worktree moves.
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / raw))
    git(repo, "worktree", "move", str(tmp_path / raw), str(tmp_path / "feature"))
    (other / "new").write_text("x", encoding="utf-8")
    result = observer.observe(paths)
    assert result.problems == (
        (
            f"worktree {tmp_path}/feature skipped: its name in git, raw-\\xff, is not UTF-8;"
            " remove it with `git worktree remove` and add it again"
        ),
    )
    with read_session(paths) as session:
        assert clones.find(session, repo).worktrees == ()
    assert _state(paths, other).untracked == 1


def test_a_worktree_with_an_upstream_not_utf8_fails_alone(
    paths: Paths, repo: Path, tmp_path: Path, raw: str
) -> None:
    git(repo, "push", "--quiet", "origin", f"main:{raw}")
    git(repo, "fetch", "--quiet", "origin")
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "feature"))
    git(tmp_path / "feature", "branch", "--set-upstream-to", f"origin/{raw}")
    observer.observe(paths)
    error = _worktree(paths, tmp_path / "feature").error
    assert error == (
        "upstream origin/raw-\\xff is not UTF-8; set another with `git branch --set-upstream-to`"
    )
    assert _state(paths, repo).error is None


def test_texts_of_git_not_utf8_are_shown_replaced(paths: Paths, repo: Path, raw: str) -> None:
    observer.observe(paths)
    git(repo, "commit", "--quiet", "--allow-empty", "--message", raw)
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.committed"]
    assert result.events[0].payload["subject"] == "raw-\ufffd"  # as the reflog holds it


def test_pushes_to_a_branch_not_utf8_are_left_out(paths: Paths, repo: Path, raw: str) -> None:
    observer.observe(paths)
    git(repo, "push", "--quiet", "origin", f"main:{raw}")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "more")
    git(repo, "push", "--quiet", "origin", "main:other")
    result = observer.observe(paths)
    assert _kinds(result) == ["clone.committed", "clone.pushed"]
    assert result.problems == (
        f"pushes to origin/raw-\\xff in {repo} not read: its name is not UTF-8",
    )


@needs_git(2, 48)
def test_worktree_with_relative_links_added_and_moved(
    paths: Paths, repo: Path, tmp_path: Path
) -> None:
    relative = ("-c", "worktree.useRelativePaths=true")
    git(repo, *relative, "worktree", "add", "--quiet", "-b", "rel", str(tmp_path / "rel"))
    assert _kinds(observer.observe(paths)) == ["clone.branch_created", "worktree.added"]
    git(repo, *relative, "worktree", "move", str(tmp_path / "rel"), str(tmp_path / "moved"))
    assert _kinds(observer.observe(paths)) == ["worktree.moved"]
    assert _worktree(paths, tmp_path / "moved").name == "rel"


def test_locked_worktree_goes_missing_and_is_found(
    paths: Paths, repo: Path, tmp_path: Path
) -> None:
    usb = tmp_path / "usb"
    git(repo, "worktree", "add", "--quiet", "-b", "usb", str(usb))
    git(repo, "worktree", "lock", "--reason", "on a stick", str(usb))
    observer.observe(paths)
    usb.rename(tmp_path / "away")
    result = observer.observe(paths)
    assert _kinds(result) == ["worktree.missing"]
    with read_session(paths) as session:
        [missing] = clones.find(session, repo).worktrees
    assert (missing.present, missing.lock_reason, missing.staged) == (False, "on a stick", 0)

    (tmp_path / "away").rename(usb)
    assert _kinds(observer.observe(paths)) == ["worktree.found"]


def test_worktree_failed_and_recovered(paths: Paths, repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "feature"))
    observer.observe(paths)
    link = tmp_path / "feature" / ".git"
    text = link.read_text(encoding="utf-8")
    link.write_text("gitdir: /nowhere\n", encoding="utf-8")
    result = observer.observe(paths)
    assert _kinds(result) == ["worktree.failed"]
    assert result.events[0].priority == Priority.HIGH
    assert result.events[0].payload["error"]
    link.write_text(text, encoding="utf-8")
    assert _kinds(observer.observe(paths)) == ["worktree.recovered"]


def test_unexpected_error_fails_only_its_worktree(
    paths: Paths,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in ("broken", "fine"):
        git(repo, "worktree", "add", "--quiet", "-b", name, str(tmp_path / name))
    observer.observe(paths)
    real = git_facts.status

    def broken(top: Path) -> git_facts.Status:
        if top.resolve() == (tmp_path / "broken").resolve():
            raise ValueError("a bug")
        return real(top)

    monkeypatch.setattr(git_facts, "status", broken)
    (tmp_path / "fine" / "new").write_text("x", encoding="utf-8")
    result = observer.observe(paths)
    assert _kinds(result) == ["worktree.failed"]
    assert result.events[0].payload["error"] == "unexpected ValueError: a bug"
    [logged] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert logged.getMessage() == f"observing {tmp_path / 'broken'} failed unexpectedly"
    assert logged.exc_info is not None
    assert _worktree(paths, tmp_path / "fine").untracked == 1
    monkeypatch.setattr(git_facts, "status", real)
    assert _kinds(observer.observe(paths)) == ["worktree.recovered"]


def test_worktrees_of_a_missing_clone_stay(paths: Paths, repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(repo / ".worktrees" / "feature"))
    observer.observe(paths)
    repo.rename(tmp_path / "away")
    assert _kinds(observer.observe(paths)) == ["clone.missing"]
    with read_session(paths) as session:
        [kept] = clones.find(session, repo).worktrees
    assert kept.present


def test_finding_checkouts(paths: Paths, repo: Path, tmp_path: Path) -> None:
    inside = repo / ".worktrees" / "inside"
    git(repo, "worktree", "add", "--quiet", "-b", "inside", str(inside))
    with read_session(paths) as session:
        with pytest.raises(HephaistosError, match="no clone or worktree known"):
            clones.find_checkout(session, tmp_path / "outside")
        assert clones.find_checkout(session, inside).worktree is None  # not observed yet
        assert clones.outdated_clone(session, inside) == clones.find(session, repo)
        assert clones.outdated_clone(session, repo) is None
    git(repo, "worktree", "add", "--quiet", "-b", "outside", str(tmp_path / "outside"))
    with read_session(paths) as session:
        assert clones.find_unobserved(session, tmp_path / "outside").clone.resolved_path == repo
    observer.observe(paths)
    with read_session(paths) as session:
        assert _worktree(paths, inside / "sub").name == "inside"
        assert clones.find(session, tmp_path / "outside").clone.resolved_path == repo
        assert clones.find_checkout(session, repo).worktree is None
    with read_session(paths) as session, pytest.raises(HephaistosError, match="in a worktree"):
        clones.find_to_unregister(session, tmp_path / "outside")
