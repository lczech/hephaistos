"""What changed in a working tree between two revisions, as git compares them; nothing stored.

A revision is `index`, `working-tree`, or a commit, by anything git resolves to one (`HEAD`,
`main~2`); a commit alone is compared with its first parent. Without revisions, the changes come
in the groups `git status` shows; for one file, also git's patch and both its versions; for all
of a comparison's files, their patches, a page at a time. Only git's commands meant for scripts
run, never external diff tools or text conversions, and none takes a lock.
"""

import functools
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal

from hephaistos.core.utils import git, processes
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.text import check_utf8, is_utf8, utf8

INDEX = "index"
WORKING_TREE = "working-tree"
HEAD = "HEAD"

DIRECTORY_FILES = 10_000  # files of a new directory counted; beyond, it says that there are more
BINARY_PROBE = 8000  # bytes in which a NUL makes a file binary, as git decides it

type GroupName = Literal["staged", "unstaged", "untracked", "unmerged", "changes"]

_SAFE = ("--no-ext-diff", "--no-textconv")  # git's own diff of the files' bytes
_DIFF = ("diff", "--raw", "--numstat", "-z", "--no-abbrev", "-M", *_SAFE)
_RAW = ("diff", "--raw", "-z", "--no-abbrev", "-M", *_SAFE)
# A patch as any client reads it, whatever the user's git config says about colours, prefixes
# and quoting paths.
_PATCH = (
    "-c",
    "core.quotePath=false",
    "diff",
    "--no-color",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    *_SAFE,
)


class ChangesError(HephaistosError):
    """A revision or path that cannot be compared here."""


@dataclass(frozen=True)
class Change:
    """A changed file, or a new directory (its path ending in `/`) with the files in it.

    Lines are counted for text; sizes, in bytes, are given for files without counted lines.
    """

    path: str
    status: str  # git's letter: A, M, D, R, T; U unmerged; ? untracked
    orig_path: str | None = None  # the path before a rename
    added: int | None = None  # None for binary files, those too large, and directories
    deleted: int | None = None
    binary: bool = False
    size: int | None = None  # of the new version; None if deleted, or not needed
    old_size: int | None = None  # of the old version; None if added, or not needed
    files: int | None = None  # in a new directory, at most DIRECTORY_FILES
    more_files: bool = False  # a new directory with more than DIRECTORY_FILES


@dataclass(frozen=True)
class Group:
    """Changes from one revision to another, sorted by path; at most a limit of them."""

    name: GroupName
    base: str  # the revision compared from
    target: str  # and to
    changes: tuple[Change, ...]
    count: int  # all of them, also those beyond the limit
    skipped: int = 0  # left out, as their paths are not UTF-8


@dataclass(frozen=True)
class Changes:
    """A working tree's changes, with its branch as `git status` says, if it was asked."""

    status: git.Status | None
    groups: tuple[Group, ...]
    skipped: int = 0  # changes left out, as their paths are not UTF-8: in all groups


def pathspec_for(path: str | None) -> list[str]:
    """The arguments limiting git to a path in the working tree; raises ChangesError if outside."""
    if path is None:
        return []
    parts = PurePosixPath(path).parts
    if not parts or PurePosixPath(path).is_absolute() or ".." in parts:
        raise _outside(path)
    check_utf8(path, "path", "rename it")
    return ["--", path]


def _outside(path: str) -> ChangesError:
    """The error for a path that does not lie within the Checkout."""
    return ChangesError(f"path is outside the checkout: {path!r}")


def _empty_tree(top: Path) -> str:
    """The empty tree's object ID, in the repository's hash."""
    return git.read(top, "hash-object", "-t", "tree", "--stdin", stdin="")


