"""Facts about git repositories, read by running git's commands meant for scripts.

Knows nothing about our records. Paths passed in must be existing directories.
"""

import contextlib
import functools
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Collection, Generator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from hephaistos.core import config
from hephaistos.core.utils import processes
from hephaistos.core.utils.errors import HephaistosError

log = logging.getLogger(__name__)


class GitError(HephaistosError):
    """git is missing, or failed where it should have succeeded."""


class GitTimeoutError(GitError):
    """A git command took longer than its timeout."""


class NotInRepositoryError(GitError):
    """A path is not in a git repository."""


STOP_GRACE = 5.0  # s: how long git has to stop once asked, before it is killed

# The variables that tie git to one repository, as `git rev-parse --local-env-vars` lists them.
# Set when we run inside a git hook or `git rebase --exec`; they would override `git -C`.
LOCAL_VARIABLES = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_INTERNAL_SUPER_PREFIX",  # listed by git 2.31 to 2.39, at least
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)


# The oldest git we run, as scripts/test_git_versions.sh tests it: before, `worktree list` gives
# no lock reasons, and reflogs word rebases and new worktrees otherwise than Events expect.
MIN_VERSION = (2, 31)


@dataclass(frozen=True)
class Installation:
    """The git that we run."""

    executable: Path
    version: str  # as `git --version` says it, e.g. `git version 2.43.0`

    @property
    def numbers(self) -> tuple[int, int] | None:
        """Its major and minor version, e.g. `(2, 43)`; None if `version` does not say."""
        found = re.search(r"(\d+)\.(\d+)", self.version)
        return None if found is None else (int(found[1]), int(found[2]))


