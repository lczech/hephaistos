import shlex
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from hephaistos.cli import tty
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
from hephaistos.core.db.sessions import ReadSession, read_session, write_session
from hephaistos.core.observers import clones as observer
from hephaistos.core.registry import clones, repositories
from hephaistos.core.registry.clones import Candidate, Clone, CloneDetails
from hephaistos.core.state.checkouts import CheckoutState
from hephaistos.core.state.worktrees import WorktreeState
from hephaistos.core.utils.errors import HephaistosError
from hephaistos.core.utils.ids import id_datetime, short_id
from hephaistos.core.utils.paths import Paths, shell_path, short_path
from hephaistos.core.utils.text import number_text

app = typer.Typer(no_args_is_help=True, help="Clones: git clones of repositories.")

HERE = Path()
PathArgument = Annotated[
    Path,
    typer.Argument(help="A path in the clone or its worktrees. Default: the current directory."),
]
RepoOption = Annotated[
    str | None,
    typer.Option("--repo", "-r", help="Name of the repository.", callback=utf8_only),
]


ImportHistoryOption = Annotated[
    bool,
    typer.Option(
        "--import-history",
        help="Record the git activity the reflogs still hold, rather than from now on.",
    ),
]
RefreshOption = Annotated[
    bool, typer.Option("--refresh", help="Observe first, rather than show the last observation.")
]


def note_observed(result: observer.Result, reason: str) -> None:
    """Says on stderr that a command observed first, unasked, and why."""
    events = number_text(len(result.events), "event")
    typer.echo(f"Observed first, because {reason} ({events})", err=True)


def observe_checkout(paths: Paths, path: Path, *, refresh: bool) -> None:
    """Observes the Clone of `path` if asked, or if the stored state is out of date."""
    result = observer.observe_checkout(paths, path, refresh=refresh)
    if result is not None and not refresh:
        note_observed(result, "the stored state is out of date")


def imported_text(result: observer.Result, of: str) -> str:
    """How many Events of `of` history an observation read from reflogs, as `; imported …`.

    Only Events that reflogs dated count: a Worktree found now, for one, is no history.
    """
    imported = sum(event.occurred_at is not None for event in result.events)
    return f"; imported {number_text(imported, 'event')} of {of} history"


def branch_text(state: CheckoutState) -> str:
    """The branch as shown in lists: its name, or `(detached)`."""
    return state.branch or "(detached)"


def active_text(at: datetime | None, formatted: Callable[[datetime], str]) -> str:
    """When HEAD last moved, formatted; `-` if unknown."""
    return "-" if at is None else formatted(at)


def status_text(state: CheckoutState) -> str:
    """The status as lists show it: `clean`, `+2 ~3 ?1 !1 ↑1 ↓2`, or a condition."""
    if not state.present:
        return "missing"
    if state.error is not None:
        return "failed"
    if state.staged is None:
        return "bare"
    counts = (
        ("+", state.staged),
        ("~", state.unstaged),
        ("?", state.untracked),
        ("!", state.unmerged),
        ("↑", state.ahead),
        ("↓", state.behind),
    )
    return " ".join(f"{symbol}{count}" for symbol, count in counts if count) or "clean"


def _count_text(value: int | None) -> str:
    """A count as `show` prints it; `-` if unknown or not applicable."""
    return "-" if value is None else str(value)


def status_fields(state: CheckoutState) -> list[tuple[str, str]]:
    """A Checkout's status, as `show` prints it."""
    return [
        ("status", status_text(state)),
        ("upstream", state.upstream or "-"),
        ("ahead", _count_text(state.ahead)),
        ("behind", _count_text(state.behind)),
        ("staged", _count_text(state.staged)),
        ("unstaged", _count_text(state.unstaged)),
        ("untracked", _count_text(state.untracked)),
        ("unmerged", _count_text(state.unmerged)),
    ]


def worktree_path_text(worktree: WorktreeState, clone: Clone) -> str:
    """A Worktree's path as shown: relative to its Clone if inside it, else in full."""
    for top in (clone.display_path, clone.resolved_path):
        if worktree.path.is_relative_to(top):
            return str(worktree.path.relative_to(top))
    return short_path(worktree.path)


