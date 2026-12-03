import contextlib
import dataclasses
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from hephaistos.core import config
from hephaistos.core.utils import git as git_facts
from hephaistos.core.utils import processes, redaction
from hephaistos.core.utils.git import (
    Entry,
    GitError,
    GitTimeoutError,
    LinkedWorktree,
    NotInRepositoryError,
    branches,
    broken_worktrees,
    is_local,
    locate,
    main_remote,
    normalise_remote,
    parse_status,
    reflog,
    remote_reflogs,
    repository_name,
    shares_history,
    snapshot,
    status,
    superproject,
    without_credentials,
    worktrees,
)
from support import (
    ROOT,
    Reaped,
    clone,
    commit,
    create,
    eventually,
    git,
    needs_git,
    process_state,
    shell_script,
    submodule,
)


def test_locate_from_a_subdirectory_through_a_symlink(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    (repo / "sub").mkdir()
    (tmp_path / "link").symlink_to(repo)
    location = locate(tmp_path / "link" / "sub")
    assert location.top == repo.resolve()
    assert location.main is None


def test_locate_bare(tmp_path: Path) -> None:
    bare = clone(create(tmp_path / "repo"), tmp_path / "bare.git", bare=True)
    (bare / "refs").mkdir(exist_ok=True)
    location = locate(bare / "refs")
    assert location.top == bare.resolve()
    assert location.bare
    assert not locate(tmp_path / "repo").bare


def test_locate_worktree_names_its_main(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    git(repo, "worktree", "add", "--quiet", str(tmp_path / "wt"))
    location = locate(tmp_path / "wt")
    assert location.top == (tmp_path / "wt").resolve()
    assert location.main == repo.resolve()


def test_locate_worktree_of_bare(tmp_path: Path) -> None:
    bare = clone(create(tmp_path / "repo"), tmp_path / "bare.git", bare=True)
    git(bare, "worktree", "add", "--quiet", str(tmp_path / "wt"))
    assert locate(tmp_path / "wt").main == bare.resolve()


def test_locate_outside_any_repository(tmp_path: Path) -> None:
    with pytest.raises(GitError, match="not in a git repository"):
        locate(tmp_path)


def test_superproject(tmp_path: Path) -> None:
    outer = create(tmp_path / "outer")
    lib = submodule(create(tmp_path / "lib"), outer, "lib")
    create(outer / "nested")  # inside, but not a submodule
    assert superproject(lib) == outer.resolve()
    assert superproject(outer) is None
    assert superproject(outer / "nested") is None
    assert superproject(tmp_path / "lib") is None


def test_locate_inside_git_directory(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    with pytest.raises(GitError, match="inside a git directory"):
        locate(repo / ".git")


def test_snapshot(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo", commits=2, origin="https://user:secret@host.org/a/b.git")
    facts = snapshot(locate(repo))
    assert not facts.bare
    assert facts.head == git(repo, "rev-parse", "HEAD")
    assert facts.branch == "main"
    assert facts.root_commits == (git(repo, "rev-list", "--max-parents=0", "HEAD"),)
    assert facts.remotes == {"origin": "https://host.org/a/b.git"}


def test_snapshot_detached(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    git(repo, "checkout", "--quiet", "--detach")
    assert snapshot(locate(repo)).branch is None


def test_snapshot_without_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    facts = snapshot(locate(repo))
    assert facts.head is None
    assert facts.branch == "main"
    assert facts.root_commits == ()
    assert facts.remotes == {}


def test_root_commits_include_other_branches(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    main_root = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "--quiet", "--orphan", "pages")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "pages")
    assert snapshot(locate(repo)).root_commits == tuple(
        sorted([main_root, git(repo, "rev-parse", "HEAD")])
    )


def test_root_commits_leave_out_where_a_shallow_repository_is_cut_off(tmp_path: Path) -> None:
    source = create(tmp_path / "source", commits=3)
    main_root = git(source, "rev-list", "--max-parents=0", "HEAD")
    git(source, "checkout", "--quiet", "--orphan", "pages")
    pages_root = commit(source, "pages")
    git(source, "checkout", "--quiet", "main")
    repo = clone(source, tmp_path / "repo", depth=1)
    assert snapshot(locate(repo)).root_commits == ()
    git(repo, "fetch", "--quiet", "origin", "pages:refs/remotes/origin/pages")  # in full
    assert snapshot(locate(repo)).root_commits == (pages_root,)
    git(repo, "fetch", "--quiet", "--unshallow")
    assert snapshot(locate(repo)).root_commits == tuple(sorted([main_root, pages_root]))


def test_snapshot_of_bare(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    facts = snapshot(locate(clone(repo, tmp_path / "bare.git", bare=True)))
    assert facts.bare
    assert facts.head == git(repo, "rev-parse", "HEAD")
    assert facts.branch == "main"
    assert facts.remotes == {"origin": str(repo)}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/a/b.git", "github.com/a/b"),
        ("https://GitHub.com/a/b/", "github.com/a/b"),
        ("git@github.com:a/b.git", "github.com/a/b"),
        ("ssh://git@github.com:22/a/b.git", "github.com/a/b"),
        ("github.com:a/b", "github.com/a/b"),
        ("/srv/git/b.git", "/srv/git/b"),
        ("file:///srv/git/b.git", "/srv/git/b"),
        ("ssh://git@[::1]:22/a/b.git", "::1/a/b"),
        ("https://host:notaport/a/b?x=1", "host/a/b"),
        ("https://[broken/a/b", "https://[broken/a/b"),
    ],
)
def test_normalise_remote(url: str, expected: str) -> None:
    assert normalise_remote(url) == expected


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("/home/me/Repos/proj", True),
        ("../proj", True),
        ("file:///srv/git/proj.git", True),
        ("git@github.com:me/proj.git", False),
        ("https://github.com/me/proj", False),
        ("ssh://host/srv/proj.git", False),
    ],
)
def test_is_local(url: str, *, local: bool) -> None:
    assert is_local(url) is local


def test_repository_name() -> None:
    assert repository_name("git@github.com:a/hephaistos.git") == "hephaistos"
    assert repository_name("/srv/git/tools/") == "tools"


def test_main_remote() -> None:
    assert main_remote({"fork": "a", "origin": "b"}) == "b"
    assert main_remote({"upstream": "a", "fork": "b"}) == "b"
    assert main_remote({}) is None


STATUS_FIELDS = (
    "# branch.oid 1234",
    "# branch.head main",
    "# branch.upstream origin/main",
    "# branch.ab +2 -1",
    "1 .M N... 100644 100644 100644 abc abc a file.txt",
    "1 A. N... 000000 100644 100644 000 def new.txt",
    "1 MM N... 100644 100644 100644 abc def both.txt",
    "2 R. N... 100644 100644 100644 abc abc R100 new name.txt",
    "old name.txt",
    "u UU N... 100644 100644 100644 100644 a b c conflict.txt",
    "? untracked dir/",
    "",
)


def test_parse_status() -> None:
    parsed = parse_status("\0".join(STATUS_FIELDS))
    assert (parsed.head, parsed.branch) == ("1234", "main")
    assert (parsed.upstream, parsed.ahead, parsed.behind) == ("origin/main", 2, 1)
    assert parsed.entries == (
        Entry("a file.txt", ".", "M"),
        Entry("new.txt", "A", "."),
        Entry("both.txt", "M", "M"),
        Entry("new name.txt", "R", ".", orig_path="old name.txt"),
        Entry("conflict.txt", "U", "U", unmerged=True),
        Entry("untracked dir/", "?", "?"),
    )
    counts = (parsed.staged, parsed.unstaged, parsed.untracked, parsed.unmerged)
    assert counts == (3, 2, 1, 1)


def test_parse_status_without_upstream() -> None:
    parsed = parse_status("# branch.oid (initial)\0# branch.head main\0")
    assert (parsed.head, parsed.branch) == (None, "main")
    assert (parsed.upstream, parsed.ahead, parsed.behind, parsed.entries) == (None, None, None, ())


def test_parse_status_detached() -> None:
    parsed = parse_status("# branch.oid 1234\0# branch.head (detached)\0")
    assert (parsed.head, parsed.branch) == ("1234", None)


def test_status(tmp_path: Path) -> None:
    origin = create(tmp_path / "origin")
    repo = clone(origin, tmp_path / "repo")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "ahead")
    (repo / "staged file").write_text("x", encoding="utf-8")
    git(repo, "add", "staged file")
    (repo / "dir").mkdir()
    (repo / "dir" / "a").write_text("a", encoding="utf-8")
    (repo / "dir" / "b").write_text("b", encoding="utf-8")
    found = status(repo)
    assert (found.upstream, found.ahead, found.behind) == ("origin/main", 1, 0)
    assert (found.staged, found.unstaged, found.untracked, found.unmerged) == (1, 0, 1, 0)