def _resolved(top: Path, revision: str) -> str:
    """`index`, `working-tree`, or the commit a revision names.

    An unborn HEAD is the empty tree, and so is the empty tree's ID, which `commit_revisions` gives
    for a commit without parents.
    """
    if revision in (INDEX, WORKING_TREE):
        return revision
    if revision:
        if commit := git.commit(top, revision):
            return commit
        if revision == HEAD and git.run(top, "symbolic-ref", "--quiet", HEAD).returncode == 0:
            return _empty_tree(top)
        if revision == _empty_tree(top):
            return revision
    raise ChangesError(git.missing_revision_text(top, revision))


def commit_revisions(top: Path, commit: str) -> tuple[str, str]:
    """The revisions a commit's changes are between: its first parent, and itself.

    A commit without parents is compared with the empty tree. Raises ChangesError if `commit`
    is not one here.
    """
    resolved = git.commit(top, commit) if commit else None
    if resolved is None:
        raise ChangesError(git.missing_revision_text(top, commit))
    return git.commit(top, f"{resolved}^1") or _empty_tree(top), resolved


def diff_arguments(base: str, target: str) -> list[str] | None:
    """What `git diff` compares two resolved revisions with; None for one with itself."""
    if base == target:
        return None
    if base == INDEX and target == WORKING_TREE:
        return []
    if base == WORKING_TREE and target == INDEX:
        return ["-R"]
    reverse = base in (INDEX, WORKING_TREE)  # git compares a commit only to them
    commit, other = (target, base) if reverse else (base, target)
    cached = ["--cached"] if other == INDEX else []
    commits = [commit] if other in (INDEX, WORKING_TREE) else [base, target]
    return [*cached, *(["-R"] if reverse else []), *commits]


@dataclass(frozen=True)
class _Raw:
    """A file as `git diff --raw` lists it."""

    status: str
    path: str
    orig_path: str | None
    old_object: str
    new_object: str


def _parse_diff(output: str) -> tuple[list[_Raw], dict[str, tuple[int | None, int | None]]]:
    """Parses `git diff --raw --numstat -z`: the files, and their lines added and deleted."""
    fields = output.split("\0")
    raws: list[_Raw] = []
    counts: dict[str, tuple[int | None, int | None]] = {}
    index = 0
    while index < len(fields) and fields[index].startswith(":"):
        _, _, old_object, new_object, status = fields[index][1:].split(" ")
        if status[0] in "RC":
            orig_path, path = fields[index + 1], fields[index + 2]
            index += 3
        else:
            orig_path, path = None, fields[index + 1]
            index += 2
        raws.append(_Raw(status[0], path, orig_path, old_object, new_object))
    while index < len(fields) and fields[index]:
        added, deleted, path = fields[index].split("\t", 2)
        index += 1
        if not path:  # a rename: the original path, then the new one, follow
            path = fields[index + 1]
            index += 2
        counts[path] = (
            None if added == "-" else int(added),
            None if deleted == "-" else int(deleted),
        )
    return raws, counts


def _object_sizes(top: Path, objects: set[str]) -> dict[str, int]:
    """The sizes of objects in git's database, in bytes."""
    if not objects:
        return {}
    listed = git.read(
        top,
        "cat-file",
        "--batch-check=%(objectname) %(objectsize)",
        stdin="\n".join(objects) + "\n",
    )
    sizes: dict[str, int] = {}
    for line in listed.splitlines():
        name, _, size = line.partition(" ")
        if size.isdecimal():
            sizes[name] = int(size)
    return sizes


def _file_size(path: Path) -> int | None:
    """A file's size in the working tree, without following a symlink; None if unreadable."""
    try:
        return path.lstat().st_size
    except OSError:
        return None