def worktree_lines(details: CloneDetails) -> list[tuple[str, str]]:
    """A Clone's Worktrees, one `show` line each."""
    return [
        (
            "worktree",
            "  ".join(
                [
                    worktree_path_text(worktree, details.clone),
                    branch_text(worktree),
                    status_text(worktree),
                ]
            ),
        )
        for worktree in details.worktrees
    ]


def _confirm(question: str, action: str, *, yes: bool) -> None:
    """Asks the user to confirm, unless `yes`; aborts unless they do."""
    if not yes:
        tty.confirm(question, default=True, action=action)


def _new_repository(name: str, why: str, *, yes: bool) -> str:
    """`name` for a new Repository, once the user agreed; `why` it is needed starts the question."""
    repositories.NAMES.check(name)
    _confirm(
        f"{why}; register it as a clone of a new repository {name}?",
        f"register it with a new repository {name}",
        yes=yes,
    )
    return name


def _choose_repository(
    session: ReadSession, candidate: Candidate, repo: str | None, *, yes: bool
) -> tuple[str, bool]:
    """The Repository to register `candidate` in, and whether it is new; asks unless `yes`.

    The one given, or the matching one; a new one if none.
    """
    shown = short_path(candidate.display_path)
    if repo is not None:
        if (existing := repositories.find(session, repo)) is not None:
            return existing.name, False
        return _new_repository(repo, f"No repository is named {repo}", yes=yes), True
    matches = [repository.name for repository in clones.matching(session, candidate)]
    if len(matches) > 1:
        if yes or not tty.interactive():
            raise HephaistosError(f"{shown} matches {', '.join(matches)}; choose one with --repo")
        heading = f"{shown} matches several repositories:"
        return matches[tty.choose(heading, matches, "Register it as a clone of")], False
    if matches:
        [match] = matches
        _confirm(
            f"Register {shown} as a clone of {match}?",
            f"register it as a clone of {match}",
            yes=yes,
        )
        return match, False
    name = candidate.suggested_name
    if name is None:
        raise HephaistosError(
            f"no repository matches {shown}, and its remote and directory give no name;"
            " choose one with --repo"
        )
    if (taken := repositories.find(session, name)) is not None:
        raise HephaistosError(
            f"no repository matches {shown}, and the name {taken.name} is taken by an unrelated"
            " repository; choose another with --repo"
        )
    return _new_repository(name, f"No repository matches {shown}", yes=yes), True


@app.command()
def register(
    path: PathArgument = HERE,
    *,
    repo: RepoOption = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Register without asking, in a new repository if needed.")
    ] = False,
    import_history: ImportHistoryOption = False,
) -> None:
    """Register a git clone as a clone of a repository, a new one if none matches, and observe it.

    It matches the repositories it shares a root commit or remote with, else one without clones
    named after its remote or directory.
    """
    paths = Paths.from_environment()
    with read_session(paths) as session:
        candidate = clones.inspect(path)
        repository, new = _choose_repository(session, candidate, repo, yes=yes)
    # Asking happens above, so the write transaction never waits for input.
    with write_session(paths) as session:
        if new:
            repositories.register(session, repository)
        clone = clones.register(session, repository, candidate, import_history=import_history)
    # Observing right away finds its Worktrees and starts its git activity from now.
    result = observer.observe(paths, [clone.id])
    of = f"a new repository {repository}" if new else repository
    registered = f"Registered clone {short_path(clone.display_path)} of {of}"
    if result.worktrees:
        registered += f", with {number_text(result.worktrees, 'worktree')}"
    if import_history:
        registered += imported_text(result, "its")
    typer.echo(registered)