def test_status_with_a_gone_upstream(tmp_path: Path) -> None:
    origin = create(tmp_path / "origin")
    git(origin, "branch", "x")
    repo = clone(origin, tmp_path / "repo")
    git(repo, "switch", "--quiet", "x")
    git(origin, "branch", "--delete", "x")
    git(repo, "fetch", "--quiet", "--prune")
    found = status(repo)
    assert (found.upstream, found.ahead, found.behind) == ("origin/x", None, None)


def test_status_leaves_the_index_alone(tmp_path: Path) -> None:
    """Reading takes no lock that the git of the user would wait for: no stale index refreshed."""
    repo = create(tmp_path / "repo")
    (repo / "file").write_text("x", encoding="utf-8")
    git(repo, "add", "file")
    git(repo, "commit", "--quiet", "--message", "file")
    later = time.time() + 10
    os.utime(repo / "file", (later, later))  # same content, stale stat data in the index
    index = repo / ".git" / "index"
    os.utime(index, (later - 20, later - 20))
    before = index.stat().st_mtime_ns
    assert status(repo).unstaged == 0
    assert index.stat().st_mtime_ns == before
    git(repo, "status", "--porcelain")  # which refreshes it, without GIT_OPTIONAL_LOCKS=0
    assert index.stat().st_mtime_ns != before