def _tracked(
    top: Path, raws: list[_Raw], counts: dict[str, tuple[int | None, int | None]]
) -> list[Change]:
    """Changes from `git diff`; binary files with their sizes."""
    binary = [raw for raw in raws if raw.status != "U" and counts.get(raw.path, (0, 0))[0] is None]
    sizes = _object_sizes(
        top,
        {
            name
            for raw in binary
            for name in (raw.old_object, raw.new_object)
            if not git.is_null(name)
        },
    )

    def size(name: str, path: str, *, exists: bool) -> int | None:
        if not exists:
            return None
        if git.is_null(name):  # "none", or in the working tree, which git did not hash
            return _file_size(top / path)
        return sizes.get(name)

    changes: list[Change] = []
    for raw in raws:
        added, deleted = counts.get(raw.path, (None, None))
        change = Change(raw.path, raw.status, raw.orig_path, added, deleted)
        if raw in binary:
            change = replace(
                change,
                binary=True,
                size=size(raw.new_object, raw.path, exists=raw.status != "D"),
                old_size=size(raw.old_object, raw.orig_path or raw.path, exists=raw.status != "A"),
            )
        changes.append(change)
    return changes


def _counted(top: Path, path: str, max_bytes: int) -> Change:
    """An untracked file's lines, all added; or its size, if binary or larger than `max_bytes`."""
    change = Change(path, "?")
    file = top / path
    size = _file_size(file)
    if size is None or file.is_symlink() or size > max_bytes:
        return replace(change, size=size)
    try:
        data = file.read_bytes()
    except OSError:
        return replace(change, size=size)
    if b"\0" in data[:BINARY_PROBE]:
        return replace(change, binary=True, size=size)
    lines = data.count(b"\n") + (not data.endswith(b"\n") and bool(data))
    return replace(change, added=lines, deleted=0)


def _directory(top: Path, path: str) -> Change:
    """A new directory with how many files are in it, as git lists them, and their size."""
    listed = git.read(
        top, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", path
    )
    files = [name for name in listed.split("\0") if name]
    counted = files[:DIRECTORY_FILES]
    sizes = [_file_size(top / name) for name in counted]
    return Change(
        path,
        "?",
        files=len(counted),
        more_files=len(files) > DIRECTORY_FILES,
        size=sum(size for size in sizes if size is not None),
    )


def _untracked(status: git.Status) -> list[Change]:
    """The untracked files and new directories, not counted yet."""
    return [Change(entry.path, "?") for entry in status.entries if entry.index == "?"]


def _untracked_deleted(change: Change) -> Change:
    """An untracked file or new directory, compared from the working tree: deleted."""
    if change.status != "?":
        return change
    return replace(
        change,
        status="D",
        added=change.deleted,
        deleted=change.added,
        size=None,
        old_size=change.size,
    )


def _untracked_counted(top: Path, path: str, max_bytes: int) -> Change:
    """An untracked file with its lines counted, or a new directory with its files."""
    return _directory(top, path) if path.endswith("/") else _counted(top, path, max_bytes)


def _group(  # noqa: PLR0913 - the group, then how to cut and count it
    top: Path,
    name: GroupName,
    base: str,
    target: str,
    changes: list[Change],
    *,
    limit: int,
    max_bytes: int,
) -> Group:
    """A group of these changes, sorted, and cut to `limit`; those not UTF-8 left out.

    Only the untracked files and new directories within it are counted, so that those beyond the
    limit cost nothing.
    """
    ordered = sorted(_supported(changes), key=lambda change: change.path)
    shown = tuple(
        _untracked_counted(top, change.path, max_bytes) if change.status == "?" else change
        for change in ordered[:limit]
    )
    return Group(name, base, target, shown, len(ordered), len(changes) - len(ordered))


def _supported(changes: list[Change]) -> list[Change]:
    """The changes whose paths, and original paths, are UTF-8.

    A file is asked for again by its path: never with its bytes replaced, which may name another.
    """
    return [
        change
        for change in changes
        if is_utf8(change.path) and (change.orig_path is None or is_utf8(change.orig_path))
    ]


def _status(top: Path, pathspec: list[str]) -> git.Status:
    """`git status` of the working tree or of a path in it, listing the files of new directories."""
    untracked = "all" if pathspec else "normal"
    status = git.parse_status(
        git.read(
            top,
            "--literal-pathspecs",
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            f"--untracked-files={untracked}",
            *pathspec,
        )
    )
    git.check_names(status.branch, status.upstream)  # the Checkout is shown with them
    return status