@app.command("list")
def list_(
    *,
    repo: RepoOption = None,
    refresh: RefreshOption = False,
    time_format: TimeFormatOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the clones."""
    paths = Paths.from_environment()
    if refresh:
        observer.observe(paths)
    with read_session(paths) as session:
        repository_id = repositories.by_name(session, repo).id if repo else None
        if as_json:
            print_json(serialize.clones_json(session, repository_id=repository_id))
            return
        found = clones.details(session, repository_id=repository_id)
    formatted = time_formatter(time_format, TimeFormat.RECENT)
    print_table(
        ["repository", "branch", "status", "active", "observed", "filesystem", "path"],
        [
            [
                details.repository.name,
                branch_text(details.state),
                status_text(details.state),
                active_text(details.state.active_at, formatted),
                formatted(details.state.observed_at.datetime),
                details.filesystem.name,
                short_path(details.clone.display_path),
            ]
            for details in found
        ],
    )


@app.command()
def show(
    path: PathArgument = HERE,
    *,
    refresh: RefreshOption = False,
    time_format: TimeFormatOption = None,
    as_json: JsonOption = False,
) -> None:
    """Show the clone that a path lies in, also through one of its worktrees."""
    paths = Paths.from_environment()
    observe_checkout(paths, path, refresh=refresh)
    with read_session(paths) as session:
        details = clones.find(session, path)
        observers = serialize.observer_names(session, [details])
    if as_json:
        print_json(serialize.clone_json(details, observers))
        return
    clone, state = details.clone, details.state
    formatted = time_formatter(time_format, TimeFormat.FULL)
    print_fields(
        [
            ("repository", details.repository.name),
            ("id", str(clone.id)),
            ("path", short_path(clone.display_path)),
            ("resolved path", str(clone.resolved_path)),
            ("filesystem", details.filesystem.name),
            ("created", formatted(id_datetime(clone.id))),
            ("active", active_text(state.active_at, formatted)),
            ("observed", formatted(state.observed_at.datetime)),
            ("observed by", observers.get(state.observed_by) or short_id(state.observed_by)),
            ("present", "yes" if state.present else "no"),
            ("bare", "yes" if state.bare else "no"),
            ("head", state.head or "(no commits)"),
            ("branch", branch_text(state)),
            *status_fields(state),
            ("branches", ", ".join(state.branches) or "-"),
            *(("remote", f"{name}  {url}") for name, url in sorted(state.remotes.items())),
            *(("root commit", commit) for commit in state.root_commits),
            ("error", state.error or "-"),
            *worktree_lines(details),
        ]
    )


@app.command()
def unregister(path: PathArgument = HERE) -> None:
    """Unregister the clone that a path lies in; its files stay untouched."""
    paths = Paths.from_environment()
    with read_session(paths) as session:
        unregistering = clones.find_to_unregister(session, path)
    with write_session(paths) as session:
        clones.unregister(session, unregistering)
        [summary] = repositories.summaries(session, unregistering.repository.id)
    name = unregistering.repository.name
    shown = short_path(unregistering.clone.display_path)
    typer.echo(f"Unregistered clone {shown} of {name} (files untouched)")
    if not summary.clones:
        typer.echo(
            f"{name} has no clones left;"
            f" unregister it with `hephaistos repo unregister {shlex.quote(name)}`"
        )


@app.command()
def move(
    old: Annotated[Path, typer.Argument(help="Where the clone was.")],
    new: Annotated[Path, typer.Argument(help="Where it is now.")],
    *,
    nested: Annotated[
        bool, typer.Option("--nested", help="Also the clones inside it, moved along.")
    ] = False,
) -> None:
    """Record that a clone was moved: move its directory first (e.g. with `mv`).

    Its worktrees must be linked to it again first, with `git worktree repair`.
    """
    paths = Paths.from_environment()
    with read_session(paths) as session:
        planned = clones.moves(session, old, new, nested=nested)
        left = [] if nested else clones.nested_clones(session, planned[0].clone)
    with write_session(paths) as session:
        clones.move(session, planned)
    observer.observe(paths, [moving.clone.clone.id for moving in planned])
    for moving in planned:
        typer.echo(
            f"Moved clone {short_path(moving.clone.clone.display_path)}"
            f" of {moving.clone.repository.name} to {short_path(moving.to.display_path)}"
        )
    hints = [
        (inner.clone.display_path, place)
        for inner in left
        if (place := planned[0].place_of(inner)).is_dir()
    ]
    if hints:
        typer.echo("Clones inside it, also moved? Record them with:")
        for was, now in hints:
            typer.echo(f"  hephaistos clone move {shell_path(was)} {shell_path(now)}")