def test_branches(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    git(repo, "branch", "feature/x")
    assert branches(repo) == ("feature/x", "main")


def test_timeout(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=1e-6)
        )
    )
    with pytest.raises(GitTimeoutError, match="timed out after 1e-06 s"):
        status(repo)


def test_run_bounded(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    head = git_facts.run(repo, "rev-parse", "HEAD")
    bounded = git_facts.run_bounded(repo, "rev-parse", "HEAD", max_bytes=100)
    assert bounded is not None
    assert (bounded.returncode, bounded.stdout) == (0, head.stdout)
    assert git_facts.run_bounded(repo, "rev-parse", "HEAD", max_bytes=10) is None
    # Output without end: stopped once above the limit, rather than at the timeout.
    started = time.monotonic()
    assert git_facts.run_bounded(repo, "-c", "alias.forever=!yes", "forever", max_bytes=100) is None
    assert time.monotonic() - started < 5


def test_run_bounded_times_out(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.2)
        )
    )
    started = time.monotonic()
    with pytest.raises(GitTimeoutError, match=r"timed out after 0\.2 s"):
        git_facts.run_bounded(repo, "-c", "alias.wait=!sleep 30", "wait", max_bytes=100)
    assert time.monotonic() - started < 5  # what git started was stopped too


def test_read_lines_as_git_writes_them_and_stops_it_when_closed(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo", commits=3)
    lines = list(git_facts.read_lines(repo, "log", "--format=%s"))
    assert lines == git_facts.read(repo, "log", "--format=%s").splitlines()
    # Output without end: stopped once closed, rather than at the timeout.
    started = time.monotonic()
    endless = git_facts.read_lines(repo, "-c", "alias.forever=!yes", "forever")
    with contextlib.closing(endless):
        assert [next(endless) for _ in range(3)] == ["y", "y", "y"]
    assert time.monotonic() - started < 5
    with pytest.raises(GitError, match="failed"):
        list(git_facts.read_lines(repo, "log", "gone"))


def test_read_lines_times_out(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.2)
        )
    )
    started = time.monotonic()
    with pytest.raises(GitTimeoutError, match=r"timed out after 0\.2 s"):
        list(git_facts.read_lines(repo, "-c", "alias.wait=!sleep 30", "wait"))
    assert time.monotonic() - started < 5


def test_not_in_repository(tmp_path: Path) -> None:
    with pytest.raises(NotInRepositoryError):
        locate(tmp_path)


def test_variables_of_another_repository_are_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = create(tmp_path / "other")
    repo = create(tmp_path / "repo")
    git(repo, "worktree", "add", "--quiet", str(tmp_path / "wt"))
    (repo / "new").write_text("x", encoding="utf-8")
    head = git(repo, "rev-parse", "HEAD")
    (tmp_path / "plain").mkdir()
    # As inside a git hook of `other`.
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    assert locate(tmp_path / "wt").main == repo.resolve()
    facts = snapshot(locate(repo))
    assert facts.head == head
    assert facts.status is not None
    assert facts.status.untracked == 1
    with pytest.raises(NotInRepositoryError):
        locate(tmp_path / "plain")


def test_local_variables_are_those_git_lists() -> None:
    listed = set(git(Path(), "rev-parse", "--local-env-vars").split())
    assert listed <= git_facts.LOCAL_VARIABLES