def installation() -> Installation:
    """The git on the PATH, which we run; raises GitError if there is none or it fails."""
    executable = shutil.which("git")
    if executable is None:
        raise GitError("git is not installed")
    try:
        result = subprocess.run(  # noqa: S603 - arguments are a list, never passed through a shell
            [executable, "--version"],
            capture_output=True,
            text=True,
            check=True,
            timeout=config.settings().git.timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitError(f"{executable} does not run: {error}") from None
    return Installation(Path(executable), result.stdout.strip())


def _command(path: Path, args: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
    """The command that runs git in `path` with `args`, and its environment."""
    executable = shutil.which("git")
    if executable is None:
        raise GitError("git is not installed")
    # Reading must never take locks that the user's own git commands would wait for. So a file
    # whose index stat data is stale is rehashed on every run, until the user's git refreshes it.
    env = {key: value for key, value in os.environ.items() if key not in LOCAL_VARIABLES}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return [executable, "-C", str(path), *args], env


def _timed_out(path: Path, args: tuple[str, ...], started: float, timeout: float) -> GitError:
    """The error for git timing out, logged."""
    _log_call(path, args, started, None, None)
    command = next((arg for arg in args if not arg.startswith("-")), args[0])
    return GitTimeoutError(f"`git {command}` timed out after {timeout:g} s in {path}")


def run(
    path: Path, *args: str, stdin: str | None = None, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs git in `path`, given `stdin`; the caller checks the exit code.

    Within `git.timeout`, or `timeout` for what takes longer, e.g. writing a cache of all commits.
    """
    command, env = _command(path, args)
    if timeout is None:
        timeout = config.settings().git.timeout  # a hung network filesystem must not block us
    started = time.monotonic()
    with subprocess.Popen(  # noqa: S603 - arguments are a list, never passed through a shell
        command,
        stdin=None if stdin is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    ) as process:
        try:
            given = None if stdin is None else stdin.encode("utf-8", "surrogateescape")
            out, err = process.communicate(given, timeout=timeout)
        except subprocess.TimeoutExpired:
            # Its output not read on: what git started may hold it open, e.g. an alias command.
            _stop(process, group=False)
            raise _timed_out(path, args, started, timeout) from None
    # Decoded here, as `run_bounded` does: text mode would turn a `\r`, e.g. in a path, into `\n`.
    stdout = out.decode("utf-8", "surrogateescape")
    stderr = err.decode("utf-8", "surrogateescape")
    _log_call(path, args, started, process.returncode, stderr)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def run_bounded(path: Path, *args: str, max_bytes: int) -> subprocess.CompletedProcess[str] | None:
    """Like `run` without input; None as soon as git writes more than `max_bytes`, stopping it.

    So output too large to use is never held in full.
    """
    command, env = _command(path, args)
    timeout = config.settings().git.timeout
    started = time.monotonic()
    expired = threading.Event()

    def expire(process: subprocess.Popen[bytes]) -> None:
        expired.set()
        _stop(process)

    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(  # noqa: S603 - arguments are a list, never passed through a shell
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            env=env,
            start_new_session=True,
        ) as process,
    ):
        timer = threading.Timer(timeout, expire, (process,))
        timer.start()
        try:
            output = process.stdout.read(max_bytes + 1) if process.stdout else b""
            if too_large := len(output) > max_bytes:
                _stop(process)
        finally:
            timer.cancel()
        returncode = process.wait()
        errors.seek(0)
        stderr = errors.read().decode("utf-8", "surrogateescape")
    if expired.is_set() and not too_large:
        raise _timed_out(path, args, started, timeout)
    _log_call(path, args, started, returncode, stderr)
    if too_large:
        return None
    return subprocess.CompletedProcess(
        command, returncode, output.decode("utf-8", "surrogateescape"), stderr
    )


def read_lines(path: Path, *args: str) -> Generator[str]:
    """The lines git writes, as it writes them; raises GitError if it fails.

    Read only as far as needed, e.g. a walk until some commits have come: closing the iterator
    early (`contextlib.closing`) stops git, with what it started. Within `git.timeout` overall.
    """
    command, env = _command(path, args)
    timeout = config.settings().git.timeout
    started = time.monotonic()
    expired = threading.Event()

    def expire(process: subprocess.Popen[bytes]) -> None:
        expired.set()
        _stop(process)

    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(  # noqa: S603 - arguments are a list, never passed through a shell
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            env=env,
            start_new_session=True,
        ) as process,
    ):
        timer = threading.Timer(timeout, expire, (process,))
        timer.start()
        try:
            for line in process.stdout or ():
                yield line.decode("utf-8", "surrogateescape").removesuffix("\n")
        finally:  # also when closed early: git is stopped, not left writing to no one
            timer.cancel()
            if process.poll() is None:
                _stop(process)
            returncode = process.wait()
            errors.seek(0)
            stderr = errors.read().decode("utf-8", "surrogateescape")
    if expired.is_set():
        raise _timed_out(path, args, started, timeout)
    _log_call(path, args, started, returncode, stderr)
    if returncode != 0:
        why = processes.failure_text(subprocess.CompletedProcess(command, returncode, None, stderr))
        raise GitError(f"`git {' '.join(args)}` failed in {path}: {why}")


def _stop(process: subprocess.Popen[bytes] | subprocess.Popen[str], *, group: bool = True) -> None:
    """Stops git, with what it started if in a `group` of its own.

    Asked first (SIGTERM), on which git removes its lock files, e.g. of a commit-graph file being
    written, which would block git for the user; killed only if still running after STOP_GRACE.
    """

    def send(number: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError):  # ended meanwhile
            if group:
                os.killpg(process.pid, number)
            else:
                process.send_signal(number)

    send(signal.SIGTERM)
    try:
        process.wait(STOP_GRACE)
    except subprocess.TimeoutExpired:
        send(signal.SIGKILL)


def _log_call(
    path: Path, args: tuple[str, ...], started: float, returncode: int | None, stderr: str | None
) -> None:
    """Logs a git call at debug level: None for a timeout; stderr only if it failed."""
    if not log.isEnabledFor(logging.DEBUG):
        return
    fields: dict[str, object] = {"dir": path, "duration": round(time.monotonic() - started, 3)}
    if returncode is None:
        fields["timed_out"] = True
    else:
        fields["exit_code"] = returncode
    if returncode and stderr:
        fields["stderr"] = stderr.strip()
    _log_ignored_variables()
    log.debug("git %s", shlex.join(args), extra=fields)


@functools.cache
def _log_ignored_variables() -> None:
    """Logs once which of LOCAL_VARIABLES are set: by name only, as values may be anything."""
    if ignored := sorted(LOCAL_VARIABLES.intersection(os.environ)):
        log.debug("ignoring git's variables %s", ", ".join(ignored))


def read(path: Path, *args: str, stdin: str | None = None) -> str:
    """The output of git without the final newline; raises GitError if it fails."""
    result = run(path, *args, stdin=stdin)
    if result.returncode != 0:
        raise GitError(f"`git {' '.join(args)}` failed in {path}: {processes.failure_text(result)}")
    return result.stdout.removesuffix("\n")


def _verify_commit(top: Path, name: str) -> subprocess.CompletedProcess[str]:
    return run(top, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}")


def commit(top: Path, name: str) -> str | None:
    """The commit a revision names; None if it names none here."""
    result = _verify_commit(top, name)
    return result.stdout.strip() if result.returncode == 0 else None


_REF_KINDS = (
    ("refs/heads/", "the branch"),
    ("refs/tags/", "the tag"),
    ("refs/remotes/", "the remote-tracking branch"),
)
_HASH = re.compile(r"[0-9a-f]{7,64}")


def missing_revision_text(top: Path, name: str) -> str:
    """Why a revision names no commit here, for the user: what it is by its name, and git's words.

    The kind comes from the name alone (`refs/heads/…` a branch), never from git's output.
    """
    what = next(
        (f"{kind} {name.removeprefix(ref)}" for ref, kind in _REF_KINDS if name.startswith(ref)),
        f"commit {name[:7]}" if _HASH.fullmatch(name) else f"revision {name!r}",
    )
    said = _verify_commit(top, name).stderr.strip()
    return f"{what} does not exist in this clone" + (f" (git: {said})" if said else "")


@dataclass(frozen=True)
class Location:
    """Where a directory lies within a git repository."""

    top: Path  # resolved: the working tree's top level, or the git directory if bare
    main: Path | None  # for a linked worktree: its main working tree or bare git directory
    common_dir: Path  # resolved: the git directory shared by all worktrees
    bare: bool


_LOCATE = ("rev-parse", "--is-bare-repository", "--is-inside-work-tree", "--absolute-git-dir")


def locate(path: Path) -> Location:
    """The git repository that `path` lies in; raises GitError if none."""
    # Asking for the top level fails outside a working tree; only then is a second call needed.
    result = run(path, *_LOCATE, "--git-common-dir", "--show-toplevel")
    if result.returncode != 0:
        result = run(path, *_LOCATE, "--git-common-dir")
    if result.returncode != 0:
        raise NotInRepositoryError(f"{path} is not in a git repository")
    bare, inside, git_dir, common_dir, *toplevel = result.stdout.removesuffix("\n").split("\n")
    if len(toplevel) > 1:
        raise GitError(f"unexpected output from `git rev-parse` in {path}")
    if bare == "true":
        top = Path(git_dir).resolve()
    elif inside == "true" and toplevel:
        top = Path(toplevel[0]).resolve()
    else:
        raise GitError(f"{path} is inside a git directory, not a working tree")

    common = (path / common_dir).resolve()
    main = None
    if Path(git_dir).resolve() != common:
        # The first entry of `worktree list` is the main working tree, or the bare repository.
        first = read(path, "worktree", "list", "--porcelain").split("\n", 1)[0]
        main = Path(first.removeprefix("worktree ")).resolve()
    return Location(top=top, main=main, common_dir=common, bare=bare == "true")


def superproject(path: Path) -> Path | None:
    """The working tree that has the repository at `path` as a submodule; None if none has."""
    # Not part of `locate`: git checks it by running `ls-files` in the parent directory.
    output = read(path, "rev-parse", "--show-superproject-working-tree")
    return Path(output).resolve() if output else None


@dataclass(frozen=True)
class Entry:
    """A path that `git status` reports, with git's state letters for index and working tree.

    The letters: `.` unchanged, M, T, A, D, R, C; `?` for untracked; for conflicts git's own.
    """

    path: str
    index: str
    worktree: str
    conflicted: bool = False
    original: str | None = None  # the path before a rename or copy


@dataclass(frozen=True)
class Status:
    """A working tree's state relative to HEAD and to its upstream branch."""

    head: str | None  # None on an unborn branch
    branch: str | None  # None when HEAD is detached
    upstream: str | None  # e.g. `origin/main`
    ahead: int | None  # None without upstream, or if it is gone
    behind: int | None
    entries: tuple[Entry, ...]
    ignored: tuple[str, ...] = ()  # paths `--ignored` reports; a directory's ends in `/`

    @property
    def staged(self) -> int:
        """Files with staged changes."""
        return sum(self._tracked(entry) and entry.index != "." for entry in self.entries)

    @property
    def changed(self) -> int:
        """Files changed in the working tree but not staged."""
        return sum(self._tracked(entry) and entry.worktree != "." for entry in self.entries)

    @property
    def untracked(self) -> int:
        """Untracked files; an untracked directory counts once."""
        return sum(entry.index == "?" for entry in self.entries)

    @property
    def conflicted(self) -> int:
        """Files with merge conflicts."""
        return sum(entry.conflicted for entry in self.entries)

    @staticmethod
    def _tracked(entry: Entry) -> bool:
        return not entry.conflicted and entry.index != "?"


def parse_status(output: str) -> Status:
    """Parses `git status --porcelain=v2 --branch -z`, maybe with `--ignored`."""
    headers: dict[str, str] = {}
    entries: list[Entry] = []
    ignored: list[str] = []
    fields = iter(output.split("\0"))
    for field in fields:
        if field.startswith("# "):
            name, _, value = field[2:].partition(" ")
            headers[name] = value
        elif field.startswith("? "):
            entries.append(Entry(field[2:], "?", "?"))
        elif field.startswith("! "):
            ignored.append(field[2:])
        elif field.startswith("1 "):
            parts = field.split(" ", 8)
            entries.append(Entry(parts[8], parts[1][0], parts[1][1]))
        elif field.startswith("2 "):
            # A rename or copy: the original path follows as the next field.
            parts = field.split(" ", 9)
            entries.append(Entry(parts[9], parts[1][0], parts[1][1], original=next(fields)))
        elif field.startswith("u "):
            parts = field.split(" ", 10)
            entries.append(Entry(parts[10], parts[1][0], parts[1][1], conflicted=True))
    oid = headers.get("branch.oid")
    name = headers.get("branch.head")
    ahead = behind = None
    if "branch.ab" in headers:
        plus, minus = headers["branch.ab"].split()
        ahead, behind = int(plus), -int(minus)
    return Status(
        head=None if oid in (None, "(initial)") else oid,
        branch=None if name in (None, "(detached)") else name,
        upstream=headers.get("branch.upstream"),
        ahead=ahead,
        behind=behind,
        entries=tuple(entries),
        ignored=tuple(ignored),
    )


def status(top: Path) -> Status:
    """The status of the working tree at `top`; ignored files are left out."""
    return parse_status(
        read(
            top,
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--untracked-files=normal",
        )
    )


def branches(top: Path) -> tuple[str, ...]:
    """The local branches' names, sorted."""
    output = read(top, "for-each-ref", "--format=%(refname)", "refs/heads")
    return tuple(sorted(line.removeprefix("refs/heads/") for line in output.splitlines()))


def is_null(object_id: str) -> bool:
    """Whether an object ID is git's for "none": all zeros, 40 of them in SHA-1, 64 in SHA-256."""
    return set(object_id) == {"0"}


@dataclass(frozen=True)
class LinkedWorktree:
    """A linked worktree as git lists it; the main working tree is not one."""

    name: str  # its admin directory: <common dir>/worktrees/<name>; kept when moved
    path: Path
    head: str | None  # None on an unborn branch
    branch: str | None  # None when HEAD is detached
    lock_reason: str | None  # None unless locked; empty if locked without a reason


def _link(path: Path) -> str:
    r"""A path that git wrote into a file, e.g. `gitdir`, as it is.

    Read as bytes: text mode would turn a `\r` into `\n`.
    """
    return os.fsdecode(path.read_bytes()).rstrip("\n")


def _worktree_names(common_dir: Path) -> dict[Path, str]:
    """The linked worktrees' admin names, by their resolved paths."""
    admin = common_dir / "worktrees"
    names: dict[Path, str] = {}
    try:
        entries = list(admin.iterdir()) if admin.is_dir() else []
        for entry in entries:
            gitdir = entry / "gitdir"
            if gitdir.is_file():
                # It holds the path to the worktree's `.git` file, absolute or relative to `entry`.
                names[(entry / _link(gitdir)).resolve().parent] = entry.name
    except OSError as error:
        raise GitError(f"reading {admin} failed: {error}") from error
    return names


def worktrees(top: Path, common_dir: Path) -> tuple[LinkedWorktree, ...]:
    """The linked worktrees of the repository at `top`, including those whose directory is gone."""
    # Without -z, which needs git 2.36: paths with newlines are not supported.
    output = read(top, "worktree", "list", "--porcelain")
    names = _worktree_names(common_dir)
    found: list[LinkedWorktree] = []
    for record in output.split("\n\n")[1:]:  # the first is the main working tree
        lines = record.split("\n")  # not splitlines(): a path may hold a `\r`
        if not lines or not lines[0].startswith("worktree "):
            continue
        path = Path(lines[0].removeprefix("worktree "))
        attributes: dict[str, str] = {}
        for line in lines[1:]:
            key, _, value = line.partition(" ")
            attributes[key] = value
        name = names.get(path.resolve())
        if name is None:
            continue  # being created or removed right now
        head = attributes.get("HEAD")
        found.append(
            LinkedWorktree(
                name=name,
                path=path,
                head=None if head is None or is_null(head) else head,
                branch=attributes["branch"].removeprefix("refs/heads/")
                if "branch" in attributes
                else None,
                lock_reason=attributes.get("locked"),
            )
        )
    return tuple(found)


def broken_worktrees(top: Path, common_dir: Path) -> tuple[LinkedWorktree, ...]:
    """The linked worktrees whose links to the repository at `top` are broken, e.g. by a move.

    Those whose directory is gone (git calls them prunable), unless locked, and those whose `.git`
    file points elsewhere. `git worktree repair` fixes them.
    """
    broken: list[LinkedWorktree] = []
    for linked in worktrees(top, common_dir):
        if not linked.path.exists():
            if linked.lock_reason is None:
                broken.append(linked)
            continue
        try:
            text = _link(linked.path / ".git")
        except OSError:
            broken.append(linked)
            continue
        # The path may be relative to the worktree, as with `worktree.useRelativePaths`.
        pointed = (linked.path / text.removeprefix("gitdir:").lstrip(" ")).resolve()
        if pointed != (common_dir / "worktrees" / linked.name).resolve():
            broken.append(linked)
    return tuple(broken)


@dataclass(frozen=True)
class ReflogEntry:
    """One entry of a reflog: `ref` moved to `new`, with git's message saying why."""

    ref: str  # in full: `HEAD`, `refs/heads/main`, `refs/remotes/origin/main`
    old: str | None  # the previous entry's `new`; None for the oldest entry read
    new: str
    at: datetime  # with the offset git recorded
    message: str


def _reflog(top: Path, *args: str) -> list[ReflogEntry]:
    """Reflog entries as `git log --walk-reflogs` lists them: newest first, ref by ref."""
    output = read(
        top,
        "log",
        "--walk-reflogs",
        "--no-show-signature",
        "--date=iso-strict",
        "--format=%H%x1f%gD%x1f%gs",
        *args,
    )
    found: list[tuple[str, str, datetime, str]] = []
    for line in output.splitlines():
        new, selector, message = line.split("\x1f", 2)
        ref, _, date = selector.rpartition("@{")
        found.append((ref, new, datetime.fromisoformat(date.removesuffix("}")), message))
    previous: dict[str, str] = {}
    entries: list[ReflogEntry] = []
    for ref, new, at, message in reversed(found):
        entries.append(ReflogEntry(ref, previous.get(ref), new, at, message))
        previous[ref] = new
    return entries[::-1]


def reflog(top: Path, ref: str = "HEAD", *, limit: int | None = None) -> list[ReflogEntry]:
    """The newest entries of a ref's reflog, or all; empty if it has none.

    HEAD must exist, i.e. have a commit. Each worktree has its own HEAD reflog.
    """
    return _reflog(top, *([f"--max-count={limit}"] if limit else []), ref)


def has_reflog(top: Path, ref: str = "HEAD") -> bool:
    """Whether a ref has a reflog, which it can have before it has a commit."""
    return run(top, "reflog", "exists", ref).returncode == 0


def bodies(top: Path, commits: Collection[str]) -> dict[str, str]:
    """The messages of these commits after their subjects, by commit; missing ones left out."""
    if not commits:
        return {}
    output = read(
        top,
        "log",
        "--no-walk=unsorted",
        "--ignore-missing",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%b",
        "--end-of-options",
        *commits,
    )
    fields = output.split("\0")
    return {fields[index]: fields[index + 1].strip("\n") for index in range(0, len(fields) - 1, 2)}


def remote_reflogs(top: Path) -> list[ReflogEntry]:
    """The reflogs of all remote-tracking branches, newest first for each.

    Symrefs such as `<remote>/HEAD` are left out: their reflogs hold no pushes, and git lists
    their targets' entries in their place when they are empty, and again when they are missing.
    """
    listed = read(
        top,
        "for-each-ref",
        "--format=%(if)%(symref)%(then)%(else)%(refname)%(end)",
        "refs/remotes",
    )
    refs = [ref for ref in listed.splitlines() if ref]
    return _reflog(top, *refs, "--") if refs else []


def is_rebasing(git_dir: Path) -> bool:
    """Whether a rebase (or `git am`) is in progress in the working tree of `git_dir`."""
    return (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply").is_dir()


@dataclass(frozen=True)
class Snapshot:
    """What git says about a repository at one moment."""

    bare: bool
    head: str | None  # None on an unborn branch
    branch: str | None  # None when HEAD is detached
    root_commits: tuple[str, ...]  # sorted
    remotes: Mapping[str, str]  # name → URL without credentials
    branches: tuple[str, ...]  # local ones, sorted
    status: Status | None  # None if bare


def snapshot(location: Location) -> Snapshot:
    """The current facts about the repository at `location`."""
    top = location.top
    found = None if location.bare else status(top)
    if found is None:
        head_result = run(top, "rev-parse", "--verify", "--quiet", "HEAD")
        head = head_result.stdout.strip() if head_result.returncode == 0 else None
        branch_result = run(top, "symbolic-ref", "--quiet", "--short", "HEAD")
        branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    else:
        head, branch = found.head, found.branch
    return Snapshot(
        bare=location.bare,
        head=head,
        branch=branch,
        root_commits=root_commits(location, include_head=head is not None),
        remotes=remotes(top),
        branches=branches(top),
        status=found,
    )


def root_commits(location: Location, *, include_head: bool = True) -> tuple[str, ...]:
    """The commits without parents, reachable from HEAD and all local and remote-tracking branches.

    Not the commits a shallow repository is cut off at: git shows them without parents, though
    fetching more history gives them some.
    """
    refs = ["HEAD"] if include_head else []
    output = read(location.top, "rev-list", "--max-parents=0", *refs, "--branches", "--remotes")
    return tuple(sorted(set(output.split()) - _shallow_commits(location.common_dir)))


def _shallow_commits(common_dir: Path) -> set[str]:
    """The commits a shallow repository is cut off at, as its `shallow` file lists them."""
    try:
        return set((common_dir / "shallow").read_text().split())
    except FileNotFoundError:  # not shallow, or no longer
        return set()


def describe(top: Path) -> str | None:
    """The commit checked out, as `git describe --always --dirty` names it, e.g. `bfc66f6-dirty`.

    None if git cannot say, e.g. as there is no commit yet.
    """
    try:
        result = run(top, "describe", "--always", "--dirty")
    except GitError:
        return None
    described = result.stdout.strip()
    return described if result.returncode == 0 and described else None


def shares_history(roots: Collection[str], known: Collection[str]) -> bool:
    """Whether root commits are compatible with `known` ones: some in common, or either empty."""
    return not roots or not known or not set(roots).isdisjoint(known)


def remotes(top: Path) -> dict[str, str]:
    """The remotes' names and URLs, without credentials."""
    result = run(top, "config", "-z", "--get-regexp", r"^remote\..*\.url$")
    if result.returncode == 1:  # no remotes
        return {}
    if result.returncode != 0:
        raise GitError(f"reading the remotes failed in {top}: {processes.failure_text(result)}")
    found: dict[str, str] = {}
    for entry in filter(None, result.stdout.split("\0")):
        key, _, url = entry.partition("\n")
        name = key.removeprefix("remote.").removesuffix(".url")
        found.setdefault(name, without_credentials(url))
    return found


def main_remote(remotes: Mapping[str, str]) -> str | None:
    """The URL of `origin`, else of the first remote by name; None without remotes."""
    if "origin" in remotes:
        return remotes["origin"]
    return remotes[min(remotes)] if remotes else None


def without_credentials(url: str) -> str:
    """The URL without a password, and without the user name for HTTP, where it may be a token."""
    if "://" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:  # invalid, e.g. an IPv6 host without its bracket: still no credentials
        scheme, _, rest = url.partition("://")
        authority, slash, path = rest.partition("/")
        return f"{scheme}://{authority.rpartition('@')[2]}{slash}{path}"
    if parts.password is None and (parts.username is None or not parts.scheme.startswith("http")):
        return url
    user = "" if parts.scheme.startswith("http") else f"{parts.username}@"
    host = parts.netloc.rpartition("@")[2]  # as written: with its port, and an IPv6 one's brackets
    return urlunsplit((parts.scheme, f"{user}{host}", parts.path, parts.query, ""))


_SCP_LIKE = re.compile(r"(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>.*)")


def normalise_remote(url: str) -> str:
    """The URL as `host/path`, so that SSH and HTTPS URLs of the same repository are equal."""
    if "://" in url:
        try:
            parts = urlsplit(url)
        except ValueError:  # invalid, e.g. an IPv6 host without its bracket: equal only to itself
            return url
        host = "" if parts.scheme == "file" else parts.hostname or ""
        path = parts.path
    elif match := _SCP_LIKE.fullmatch(url):
        host, path = match["host"].lower(), match["path"]
    else:  # a local path
        host, path = "", url
    path = path.strip("/").removesuffix(".git").rstrip("/")
    return f"{host}/{path}" if host else f"/{path}"


def is_local(url: str) -> bool:
    """Whether a remote is a path on this machine, e.g. for a clone of another clone."""
    return normalise_remote(url).startswith("/")


def repository_name(url: str) -> str:
    """The last part of a remote's path, e.g. `hephaistos` for `git@host:a/hephaistos.git`."""
    return normalise_remote(url).rsplit("/", 1)[-1]
