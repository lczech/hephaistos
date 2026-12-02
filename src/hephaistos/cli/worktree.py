from pathlib import Path
from typing import Annotated

import typer

from hephaistos.cli import tty
from hephaistos.cli.clone import (
    RefreshOption,
    RepoOption,
    active_text,
    branch_text,
    note_observed,
    observe_checkout,
    status_fields,
    status_text,
    worktree_path_text,
)
from hephaistos.cli.output import (
    JsonOption,
    TimeFormatOption,
    print_fields,
    print_json,
    print_table,
    time_formatter,
    utf8_only,
)
from hephaistos.core import serialize
from hephaistos.core.config import TimeFormat
from hephaistos.core.db.sessions import ReadSession, read_session
from hephaistos.core.observers import clones as observer
from hephaistos.core.registry import clones, machines, repositories
from hephaistos.core.registry.clones import CloneDetails
from hephaistos.core.state.worktrees import WorktreeState
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import short_id
from hephaistos.core.utils.paths import Paths, short_path

app = typer.Typer(no_args_is_help=True, help="Worktrees: linked working trees of clones.")

TargetArgument = Annotated[
    str,
    typer.Argument(
        help="A path in the worktree, or its name (git's, usually its directory's)."
        " Default: the current directory.",
        callback=utf8_only,
    ),
]


def _lock_text(worktree: WorktreeState) -> str:
    """Whether the Worktree is locked, with git's reason if it has one."""
    if worktree.lock_reason is None:
        return "no"
    return worktree.lock_reason or "yes"


@app.command("list")
def list_(
    *,
    repo: RepoOption = None,
    refresh: RefreshOption = False,
    time_format: TimeFormatOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the worktrees."""
    paths = Paths.from_environment()
    if refresh:
        observer.observe(paths)
    with read_session(paths) as session:
        repository_id = repositories.by_name(session, repo).id if repo else None
        if as_json:
            print_json(serialize.worktrees_json(session, repository_id=repository_id))
            return
        found = [
            (worktree, details)
            for details in clones.details(session, repository_id=repository_id)
            for worktree in details.worktrees
        ]
    formatted = time_formatter(time_format, TimeFormat.RECENT)
    print_table(
        ["repository", "clone", "branch", "status", "active", "observed", "path"],
        [
            [
                details.repository.name,
                short_path(details.clone.display_path),
                branch_text(worktree),
                status_text(worktree),
                active_text(worktree.active_at, formatted),
                formatted(worktree.observed_at.datetime),
                worktree_path_text(worktree, details.clone),
            ]
            for worktree, details in found
        ],
    )


type Found = tuple[WorktreeState, CloneDetails]


def _by_path(session: ReadSession, path: Path) -> Found:
    """The Worktree that `path` lies in, with its Clone."""
    checkout = clones.find_checkout(session, path)
    if checkout.worktree is None:
        shown = short_path(checkout.clone.clone.display_path)
        raise HephaistosError(f"{path} is in the clone at {shown}, not in a worktree")
    return checkout.worktree, checkout.clone


def _named(session: ReadSession, name: str) -> list[Found]:
    """The Worktrees with this name, with their Clones."""
    return [
        (worktree, details)
        for details in clones.details(session)
        for worktree in details.worktrees
        if worktree.name == name
    ]


def _by_name(session: ReadSession, name: str) -> Found:
    """The Worktree with this name and its Clone, asking the user if several Clones have one."""
    matches = _named(session, name)
    if not matches:
        raise HephaistosError(f"no worktree at or named {name}")
    if len(matches) == 1:
        return matches[0]
    shown = [short_path(worktree.path) for worktree, _ in matches]
    if not tty.interactive():
        raise HephaistosError(
            f"several worktrees are named {name}; give a path:\n"
            + "\n".join(f"  {path}" for path in shown)
        )
    heading = f"Several worktrees are named {name}:"
    return matches[tty.choose(heading, shown, "Show")]


def find_worktree(session: ReadSession, target: str) -> Found:
    """The Worktree at a path, or else with a name, with its Clone."""
    path = Path(target)
    return _by_path(session, path) if path.exists() else _by_name(session, target)


@app.command()
def show(
    target: TargetArgument = ".",
    *,
    refresh: RefreshOption = False,
    time_format: TimeFormatOption = None,
    as_json: JsonOption = False,
) -> None:
    """Show a worktree."""
    paths = Paths.from_environment()
    if Path(target).exists():
        observe_checkout(paths, Path(target), refresh=refresh)
    elif refresh:
        observer.observe(paths)
    else:
        with read_session(paths) as session:
            known = bool(_named(session, target))
        if not known:
            note_observed(observer.observe(paths), f"no worktree named {target} was known")
    with read_session(paths) as session:
        worktree, details = find_worktree(session, target)
        observers = machines.names(session, [worktree.observed_by])
    if as_json:
        print_json(serialize.worktree_json(worktree, details, observers))
        return
    formatted = time_formatter(time_format, TimeFormat.FULL)
    print_fields(
        [
            ("repository", details.repository.name),
            ("clone", short_path(details.clone.display_path)),
            ("name", worktree.name),
            ("id", str(worktree.id)),
            ("path", short_path(worktree.path)),
            ("locked", _lock_text(worktree)),
            ("active", active_text(worktree.active_at, formatted)),
            ("observed", formatted(worktree.observed_at.datetime)),
            ("observed by", observers.get(worktree.observed_by) or short_id(worktree.observed_by)),
            ("present", "yes" if worktree.present else "no"),
            ("head", worktree.head or "(no commits)"),
            ("branch", branch_text(worktree)),
            *status_fields(worktree),
            ("error", worktree.error or "-"),
        ]
    )