def test_snapshot_status_and_branches(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    (repo / "new").write_text("x", encoding="utf-8")
    facts = snapshot(locate(repo))
    assert facts.branches == ("main",)
    assert facts.status is not None
    assert facts.status.untracked == 1
    assert snapshot(locate(clone(repo, tmp_path / "bare.git", bare=True))).status is None


@pytest.mark.parametrize(
    ("roots", "known", "expected"),
    [(["a"], ["a", "b"], True), (["a"], ["b"], False), ([], ["b"], True), (["a"], [], True)],
)
def test_shares_history(roots: list[str], known: list[str], *, expected: bool) -> None:
    assert shares_history(roots, known) is expected


def test_worktrees(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(repo / ".worktrees" / "feature"))
    git(repo, "worktree", "add", "--quiet", "--detach", str(tmp_path / "detached"))
    git(repo, "worktree", "add", "--quiet", "-b", "usb", str(tmp_path / "usb"))
    git(repo, "worktree", "lock", "--reason", "on a stick", str(tmp_path / "usb"))
    git(repo, "worktree", "add", "--quiet", "-b", "gone", str(tmp_path / "gone"))
    git(repo, "worktree", "lock", str(tmp_path / "gone"))
    git(repo, "worktree", "add", "--quiet", "-b", "moved", str(tmp_path / "before"))
    git(repo, "worktree", "move", str(tmp_path / "before"), str(tmp_path / "after"))
    (tmp_path / "gone").rename(tmp_path / "elsewhere")

    location = locate(repo)
    assert location.common_dir == (repo / ".git").resolve()
    listed = sorted(worktrees(repo, location.common_dir), key=lambda linked: linked.name)
    assert listed == [
        LinkedWorktree("before", tmp_path / "after", head, "moved", None),
        LinkedWorktree("detached", tmp_path / "detached", head, None, None),
        LinkedWorktree("feature", repo / ".worktrees" / "feature", head, "feature", None),
        LinkedWorktree("gone", tmp_path / "gone", head, "gone", ""),
        LinkedWorktree("usb", tmp_path / "usb", head, "usb", "on a stick"),
    ]


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_a_worktree_on_an_unborn_branch_has_no_head(tmp_path: Path, object_format: str) -> None:
    repo = create(tmp_path / "repo", object_format=object_format)
    git(repo, "worktree", "add", "--quiet", "-b", "feature", str(tmp_path / "feature"))
    git(tmp_path / "feature", "checkout", "--quiet", "--orphan", "pages")
    [linked] = worktrees(repo, locate(repo).common_dir)
    assert (linked.head, linked.branch) == (None, "pages")


@pytest.mark.parametrize("end", ["\r", "\u2028"])  # line ends to `splitlines`, not to git
def test_paths_with_a_line_end_other_than_lf_come_back_as_they_are(
    tmp_path: Path, end: str
) -> None:
    repo = create(tmp_path / f"repo{end}main")
    odd = tmp_path / f"a{end}b"
    git(repo, "worktree", "add", "--quiet", "-b", "odd", str(odd))
    [linked] = worktrees(repo, locate(repo).common_dir)
    assert linked.path == odd
    assert (locate(odd).top, locate(odd).main) == (odd, repo)
    assert git_facts.run(repo, "hash-object", "--stdin", stdin="x\r\n").returncode == 0


def test_broken_worktrees(tmp_path: Path) -> None:
    repo = create(tmp_path / "old")
    for name in ("inside", "locked"):
        git(repo, "worktree", "add", "--quiet", str(repo / ".worktrees" / name))
    git(repo, "worktree", "lock", str(repo / ".worktrees" / "locked"))
    git(repo, "worktree", "add", "--quiet", str(tmp_path / "outside"))
    location = locate(repo)
    assert broken_worktrees(repo, location.common_dir) == ()

    moved = repo.rename(tmp_path / "new")
    location = locate(moved)
    broken = broken_worktrees(moved, location.common_dir)
    assert sorted(linked.name for linked in broken) == ["inside", "outside"]
    git(moved, "worktree", "repair", str(moved / ".worktrees" / "inside"))
    assert broken_worktrees(moved, location.common_dir) == ()


@needs_git(2, 48)
def test_worktrees_with_relative_links(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    relative = ("-c", "worktree.useRelativePaths=true")
    git(repo, *relative, "worktree", "add", "--quiet", "-b", "rel", str(tmp_path / "rel"))
    link = (repo / ".git" / "worktrees" / "rel" / "gitdir").read_text(encoding="utf-8").strip()
    assert not Path(link).is_absolute()
    location = locate(tmp_path / "rel")
    assert location.main == repo.resolve()
    [linked] = worktrees(repo, location.common_dir)
    assert (linked.name, linked.path, linked.branch) == ("rel", tmp_path / "rel", "rel")


def test_worktrees_of_bare(tmp_path: Path) -> None:
    bare = clone(create(tmp_path / "repo"), tmp_path / "bare.git", bare=True)
    git(bare, "worktree", "add", "--quiet", str(tmp_path / "main"), "main")
    location = locate(bare)
    assert location.common_dir == bare.resolve()
    [linked] = worktrees(bare, location.common_dir)
    assert (linked.name, linked.branch) == ("main", "main")


def test_locate_worktree_common_dir(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    git(repo, "worktree", "add", "--quiet", "-b", "x", str(tmp_path / "wt"))
    assert locate(tmp_path / "wt").common_dir == (repo / ".git").resolve()


def test_reflog(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo", commits=2)
    git(repo, "switch", "--quiet", "--create", "feature")
    first, second = git(repo, "rev-list", "--reverse", "HEAD").split()
    entries = reflog(repo)
    assert [(entry.ref, entry.old, entry.new) for entry in entries] == [
        ("HEAD", second, second),
        ("HEAD", first, second),
        ("HEAD", None, first),
    ]
    assert entries[0].message == "checkout: moving from main to feature"
    assert entries[0].at.tzinfo is not None
    assert [entry.old for entry in reflog(repo, limit=2)] == [second, None]
    assert reflog(repo, "refs/heads/feature")[0].message == "branch: Created from HEAD"


def test_remote_reflogs(tmp_path: Path) -> None:
    origin = clone(create(tmp_path / "source"), tmp_path / "origin.git", bare=True)
    repo = clone(origin, tmp_path / "repo")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "ahead")
    git(repo, "push", "--quiet", "origin", "main")
    pushed = next(entry for entry in remote_reflogs(repo) if entry.message == "update by push")
    assert (pushed.ref, pushed.new) == ("refs/remotes/origin/main", git(repo, "rev-parse", "HEAD"))
    assert remote_reflogs(create(tmp_path / "alone")) == []


def test_remote_reflogs_leave_out_remote_heads(tmp_path: Path) -> None:
    origin = clone(create(tmp_path / "source"), tmp_path / "origin.git", bare=True)
    repo = clone(origin, tmp_path / "repo")
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "ahead")
    git(repo, "push", "--quiet", "origin", "main")
    git(repo, "remote", "set-head", "origin", "main")
    listed = remote_reflogs(repo)
    assert {entry.ref for entry in listed} == {"refs/remotes/origin/main"}
    # Emptied, a symref's reflog lists its target's entries under its own name.
    git(repo, "reflog", "expire", "--expire=now", "refs/remotes/origin/HEAD")
    assert remote_reflogs(repo) == listed
    # Without one, its target's entries come a second time, under the target's name.
    git(repo, "remote", "set-head", "origin", "--delete")
    head = "refs/remotes/origin/HEAD"
    git(repo, "-c", "core.logAllRefUpdates=false", "symbolic-ref", head, "refs/remotes/origin/main")
    assert remote_reflogs(repo) == listed


def test_git_calls_are_logged_at_debug_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    repo = create(tmp_path / "repo")
    for name in git_facts.LOCAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    # Logged once per process: forget that it was.
    git_facts._log_ignored_variables.cache_clear()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    git_facts.locate(repo)
    with pytest.raises(git_facts.GitError):
        git_facts.reflog(repo, "refs/heads/none")
    ignored, located, failed = caplog.records
    assert ignored.getMessage() == "ignoring git's variables GIT_DIR"
    assert located.getMessage().startswith("git rev-parse --is-bare-repository")
    assert vars(located)["dir"] == repo
    assert vars(located)["exit_code"] == 0
    assert "stderr" not in vars(located)
    assert vars(failed)["exit_code"] != 0
    assert vars(failed)["stderr"]


def test_describe(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo", commits=0)
    assert git_facts.describe(repo) is None  # no commit yet
    (repo / "file").write_text("one", encoding="utf-8")
    git(repo, "add", "file")
    git(repo, "commit", "--quiet", "--message", "one")
    short = git(repo, "rev-parse", "--short", "HEAD")
    assert git_facts.describe(repo) == short
    (repo / "file").write_text("two", encoding="utf-8")
    assert git_facts.describe(repo) == f"{short}-dirty"


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("refs/heads/task/suites", "the branch task/suites"),
        ("refs/tags/v1.2", "the tag v1.2"),
        ("refs/remotes/origin/x", "the remote-tracking branch origin/x"),
        ("1a2b3c4d5e6f", "commit 1a2b3c4"),
        ("HEAD~99", "revision 'HEAD~99'"),
    ],
)
def test_missing_revision_text(tmp_path: Path, name: str, said: str) -> None:
    repo = create(tmp_path / "repo")
    assert git_facts.commit(repo, name) is None
    assert git_facts.missing_revision_text(repo, name) == (
        f"{said} does not exist in this clone (git: fatal: Needed a single revision)"
    )


def test_a_timed_out_git_is_asked_to_stop_before_it_is_killed(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    # As git stopping: told by SIGTERM, on which it removes its lock files.
    stops = "!trap 'touch stopped; exit 1' TERM; sleep 30 & wait"
    with pytest.raises(GitTimeoutError):
        git_facts.run(repo, "-c", f"alias.stops={stops}", "stops", timeout=0.5)
    assert (repo / "stopped").exists()
    for read in (
        lambda: git_facts.run_bounded(repo, "-c", f"alias.stops={stops}", "stops", max_bytes=10),
        lambda: list(git_facts.read_lines(repo, "-c", f"alias.stops={stops}", "stops")),
    ):
        (repo / "stopped").unlink()
        config.activate(
            dataclasses.replace(
                config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.5)
            )
        )
        with pytest.raises(GitTimeoutError):
            read()
        assert (repo / "stopped").exists()


#: An alias whose shell ignores SIGTERM, as does the `sleep` it starts, whose pid it writes to
#: `child`, then waits for: what git started outlives git unless killed with it.
STAYS = "alias.stays=!trap '' TERM; sleep 30 & echo $! > child; wait"


def _child(repo: Path, reaped: Reaped) -> int:
    """The pid that the alias STAYS wrote, held to be killed after the test, whatever it did."""
    pid = int(
        eventually(
            lambda: (repo / "child").exists() and (repo / "child").read_text(encoding="utf-8")
        )
    )
    reaped.append(pid)
    return pid


def _ended(pid: int) -> bool:
    """Whether the process `pid` ended, within a few seconds: a zombie, or gone once reaped."""
    return eventually(lambda: process_state(pid) in {"", "Z"})


def test_a_timed_out_git_that_does_not_stop_is_killed_with_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """What git started is killed too, not left running once git ended."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    started = time.monotonic()
    with pytest.raises(GitTimeoutError):
        git_facts.run(repo, "-c", STAYS, "stays", timeout=0.5)
    assert time.monotonic() - started < 5
    assert _ended(_child(repo, reaped))


def test_what_git_leaves_as_it_stops_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """git and its alias end on SIGTERM; what the alias started ignores it, and is killed."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    leaves = "alias.leaves=!sh -c \"trap '' TERM; echo \\$\\$ > child; exec sleep 30\" & wait"
    with pytest.raises(GitTimeoutError):
        git_facts.run(repo, "-c", leaves, "leaves", timeout=0.5)
    assert _ended(_child(repo, reaped))


def test_an_interrupted_git_is_stopped_with_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """Ctrl+C reaches this process, not git in its own session: so git is stopped here."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    children: list[int] = []

    def interrupted(*_: object, **__: object) -> None:
        children.append(_child(repo, reaped))
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        git_facts.run(repo, "-c", STAYS, "stays")
    assert _ended(children[0])


def test_a_reading_left_early_stops_git_with_its_group(tmp_path: Path, reaped: Reaped) -> None:
    repo = create(tmp_path / "repo")
    writes = "alias.writes=!trap '' TERM; sleep 30 & echo $! > child; yes"
    lines = git_facts.read_lines(repo, "-c", writes, "writes")
    with contextlib.closing(lines):
        assert next(lines) == "y"
        child = _child(repo, reaped)
    assert _ended(child)


def test_no_git_starts_once_this_process_is_stopping(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    processes.stop_all()
    with pytest.raises(GitError, match="cannot run git: this process is stopping"):
        git_facts.run(repo, "status")
    with pytest.raises(GitError, match="this process is stopping"):
        list(git_facts.read_lines(repo, "log"))
    with pytest.raises(GitError, match="this process is stopping"):
        git_facts.run_bounded(repo, "log", max_bytes=10)


def test_a_timed_out_reading_that_does_not_stop_is_killed_with_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """What git started holds the output open too, unless killed along with it."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.5)
        )
    )
    for read in (
        lambda: git_facts.run_bounded(repo, "-c", STAYS, "stays", max_bytes=10),
        lambda: list(git_facts.read_lines(repo, "-c", STAYS, "stays")),
    ):
        (repo / "child").unlink(missing_ok=True)
        started = time.monotonic()
        with pytest.raises(GitTimeoutError):
            read()
        assert time.monotonic() - started < 5
        assert _ended(_child(repo, reaped))