def _diff(top: Path, arguments: list[str], pathspec: list[str]) -> list[Change]:
    """The changes `git diff` finds with these arguments."""
    raws, counts = _parse_diff(git.read(top, "--literal-pathspecs", *_DIFF, *arguments, *pathspec))
    return _tracked(top, raws, counts)


def changes(  # noqa: PLR0913 - the optional ones are keyword-only
    top: Path,
    base: str | None = None,
    target: str | None = None,
    *,
    path: str | None = None,
    max_files: int,
    max_bytes: int,
) -> Changes:
    """The changes in the working tree at `top`, or below `path` in it.

    Between two revisions; without them, as `git status` groups them: staged (HEAD to index), not
    staged and untracked (index to working tree), and unmerged (HEAD to working tree, with git's
    conflict markers). A file staged and changed again is in two groups. Groups without changes
    are left out. Up to `max_files` per group; untracked files larger than `max_bytes` are not
    counted.
    """
    if (base is None) != (target is None):
        raise ChangesError("give both revisions to compare, or neither")
    pathspec = pathspec_for(path)
    if base is None or target is None:
        return _status_groups(top, pathspec, max_files, max_bytes)
    resolved = (_resolved(top, base), _resolved(top, target))
    arguments = diff_arguments(*resolved)
    found = [] if arguments is None else _diff(top, arguments, pathspec)
    status = None
    if WORKING_TREE in (base, target):  # untracked files are part of it
        status = _status(top, pathspec)
        if base != target:
            found += _untracked(status)
    group = _group(top, "changes", base, target, found, limit=max_files, max_bytes=max_bytes)
    if base == WORKING_TREE:  # from it, they are deleted
        group = replace(group, changes=tuple(map(_untracked_deleted, group.changes)))
    return Changes(status, (group,) if group.count else (), group.skipped)


def _status_groups(top: Path, pathspec: list[str], max_files: int, max_bytes: int) -> Changes:
    """The changes as `git status` groups them."""
    status = _status(top, pathspec)
    unmerged = {entry.path for entry in status.entries if entry.unmerged}
    staged = [
        change for change in _diff(top, ["--cached"], pathspec) if change.path not in unmerged
    ]
    unstaged = [change for change in _diff(top, [], pathspec) if change.path not in unmerged]
    conflicts: list[Change] = []
    if unmerged:
        counts = {}
        if status.head is not None:
            _, counts = _parse_diff(
                git.read(top, "--literal-pathspecs", *_DIFF, HEAD, "--", *sorted(unmerged))
            )
        conflicts = [Change(path, "U", None, *counts.get(path, (None, None))) for path in unmerged]
    group = functools.partial(_group, top, limit=max_files, max_bytes=max_bytes)
    groups = (
        group("unmerged", HEAD, WORKING_TREE, conflicts),
        group("staged", HEAD, INDEX, staged),
        group("unstaged", INDEX, WORKING_TREE, unstaged),
        group("untracked", INDEX, WORKING_TREE, _untracked(status)),
    )
    skipped = sum(group.skipped for group in groups)
    return Changes(status, tuple(group for group in groups if group.count), skipped)


@dataclass(frozen=True)
class Diff:
    """A file's change from one revision to another, and git's patch for it."""

    change: Change | None  # None if the file does not differ
    patch: str | None  # None without a change, for binary files, and those too large


@dataclass(frozen=True)
class Versions:
    """A file's contents in two revisions; None where it does not exist."""

    old: str | None
    new: str | None


def _file_path(path: str) -> list[str]:
    """The pathspec of a file; raises ChangesError for a directory."""
    if path.endswith("/"):
        raise ChangesError(f"{path}: Is a directory")
    return pathspec_for(path)


