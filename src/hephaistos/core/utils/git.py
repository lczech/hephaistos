"""Facts about git repositories, read by running git's commands meant for scripts.

Knows nothing about our records. Paths passed in must be existing directories.
"""

import contextlib
import dataclasses
import functools
import logging
import os
import re
import selectors
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Collection, Generator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit, urlunsplit

from hephaistos.core import config
from hephaistos.core.utils import processes, redaction
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.text import check_utf8, utf8

log = logging.getLogger(__name__)


class GitError(HephaistosError):
    """git is missing, or failed where it should have succeeded.

    Its message hides the secrets this process knows (`redaction`), as the token of the Server,
    where a command or what git wrote holds one.
    """

    def __init__(self, message: str) -> None:
        """Creates the error with `message`, redacted."""
        super().__init__(redaction.redacted(message))


class GitTimeoutError(GitError):
    """A git command took longer than its timeout."""


class NotInRepositoryError(GitError):
    """A path is not in a git repository."""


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
        result = processes.run([executable, "--version"], timeout=config.settings().git.timeout)
    except processes.CommandError as error:
        raise GitError(f"cannot run {executable}: {error}") from None
    if result.returncode != 0:
        why = processes.failure_text(result)
        raise GitError(f"cannot run {executable}: {why}")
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
    # Commit messages in UTF-8, as we decode them, whatever `i18n.logOutputEncoding` says.
    return [executable, "-C", str(path), "-c", "i18n.logOutputEncoding=UTF-8", *args], env


def _timed_out(path: Path, args: tuple[str, ...], started: float, timeout: float) -> GitError:
    """The error for git timing out, logged."""
    _log_call(path, args, started, None, None)
    command = next((arg for arg in args if not arg.startswith("-")), args[0])
    return GitTimeoutError(f"`git {command}` timed out after {timeout:g} s in {path}")