def test_a_reading_left_early_ends_what_git_started_once_git_ended(
    tmp_path: Path, reaped: Reaped
) -> None:
    """What git started may hold the output open after git ended; left early, it is stopped."""
    repo = create(tmp_path / "repo")
    leaves = "alias.leaves=!sleep 30 & echo $! > child; echo ready"
    lines = git_facts.read_lines(repo, "-c", leaves, "leaves")
    with contextlib.closing(lines):
        assert next(lines) == "ready"
        child = _child(repo, reaped)
        (leader,) = processes.GROUPS.running
        eventually(lambda: leader.poll() is not None)
    assert _ended(child)
    assert not processes.GROUPS.running


def test_output_too_large_ends_what_git_started_that_ignores_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    writes = "alias.writes=!trap '' TERM; sleep 30 & echo $! > child; printf 123456; wait"
    assert git_facts.run_bounded(repo, "-c", writes, "writes", max_bytes=5) is None
    assert _ended(_child(repo, reaped))


def test_a_timed_out_hook_is_stopped_with_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """A hook, as git runs it, rather than an alias; git removes its lock file as it stops."""
    repo = create(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    shell_script(repo / ".git" / "hooks" / "pre-commit", STAYS.removeprefix("alias.stays=!"))
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    with pytest.raises(GitTimeoutError):
        git_facts.run(repo, "commit", "--allow-empty", "-m", "hooked", timeout=0.5)
    assert _ended(_child(repo, reaped))
    assert not (repo / ".git" / "index.lock").exists()
    assert git(repo, "rev-parse", "HEAD") == head


def test_input_larger_than_a_pipe_does_not_keep_a_timed_out_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """Given to git that never reads it: `communicate` blocks on writing, within the timeout."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    started = time.monotonic()
    with pytest.raises(GitTimeoutError):
        git_facts.run(repo, "-c", STAYS, "stays", stdin="x" * (2 << 20), timeout=0.5)
    assert time.monotonic() - started < 5
    assert _ended(_child(repo, reaped))


def test_stderr_not_utf8_reaches_the_error_byte_for_byte(tmp_path: Path) -> None:
    """Kept by surrogateescape, for the caller to show; written by an alias, as git does not say."""
    repo = create(tmp_path / "repo")
    fails = "alias.fails=!printf 'bad object raw-\\377' >&2; exit 1"
    with pytest.raises(GitError) as failed:
        git_facts.read(repo, "-c", fails, "fails")
    assert "bad object raw-\udcff" in str(failed.value)


def test_large_input_reaches_git_intact(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    text = "line\r\n\udcff" * (1 << 16)  # CRLF, and a byte that is not UTF-8
    blob = git_facts.read(repo, "hash-object", "-w", "--stdin", stdin=text)
    result = git_facts.run(repo, "cat-file", "blob", blob)
    assert result.stdout == text


@pytest.mark.parametrize("runner", ["run", "run_bounded", "read_lines"])
def test_much_on_stderr_neither_blocks_git_nor_is_lost(tmp_path: Path, runner: str) -> None:
    repo = create(tmp_path / "repo")
    script = tmp_path / "writes.py"
    script.write_text(
        "import os\nos.write(2, b'x' * (1 << 20))\nos.write(1, b'ok\\n')\nraise SystemExit(7)\n",
        encoding="utf-8",
    )
    args = (
        "-c",
        f"alias.writes=!{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
        "writes",
    )
    if runner == "read_lines":
        with pytest.raises(GitError, match="x" * 1024):
            list(git_facts.read_lines(repo, *args))
    else:
        result = (
            git_facts.run(repo, *args)
            if runner == "run"
            else git_facts.run_bounded(repo, *args, max_bytes=10)
        )
        assert result is not None
        assert (result.returncode, result.stdout, result.stderr) == (7, "ok\n", "x" * (1 << 20))
    assert not processes.GROUPS.running


@pytest.mark.parametrize("runner", ["run", "run_bounded", "read_lines", "installation"])
def test_git_missing_is_said_by_each_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: str
) -> None:
    monkeypatch.setattr(git_facts.shutil, "which", lambda _program: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    calls = {
        "run": lambda: git_facts.run(tmp_path, "status"),
        "run_bounded": lambda: git_facts.run_bounded(tmp_path, "status", max_bytes=10),
        "read_lines": lambda: list(git_facts.read_lines(tmp_path, "status")),
        "installation": git_facts.installation,
    }
    with pytest.raises(GitError, match="git is not installed"):
        calls[runner]()
    assert not processes.GROUPS.running


def test_git_gone_once_found_is_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Found on the PATH, gone as it starts: our error, not that of Python."""
    monkeypatch.setattr(git_facts.shutil, "which", lambda _program: str(tmp_path / "git"))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with pytest.raises(GitError, match=r"cannot run git: .*No such file"):
        git_facts.run(tmp_path, "status")
    with pytest.raises(
        GitError, match=rf"cannot run {re.escape(str(tmp_path / 'git'))}: .*No such file"
    ):
        git_facts.installation()


def test_a_timed_out_installation_check_ends_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shell_script(bin_dir / "git", f"cd {tmp_path}\n{STAYS.removeprefix('alias.stays=!')}")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.5)
        )
    )
    with pytest.raises(GitError, match=r"cannot run .*timed out"):
        git_facts.installation()
    assert _ended(_child(tmp_path, reaped))