def _changed(top: Path, arguments: list[str], path: str) -> Change | None:
    """The file's change, if any: found among all, so that a rename is seen whole."""
    raws, _ = _parse_diff(git.read(top, *_RAW, *arguments))
    raw = next((raw for raw in raws if path in (raw.path, raw.orig_path)), None)
    if raw is None:
        return None
    paths = ["--", *([raw.orig_path] if raw.orig_path else []), raw.path]
    return next(iter(_diff(top, arguments, paths)), None)


def renamed_from(top: Path, base: str, target: str, path: str) -> str | None:
    """The path a file had in commit `base`, if `target` has it renamed to `path`; else None."""
    raws, _ = _parse_diff(git.read(top, *_RAW, base, target))
    return next((raw.orig_path for raw in raws if raw.status == "R" and raw.path == path), None)


def _untracked_file(top: Path, path: str) -> bool:
    """Whether git lists a file as untracked, not ignored."""
    listed = git.read(
        top, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", path
    )
    return path in listed.split("\0")


def _patch(  # noqa: PLR0913 - the change, then how
    top: Path,
    arguments: list[str],
    change: Change,
    max_bytes: int,
    context: int,
    *,
    untracked: bool = False,
) -> str | None:
    """The patch git makes for a change; None if binary, uncounted, or above `max_bytes`.

    `context` unchanged lines surround each hunk. An untracked file is compared with nothing:
    added, or deleted when compared from the working tree.
    """
    if change.binary or change.added is None:
        return None
    patch = (*_PATCH, f"--unified={context}")
    if untracked:
        sides = (change.path, "/dev/null") if change.status == "D" else ("/dev/null", change.path)
        result = git.run_bounded(top, *patch, "--no-index", "--", *sides, max_bytes=max_bytes)
        succeeded = (0, 1)  # 1: they differ
    else:
        paths = [*([change.orig_path] if change.orig_path else []), change.path]
        # All of it: `read` drops the final newline.
        result = git.run_bounded(
            top, "--literal-pathspecs", *patch, "-M", *arguments, "--", *paths, max_bytes=max_bytes
        )
        succeeded = (0,)
    if result is None:  # above max_bytes
        return None
    if result.returncode not in succeeded:
        raise git.GitError(f"`git diff` failed in {top}: {processes.failure_text(result)}")
    patch = utf8(result.stdout)
    return None if len(patch.encode()) > max_bytes else patch


def diff(  # noqa: PLR0913 - the comparison, then how
    top: Path, base: str, target: str, path: str, *, max_bytes: int, context: int = 3
) -> Diff:
    """A file's change from `base` to `target` in the working tree at `top`, with git's patch.

    A renamed file is found by its new path or its original one. An untracked file counts as
    added to the working tree, and deleted from it. Patches larger than `max_bytes` are left
    out; `context` lines surround each hunk, as git's `--unified`.
    """
    _file_path(path)
    arguments = diff_arguments(_resolved(top, base), _resolved(top, target))
    if arguments is None:
        return Diff(None, None)
    change = _changed(top, arguments, path)
    untracked = change is None and WORKING_TREE in (base, target) and _untracked_file(top, path)
    if untracked:
        change = _counted(top, path, max_bytes)
        if base == WORKING_TREE:
            change = _untracked_deleted(change)
    if change is None:
        return Diff(None, None)
    return Diff(change, _patch(top, arguments, change, max_bytes, context, untracked=untracked))