@contextlib.contextmanager
def _started(command: list[str], **options: Any) -> Generator[subprocess.Popen[bytes]]:  # noqa: ANN401 - those of Popen
    """git, started as `processes.started` starts a command: what it starts is stopped with it.

    Raises GitError where it cannot start.
    """
    with contextlib.ExitStack() as stack:
        try:
            process = stack.enter_context(processes.started(command, **options))
        except processes.CommandError as error:
            raise GitError(f"cannot run git: {error}") from None
        yield process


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
    with _started(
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
            raise _timed_out(path, args, started, timeout) from None  # stopped by `_started`
    # Decoded here, as `run_bounded` does: text mode would turn a `\r`, e.g. in a path, into `\n`.
    stdout = out.decode("utf-8", "surrogateescape")
    stderr = err.decode("utf-8", "surrogateescape")
    _log_call(path, args, started, process.returncode, stderr)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


class _ExpiredError(Exception):
    """git did not end within its timeout, nor close its output."""


_CHUNK = 1 << 16  # bytes read at most at once, as `communicate` reads


@dataclass
class _Reading:
    """git started for its output to be read as it comes, within `git.timeout` (`_reading`)."""

    path: Path
    args: tuple[str, ...]
    command: list[str]
    process: subprocess.Popen[bytes]
    errors: IO[bytes]  # a file for what git writes on stderr, never too much for a pipe
    started: float  # by `time.monotonic`
    deadline: float
    # Set as the timer stopped git at the deadline, also while the caller did not read.
    expired: threading.Event = dataclasses.field(default_factory=threading.Event)

    def chunks(self) -> Generator[bytes]:
        """What git writes, as it comes, until it closes its output; _ExpiredError at deadline.

        Read as `communicate` reads, by a selector, so that no read waits past the deadline, e.g.
        for what git started that holds the output open while stuck in a hung filesystem.
        """
        if self.process.stdout is None:
            return
        descriptor = self.process.stdout.fileno()
        with selectors.DefaultSelector() as selector:
            selector.register(descriptor, selectors.EVENT_READ)
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise _ExpiredError
                if not (chunk := os.read(descriptor, _CHUNK)):
                    if self.expired.is_set():  # ended by the timer
                        raise _ExpiredError
                    return
                yield chunk

    def ended(self) -> tuple[int, str]:
        """The exit code of git, once it ended, and what it wrote on stderr; logged.

        Raises _ExpiredError if it did not end by the deadline.
        """
        try:
            returncode = self.process.wait(max(0.0, self.deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise _ExpiredError from None
        if self.expired.is_set():
            raise _ExpiredError
        self.errors.seek(0)
        stderr = self.errors.read().decode("utf-8", "surrogateescape")
        _log_call(self.path, self.args, self.started, returncode, stderr)
        return returncode, stderr

    def stopped(self) -> None:
        """Stops git, with what it started, as its output is no longer read; logged."""
        processes.stop(self.process)
        _log_call(self.path, self.args, self.started, self.process.poll(), None)


@contextlib.contextmanager
def _reading(path: Path, args: tuple[str, ...]) -> Generator[_Reading]:
    """Starts git in `path` with `args`, without input, for its output to be read as it comes.

    What `run_bounded` and `read_lines` share. Raises GitTimeoutError where git does not end, nor
    close its output, within `git.timeout`. git is stopped, with what it started, on any
    exception, e.g. as a generator reading it is closed early (`_started`).
    """
    command, env = _command(path, args)
    timeout = config.settings().git.timeout
    started = time.monotonic()
    with (
        tempfile.TemporaryFile() as errors,
        _started(
            command,
            bufsize=0,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            env=env,
        ) as process,
    ):
        reading = _Reading(path, args, command, process, errors, started, started + timeout)

        def expire() -> None:
            reading.expired.set()
            processes.stop(process)

        # Also while the caller does not read, e.g. between two lines of `read_lines`; the
        # reads and waits stop at the deadline by themselves.
        timer = threading.Timer(max(0.0, reading.deadline - time.monotonic()), expire)
        timer.daemon = True
        timer.start()
        try:
            yield reading
        except _ExpiredError:
            raise _timed_out(path, args, started, timeout) from None  # stopped by `_started`
        finally:
            # Waited for too: one that fired with the reads at the deadline would otherwise go
            # on stopping git after the reading ended. Within one stop, often of a group gone.
            timer.cancel()
            timer.join()


def run_bounded(path: Path, *args: str, max_bytes: int) -> subprocess.CompletedProcess[str] | None:
    """Like `run` without input; None as soon as git writes more than `max_bytes`, stopping it.

    So output too large to use is never held in full.
    """
    output = bytearray()
    with _reading(path, args) as reading:
        for chunk in reading.chunks():
            output += chunk
            if len(output) > max_bytes:
                reading.stopped()
                return None
        returncode, stderr = reading.ended()
    return subprocess.CompletedProcess(
        reading.command, returncode, output.decode("utf-8", "surrogateescape"), stderr
    )


def read_lines(path: Path, *args: str) -> Generator[str]:
    """The lines git writes, as it writes them; raises GitError if it fails.

    Read only as far as needed, e.g. a walk until some commits have come: closing the iterator
    early (`contextlib.closing`) stops git, with what it started, also once git itself ended.
    Within `git.timeout` overall.
    """
    with _reading(path, args) as reading:
        rest = b""
        for chunk in reading.chunks():
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                yield line.decode("utf-8", "surrogateescape")
        if rest:
            yield rest.decode("utf-8", "surrogateescape")
        returncode, stderr = reading.ended()
    if returncode != 0:
        result = subprocess.CompletedProcess(reading.command, returncode, None, stderr)
        raise GitError(f"`git {' '.join(args)}` failed in {path}: {processes.failure_text(result)}")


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


def lines(output: str) -> list[str]:
    """The lines of what git listed, e.g. refs: ended at a LF alone, as git ends them.

    Not at what else `splitlines` takes for a line end, as CR or U+2028, which a name may hold;
    a ref name holds no LF (git check-ref-format), so this frames it whole. Empty lines are left
    out, as the one after the last LF.
    """
    return [line for line in output.split("\n") if line]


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
        main = Path(worktree_list(path)[0].path).resolve()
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
    working_tree: str
    unmerged: bool = False
    orig_path: str | None = None  # the path before a rename or copy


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
    def unstaged(self) -> int:
        """Files changed in the working tree but not staged."""
        return sum(self._tracked(entry) and entry.working_tree != "." for entry in self.entries)

    @property
    def untracked(self) -> int:
        """Untracked files; an untracked directory counts once."""
        return sum(entry.index == "?" for entry in self.entries)

    @property
    def unmerged(self) -> int:
        """Files with merge conflicts."""
        return sum(entry.unmerged for entry in self.entries)

    @staticmethod
    def _tracked(entry: Entry) -> bool:
        return not entry.unmerged and entry.index != "?"


def check_names(branch: str | None, upstream: str | None = None) -> None:
    """Raises NotUTF8Error for a Branch or upstream that is not UTF-8.

    For one that is stored or shown with a Checkout: with its bytes replaced, it may name another.
    """
    if branch is not None:
        check_utf8(branch, "branch", "rename it with `git branch -m`")
    if upstream is not None:
        check_utf8(upstream, "upstream", "set another with `git branch --set-upstream-to`")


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
            entries.append(Entry(parts[9], parts[1][0], parts[1][1], orig_path=next(fields)))
        elif field.startswith("u "):
            parts = field.split(" ", 10)
            entries.append(Entry(parts[10], parts[1][0], parts[1][1], unmerged=True))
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
    return tuple(sorted(line.removeprefix("refs/heads/") for line in lines(output)))


def is_null(object_id: str) -> bool:
    """Whether an object ID is git's for "none": all zeros, 40 of them in SHA-1, 64 in SHA-256."""
    return set(object_id) == {"0"}


@dataclass(frozen=True)
class WorktreeRecord:
    """A working tree as `git worktree list --porcelain` lists it: its path and its attributes.

    Attributes by name, e.g. `HEAD`, `branch`, `bare`, `locked`, `prunable`; a flag holds "".
    """

    path: str  # as git gives it, bytes that are not UTF-8 as surrogates
    attributes: Mapping[str, str]


def worktree_list(path: Path) -> list[WorktreeRecord]:
    """The working trees of the repository at `path`: the main one, or the bare repository, first.

    Records end at an empty line and fields at a LF, as git writes them; not at what else
    `splitlines` takes for a line end, as CR or U+2028, which a path may hold. A path holding a LF
    is not supported: `--porcelain -z` (git 2.36) is the native format for it, to switch to once
    MIN_VERSION allows.
    """
    found: list[WorktreeRecord] = []
    for record in read(path, "worktree", "list", "--porcelain").split("\n\n"):
        first, *fields = lines(record) or [""]
        if not first.startswith("worktree "):
            continue  # after the last record
        attributes: dict[str, str] = {}
        for field in fields:
            key, _, value = field.partition(" ")
            attributes[key] = value
        found.append(WorktreeRecord(first.removeprefix("worktree "), attributes))
    return found


@dataclass(frozen=True)
class LinkedWorktree:
    """A linked worktree as git lists it; the main working tree is not one."""

    name: str  # its admin directory: <common dir>/worktrees/<name>; kept when moved
    path: Path
    head: str | None  # None on an unborn branch
    branch: str | None  # None when HEAD is detached
    lock_reason: str | None  # None unless locked; empty if locked without a reason; only shown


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
    listed = worktree_list(top)
    names = _worktree_names(common_dir)
    found: list[LinkedWorktree] = []
    for record in listed[1:]:  # the first is the main working tree
        path = Path(record.path)
        attributes = record.attributes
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
                lock_reason=None if (reason := attributes.get("locked")) is None else utf8(reason),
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
    message: str  # only to show and to read: bytes that are not UTF-8 as `�`


def _reflog(top: Path, *args: str) -> list[ReflogEntry]:
    """Reflog entries as `git log --walk-reflogs` lists them: newest first, ref by ref."""
    output = read(
        top,
        "log",
        "--walk-reflogs",
        "--no-show-signature",
        "--date=iso-strict",
        "-z",  # each entry ends at a NUL: its message may hold a CR or U+2028
        "--format=%H%x1f%gD%x1f%gs",
        *args,
    )
    found: list[tuple[str, str, datetime, str]] = []
    for entry in filter(None, output.split("\0")):
        new, selector, message = entry.split("\x1f", 2)
        ref, _, date = selector.rpartition("@{")
        found.append((ref, new, datetime.fromisoformat(date.removesuffix("}")), message))
    previous: dict[str, str] = {}
    entries: list[ReflogEntry] = []
    for ref, new, at, message in reversed(found):
        entries.append(ReflogEntry(ref, previous.get(ref), new, at, utf8(message)))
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
    """The messages of these commits after their subjects, by commit; missing ones left out.

    Text only to show: bytes that are not UTF-8 as `�`.
    """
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
    return {
        fields[index]: utf8(fields[index + 1].strip("\n")) for index in range(0, len(fields) - 1, 2)
    }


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
    refs = lines(listed)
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
        return set((common_dir / "shallow").read_text(encoding="utf-8").split())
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
    """The remotes' names and URLs, without credentials.

    Picked from all of the config here: `--get-regexp` matches no name that is not UTF-8 in a
    UTF-8 locale, so a remote so named would go unseen.
    """
    result = run(top, "config", "-z", "--list")
    if result.returncode != 0:
        raise GitError(f"reading the remotes failed in {top}: {processes.failure_text(result)}")
    found: dict[str, str] = {}
    for entry in filter(None, result.stdout.split("\0")):
        key, _, url = entry.partition("\n")
        section, _, rest = key.partition(".")  # git writes section and key in lower case
        name, _, variable = rest.rpartition(".")
        if section == "remote" and variable == "url" and name:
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