@pytest.mark.parametrize("runner", ["run_bounded", "read_lines"])
def test_a_git_that_closes_its_output_and_runs_on_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped, runner: str
) -> None:
    """Its output ended, git is still waited for within the timeout, not past it."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.5)
        )
    )
    closes = "alias.closes=!exec >&-; trap '' TERM; sleep 30 & echo $! > child; wait"
    calls = {
        "run_bounded": lambda: git_facts.run_bounded(repo, "-c", closes, "closes", max_bytes=10),
        "read_lines": lambda: list(git_facts.read_lines(repo, "-c", closes, "closes")),
    }
    started = time.monotonic()
    with pytest.raises(GitTimeoutError):
        calls[runner]()
    assert time.monotonic() - started < 5
    assert _ended(_child(repo, reaped))


def test_a_reading_paused_by_its_caller_still_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """`git.timeout` covers the whole reading, also while the caller does not ask for lines."""
    repo = create(tmp_path / "repo")
    monkeypatch.setattr(processes, "STOP_GRACE", 0.5)
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=0.5)
        )
    )
    pauses = "alias.pauses=!echo ready; sleep 30 & echo $! > child; wait"
    lines = git_facts.read_lines(repo, "-c", pauses, "pauses")
    with contextlib.closing(lines):
        assert next(lines) == "ready"
        assert _ended(_child(repo, reaped))  # stopped while the caller did not read
        with pytest.raises(GitTimeoutError):
            next(lines)


def test_a_reading_slow_to_start_times_out_at_the_same_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reaped: Reaped
) -> None:
    """Its timer counts to the deadline of the reads, from before git started, not anew."""
    repo = create(tmp_path / "repo")
    config.activate(
        dataclasses.replace(
            config.DEFAULTS, git=dataclasses.replace(config.DEFAULTS.git, timeout=1.0)
        )
    )
    starting = git_facts._started  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    @contextlib.contextmanager
    def slow(*args: Any, **kwargs: Any) -> Generator[subprocess.Popen[bytes]]:  # noqa: ANN401 - as _started
        with starting(*args, **kwargs) as process:
            time.sleep(0.9)  # most of the timeout
            yield process

    monkeypatch.setattr(git_facts, "_started", slow)
    pauses = "alias.pauses=!echo ready; sleep 30 & echo $! > child; wait"
    began = time.monotonic()
    lines = git_facts.read_lines(repo, "-c", pauses, "pauses")
    with contextlib.closing(lines):
        assert next(lines) == "ready"
        assert _ended(_child(repo, reaped))
        assert time.monotonic() - began < 1.7  # by the deadline at 1 s, not a timeout later


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/a/b.git", "https://github.com/a/b.git"),
        ("https://token@github.com/a/b", "https://github.com/a/b"),
        ("https://user:pw@host:8443/a/b", "https://host:8443/a/b"),
        ("ssh://git:pw@host/a/b", "ssh://git@host/a/b"),
        ("ssh://git@host/a/b", "ssh://git@host/a/b"),
        ("git@github.com:a/b.git", "git@github.com:a/b.git"),
        ("https://user:pw@[::1]:8443/a/b", "https://[::1]:8443/a/b"),
        ("ssh://git:pw@[::1]/a/b", "ssh://git@[::1]/a/b"),
        ("https://token@host:notaport/a/b", "https://host:notaport/a/b"),
        ("https://token@[broken/a/b", "https://[broken/a/b"),
        ("/srv/git/b", "/srv/git/b"),
    ],
)
def test_without_credentials(url: str, expected: str) -> None:
    assert without_credentials(url) == expected


#: Links as shown without their credentials, shared with the tests of `gui/shared/redaction.ts`.
SHARED = json.loads((ROOT / "gui" / "shared" / "redaction.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("url", "expected"), SHARED["cases"])
def test_without_credentials_as_the_gui_shows_links(url: str, expected: str) -> None:
    assert without_credentials(url) == expected


def test_a_failure_of_git_shows_no_token_of_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither in the command named, nor in what git wrote: git repeats the argument."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "k" * 43
    redaction.hide(known)
    repo = create(tmp_path / "repo")
    with pytest.raises(git_facts.GitError) as failed:
        git_facts.read(repo, "rev-parse", "--verify", "--end-of-options", f"x{known}")
    assert "x…" in str(failed.value)
    assert "k" * 20 not in str(failed.value)


#: What `splitlines` takes for a line end and git does not: names and subjects may hold them.
NOT_LF = ("\u2028", "\x85")


def test_branches_whose_names_hold_a_line_end_other_than_lf(tmp_path: Path) -> None:
    repo = create(tmp_path / "repo")
    names = [f"a{end}b" for end in NOT_LF]
    for name in names:
        git(repo, "branch", name)
    assert branches(repo) == tuple(sorted([*names, "main"]))


def test_reflogs_whose_messages_hold_a_line_end_other_than_lf(tmp_path: Path) -> None:
    """git keeps them in a reflog message, where it writes a CR as a space."""
    repo = create(tmp_path / "repo")
    for end in NOT_LF:
        commit(repo, f"subject with{end}end")
    git(repo, "update-ref", "refs/remotes/origin/a\u2028b", "HEAD")
    messages = [entry.message for entry in reflog(repo)]
    assert messages[:2] == [f"commit: subject with{end}end" for end in reversed(NOT_LF)]
    assert [entry.ref for entry in remote_reflogs(repo)] == ["refs/remotes/origin/a\u2028b"]