def _contents(top: Path, revision: str, path: str, max_bytes: int) -> str | None:
    """A file's contents in a resolved revision; None if it is not there.

    In the working tree, a file whose directories lead out of the Checkout through a symlink is not
    there either, as for git, which shows a tracked one as deleted; a symlink itself reads as its
    target. Raises ChangesError if too large.
    """
    if revision == WORKING_TREE:
        file = top / path
        # `pathspec_for` checks the path as written; a symlinked directory may still lead out.
        if not file.parent.resolve().is_relative_to(top.resolve()):
            return None
        if file.is_symlink():
            return utf8(str(file.readlink()))  # as git shows a symlink: its target, to show
        size = _file_size(file)
        if size is None or not file.is_file():
            return None
        if size > max_bytes:
            raise ChangesError(f"{path} is larger than {max_bytes:,} bytes")
        return file.read_bytes().decode("utf-8", "replace")
    name = f":{path}" if revision == INDEX else f"{revision}:{path}"
    size = git.run(top, "cat-file", "-s", name)
    if size.returncode != 0:
        return None
    if int(size.stdout) > max_bytes:
        raise ChangesError(f"{path} is larger than {max_bytes:,} bytes")
    result = git.run(top, "cat-file", "blob", name)  # all of it: `read` drops a final newline
    if result.returncode != 0:
        raise git.GitError(f"`git cat-file` failed in {top}: {processes.failure_text(result)}")
    return utf8(result.stdout)


def versions(top: Path, base: str, target: str, path: str, *, max_bytes: int) -> Versions:
    """A file's contents in `base` and `target`: before a rename, at its original path.

    Raises ChangesError for a version larger than `max_bytes`.
    """
    _file_path(path)
    resolved = (_resolved(top, base), _resolved(top, target))
    arguments = diff_arguments(*resolved)
    change = None if arguments is None else _changed(top, arguments, path)
    old_path = change.orig_path if change and change.orig_path else path
    new_path = change.path if change else path
    return Versions(
        _contents(top, resolved[0], old_path, max_bytes),
        _contents(top, resolved[1], new_path, max_bytes),
    )


@dataclass(frozen=True)
class Diffs:
    """A page of a comparison's diffs, each as `diff` gives it, in path order."""

    diffs: tuple[Diff, ...]
    new: dict[str, str | None] | None  # by path, the files' new versions, if asked for
    next: int | None  # where the next page starts, if there is one
    skipped: int = 0  # files left out, as their paths are not UTF-8


_PATCH_WORKERS = 8  # patches made at once: git mostly waits for the disk


def diffs(  # noqa: PLR0913 - the comparison, then how
    top: Path,
    base: str,
    target: str,
    *,
    max_files: int,
    max_bytes: int,
    context: int = 3,
    skip: int = 0,
    new: bool = False,
) -> Diffs:
    """The diffs of the files changed from `base` to `target`, a page of them from `skip` on.

    The files `changes` lists, up to `max_files`, but untracked ones; each with git's patch as
    `diff` makes it, and with `new` its new version as `versions` reads it: None without a patch,
    or if larger than `max_bytes`. A page holds up to `max_bytes` of them in all, at least one file.
    """
    resolved = (_resolved(top, base), _resolved(top, target))
    arguments = diff_arguments(*resolved)
    found = [] if arguments is None else _diff(top, arguments, [])
    supported = _supported(found)
    listed = sorted(supported, key=lambda change: change.path)[:max_files]
    skipped = len(found) - len(supported)

    def made(change: Change) -> tuple[Diff, str | None]:
        found = Diff(change, _patch(top, arguments or [], change, max_bytes, context))
        if not new or found.patch is None:  # no lines to show more of
            return found, None
        try:
            return found, _contents(top, resolved[1], change.path, max_bytes)
        except ChangesError:  # larger than max_bytes
            return found, None

    page: list[tuple[Diff, str | None]] = []
    held = 0
    at = skip
    with ThreadPoolExecutor(max_workers=_PATCH_WORKERS) as pool:
        while at < len(listed):
            for found, text in pool.map(made, listed[at : at + _PATCH_WORKERS]):
                size = len((found.patch or "").encode()) + len((text or "").encode())
                if page and held + size > max_bytes:
                    return _page(page, at, skipped, new=new)
                page.append((found, text))
                held += size
                at += 1
    return _page(page, None, skipped, new=new)


def _page(page: list[tuple[Diff, str | None]], at: int | None, skipped: int, *, new: bool) -> Diffs:
    texts = {found.change.path: text for found, text in page if found.change} if new else None
    return Diffs(tuple(found for found, _ in page), texts, at, skipped)
