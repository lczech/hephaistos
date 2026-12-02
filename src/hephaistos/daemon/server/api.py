"""The API: what the CLI's commands print with `--json`, as the same JSON, and actions.

Entities are addressed by ID, as names change. Lists come whole, except Events, which page
back with `before`, newest first; the log, back with `before` too; and tables' rows, with
`offset`. The changes of a Checkout and the diff of a file, only here: on the command line, git
shows them. The files of a Directory, by its absolute path, anywhere this user may list.
"""

import asyncio
import logging
import socket
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, cast, override

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import Field, JsonValue, TypeAdapter, ValidationError
from starlette.datastructures import QueryParams

from hephaistos.core import config, serialize
from hephaistos.core.db import raw
from hephaistos.core.db.sessions import ReadSession, read_session
from hephaistos.core.events import events
from hephaistos.core.events.kinds import Priority, PriorityName
from hephaistos.core.registry import clones, machines
from hephaistos.core.registry.mounts import mounts_of
from hephaistos.core.serialize import (
    API_VERSION,
    ChangesJson,
    CloneJson,
    ConfigJson,
    DiffFilesJson,
    DiffJson,
    DiffsJson,
    EventJson,
    EventKindJson,
    FilesJson,
    GraphJson,
    GraphLinesJson,
    HistoryJson,
    LogJson,
    MachineJson,
    PathsJson,
    Ref,
    RepositoryJson,
    RowsJson,
    TablesJson,
    TerminalJson,
    WorktreeJson,
)
from hephaistos.core.state import terminals, worktrees
from hephaistos.core.state.terminals import TerminalState
from hephaistos.core.terminals import actions as terminal_actions
from hephaistos.core.terminals.keeper import AttachedElsewhereError
from hephaistos.core.utils import (
    changes,
    commit_graph,
    file_search,
    files,
    graph,
    history,
    logs,
    times,
    tips,
)
from hephaistos.core.utils.logs import LevelName, ProcessName
from hephaistos.core.utils.paths import Paths, short_path
from hephaistos.core.utils.text import escaped
from hephaistos.daemon import checks, report
from hephaistos.daemon.about import about as about_of
from hephaistos.daemon.report import DaemonJson, StatusJson
from hephaistos.daemon.server.errors import CheckoutError, ErrorCheckoutJson, ErrorJson
from hephaistos.daemon.server.live import Invalidation, Live
from hephaistos.daemon.server.streams import MAX_CELLS, MIN_CELLS
from hephaistos.daemon.status import Check, Trigger
from hephaistos.daemon.watcher.worker import Done, PassFailed

DEFAULT_LIMIT = 20  # Events, as `event list` shows
DEFAULT_ROWS = 20  # as `db dump` shows
DEFAULT_RECORDS = 50  # as `log show` shows
DEFAULT_COMMITS = 50  # a page of a history


#: A JSON body: Pydantic refuses one not in UTF-8, or holding a lone surrogate escaped.
_JSON_BODY: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


class _UTF8Request(Request):
    r"""A request whose query and JSON body hold only UTF-8, as names and paths in them must.

    Starlette replaces bytes that are not UTF-8 in a query with `�`, which may name another
    file, and parses a body by `json`, which takes lone surrogates escaped, as `\udcff`, and
    other encodings. Here the query is decoded strictly, and the body parsed by Pydantic, which
    takes UTF-8 only: either refused with 400, where FastAPI reads them.
    """

    @property
    @override
    def query_params(self) -> QueryParams:
        if not hasattr(self, "_query_params"):
            sent = cast("bytes", self.scope["query_string"])
            try:
                # Percent-encoded, as ASGI has it; any other byte as Starlette takes it, as UTF-8.
                query = sent.decode()
                pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, errors="strict")
            except UnicodeDecodeError:
                text = sent.decode(errors="backslashreplace")
                shown = urllib.parse.unquote(text, errors="backslashreplace")
                raise HTTPException(
                    400, f"the query is not UTF-8: {escaped(shown)}; encode it in UTF-8"
                ) from None
            self._query_params = QueryParams(pairs)
        return self._query_params

    @override
    async def json(self) -> object:
        if not hasattr(self, "_json"):
            try:
                self._json = _JSON_BODY.validate_json(await self.body())
            except ValidationError as error:
                found = error.errors(include_url=False)[0]
                why = found.get("ctx", {}).get("error", found["msg"])
                raise HTTPException(
                    400, f"the body is not JSON in UTF-8 ({escaped(why)}); send JSON in UTF-8"
                ) from None
        return self._json


class _UTF8Route(APIRoute):
    """A route that reads its request as `_UTF8Request`, as FastAPI has it for custom requests."""

    @override
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handled(request: Request) -> Response:
            return await handler(_UTF8Request(request.scope, request.receive))

        return handled


# Every answer other than success has one shape; declaring it also replaces the 422 of FastAPI,
# which this Server never sends (`app.py` answers invalid parameters with 400).
router = APIRouter(
    prefix="/api",
    responses={"default": {"model": ErrorJson, "description": "Not a success: the error"}},
    route_class=_UTF8Route,
)

type Observe = Callable[[Trigger], Awaitable[Done | PassFailed]]  # the Watcher's pass
type RecordChecks = Callable[[Sequence[Check]], None]  # in the status of the Daemon

type Current = Invalidation | Literal["focus", "reconnect"]

#: What keeps each endpoint's answer current in a GUI: an invalidation of a live connection;
#: asking again when the GUI gains focus, for what changes by hand outside it; or only on
#: reconnecting, for what changes only with the Daemon.
KEPT_CURRENT: dict[str, tuple[Current, ...]] = {
    "/api/info": ("reconnect",),
    "/api/machines": ("data",),
    "/api/machines/{machine_id}": ("data",),
    "/api/repositories": ("data",),
    "/api/repositories/{repository_id}": ("data",),
    "/api/clones": ("data",),
    "/api/clones/{clone_id}": ("data",),
    "/api/worktrees": ("data",),
    "/api/worktrees/{worktree_id}": ("data",),
    "/api/terminals": ("data",),  # as observed: by the Watcher, or a CLI command
    "/api/terminals/{terminal_id}": ("data",),
    "/api/changes": ("data", "focus"),  # focus: files edited, which change no State
    "/api/diff": ("data", "focus"),
    "/api/diff/files": ("data", "focus"),
    "/api/diffs": ("data", "focus"),
    "/api/history": ("data", "focus"),  # focus: commits by hand, between the Watcher's passes
    "/api/graph": ("data", "focus"),  # focus: branches moved by hand, which change no State
    "/api/graph/lines": ("data", "focus"),
    "/api/files": ("data", "focus"),  # focus: files made or edited, which change no State
    "/api/files/paths": ("focus",),  # not on invalidations: listing all below may take seconds
    "/api/events": ("data",),
    "/api/events/kinds": ("reconnect",),
    "/api/events/{event_id}": ("data",),
    "/api/daemon": ("daemon", "focus"),  # focus: its systemd unit
    "/api/status": ("focus",),  # not by invalidations: it runs the checks, so only while shown
    "/api/config": ("focus",),
    "/api/db/tables": ("data",),
    "/api/db/tables/{table}": ("data",),
    "/api/log": ("log",),
}


class ApiVersionJson(TypedDict):
    """The API's version: clients need the same `major`, and `minor` for what it added."""

    major: int
    minor: int


class InfoJson(TypedDict):
    """What a client checks first: the versions of hephaistos and its API, and the Machine."""

    version: str
    api: ApiVersionJson
    machine: Ref
    home: str  # this user's home directory here, so clients can show paths as `~/…`


def _not_found(what: str, entity_id: uuid.UUID) -> HTTPException:
    """The error for an ID that names nothing."""
    return HTTPException(404, f"no {what} with ID {entity_id}")


def _absent_clone(session: ReadSession, clone_id: uuid.UUID) -> HTTPException:
    """Why a Clone is not among the current ones: 410 if it was unregistered, else 404."""
    if not clones.was_unregistered(session, clone_id):
        return _not_found("clone", clone_id)
    where = short_path(clones.paths(session, [clone_id])[clone_id])
    return CheckoutError(
        410,
        f"the clone at {where} was unregistered; its files are untouched",
        ErrorCheckoutJson(clone=str(clone_id), worktree=None, gone="clone"),
    )


def _absent_worktree(session: ReadSession, worktree_id: uuid.UUID) -> HTTPException:
    """Why a Worktree is not among the current ones: 410 if it or its Clone is gone, else 404."""
    clone_id = worktrees.clone_ids(session, [worktree_id]).get(worktree_id)
    if clone_id is None:
        return _not_found("worktree", worktree_id)
    where = f"the worktree at {short_path(worktrees.paths(session, [worktree_id])[worktree_id])}"
    gone: Literal["clone", "worktree"]
    if clones.was_unregistered(session, clone_id):
        gone, message = "clone", f"the clone of {where} was unregistered; its files are untouched"
    elif worktrees.was_removed(session, worktree_id):
        gone, message = "worktree", f"{where} was removed"
    else:
        return _not_found("worktree", worktree_id)
    checkout = ErrorCheckoutJson(clone=str(clone_id), worktree=str(worktree_id), gone=gone)
    return CheckoutError(410, message, checkout)


def _paths(request: Request) -> Paths:
    """The paths of the Machine this app serves."""
    return cast("Paths", request.app.state.paths)


PathsOf = Annotated[Paths, Depends(_paths)]


@router.get("/info")
def info(paths: PathsOf, request: Request) -> InfoJson:
    """Which hephaistos and API answer, on which Machine."""
    with read_session(paths) as session:
        machine = machines.this(session)
    return InfoJson(
        version=cast("str", request.app.state.version),
        api=ApiVersionJson(major=API_VERSION.major, minor=API_VERSION.minor),
        machine=Ref(id=str(machine.id), name=machine.name),
        home=str(Path.home()),
    )


@router.get("/machines")
def machine_list(paths: PathsOf) -> list[MachineJson]:
    """The Machines, as `machine list --json`."""
    with read_session(paths) as session:
        return serialize.machines_json(session)


@router.get("/machines/{machine_id}")
def machine_show(paths: PathsOf, machine_id: uuid.UUID) -> MachineJson:
    """A Machine, as `machine show --json`; this one with its setup."""
    with read_session(paths) as session:
        try:
            machine = machines.get(session, machine_id)
        except LookupError:
            raise _not_found("machine", machine_id) from None
        this = machine.id == session.machine_id
        return serialize.machine_json(
            machine,
            mounts_of(session, machine.id),
            this=this,
            setup=machines.local_setup(session, paths) if this else None,
        )


@router.get("/repositories")
def repository_list(paths: PathsOf) -> list[RepositoryJson]:
    """The Repositories, as `repo list --json`."""
    with read_session(paths) as session:
        return serialize.repositories_json(session)


@router.get("/repositories/{repository_id}")
def repository_show(paths: PathsOf, repository_id: uuid.UUID) -> RepositoryJson:
    """A Repository, as `repo show --json`."""
    with read_session(paths) as session:
        found = serialize.repositories_json(session, repository_id)
    if not found:
        raise _not_found("repository", repository_id)
    return found[0]


@router.get("/clones")
def clone_list(paths: PathsOf, repository: uuid.UUID | None = None) -> list[CloneJson]:
    """The Clones, or those of a Repository, as `clone list --json`."""
    with read_session(paths) as session:
        return serialize.clones_json(session, repository_id=repository)


@router.get("/clones/{clone_id}")
def clone_show(paths: PathsOf, clone_id: uuid.UUID) -> CloneJson:
    """A Clone, as `clone show --json`."""
    with read_session(paths) as session:
        found = serialize.clones_json(session, clone_id=clone_id)
        if not found:
            raise _absent_clone(session, clone_id)
    return found[0]


@router.get("/worktrees")
def worktree_list(paths: PathsOf, repository: uuid.UUID | None = None) -> list[WorktreeJson]:
    """The Worktrees, or those of a Repository, as `worktree list --json`."""
    with read_session(paths) as session:
        return serialize.worktrees_json(session, repository_id=repository)


@router.get("/worktrees/{worktree_id}")
def worktree_show(paths: PathsOf, worktree_id: uuid.UUID) -> WorktreeJson:
    """A Worktree, as `worktree show --json`."""
    with read_session(paths) as session:
        found = serialize.worktrees_json(session)
        for worktree in found:
            if worktree["id"] == str(worktree_id):
                return worktree
        raise _absent_worktree(session, worktree_id)


@router.get("/terminals")
def terminal_list(paths: PathsOf) -> list[TerminalJson]:
    """The Terminals of this Machine, as `terminal list --json`, as last observed."""
    with read_session(paths) as session:
        return serialize.terminals_json(session)


@router.get("/terminals/{terminal_id}")
def terminal_show(paths: PathsOf, terminal_id: uuid.UUID) -> TerminalJson:
    """A Terminal, as `terminal show --json`, as last observed."""
    with read_session(paths) as session:
        state = terminals.by_id(session, terminal_id)
        if state is None:
            raise _not_found("terminal", terminal_id)
        return serialize.terminal_json(session, state)


#: The size of a terminal emulator, in columns and rows.
Cells = Annotated[int, Field(ge=MIN_CELLS, le=MAX_CELLS)]


class TerminalCreateJson(TypedDict, total=False):
    """A Terminal to create, as `terminal create` does.

    In `directory`, absolute, else the home directory; named `name`, else by it; running
    `command`, else the login shell; at the size of the View about to show it, else that of tmux.
    """

    directory: str
    name: str
    command: list[str]
    columns: Cells
    rows: Cells


class TerminalRenameJson(TypedDict):
    """The new name of a Terminal."""

    name: str


class TerminalSizeJson(TypedDict, total=False):
    """The size of the View about to show a Terminal, else that of tmux."""

    columns: Cells
    rows: Cells


class TerminalCloseJson(TypedDict, total=False):
    """How to close a Terminal: `only_at_prompt`, refused with 409 if a program runs in it.

    With `only_detached`, one that a client shows is left as it is, for that client.
    """

    only_at_prompt: bool
    only_detached: bool


class TerminalClosedJson(TypedDict):
    """What became of a Terminal asked to close.

    `closed`, nothing of it left; `closing`, while processes of it are left; or, asked
    `only_detached`, `attached`: left as it is, as a client shows it.
    """

    became: Literal["closed", "closing", "attached"]


def _size(body: TerminalCreateJson | TerminalSizeJson | None) -> tuple[int, int] | None:
    if body and "columns" in body and "rows" in body:
        return body["columns"], body["rows"]
    return None


def _terminal_json(paths: Paths, found: TerminalState) -> TerminalJson:
    with read_session(paths) as session:
        return serialize.terminal_json(session, found)


@router.post("/terminals", status_code=201)
def terminal_create(paths: PathsOf, body: TerminalCreateJson | None = None) -> TerminalJson:
    """Creates a Terminal, as `terminal create` does, with the environment of the Daemon.

    The Terminal as observed right after: open, or ended if its command ended already.
    """
    body = body or {}
    directory = Path(body.get("directory") or Path.home())
    if not directory.is_absolute():
        raise HTTPException(400, f"directory {directory} is not absolute")
    command = body.get("command")
    if command is not None and not command:
        raise HTTPException(400, "command is empty")
    if "\0" in str(directory) or any("\0" in part for part in command or ()):
        raise HTTPException(400, "a directory or command contains a null byte")
    created = terminal_actions.create(
        paths, directory, name=body.get("name"), command=command, size=_size(body)
    )
    return _terminal_json(paths, created)


@router.patch("/terminals/{terminal_id}")
def terminal_rename(
    paths: PathsOf, terminal_id: uuid.UUID, body: TerminalRenameJson
) -> TerminalJson:
    """Renames a Terminal, as `terminal rename` does; refused if the name is taken."""
    try:
        return _terminal_json(paths, terminal_actions.rename(paths, terminal_id, body["name"]))
    except terminals.NoSuchTerminalError:
        raise _not_found("terminal", terminal_id) from None


@router.post("/terminals/{terminal_id}/close")
def terminal_close(
    paths: PathsOf, request: Request, terminal_id: uuid.UUID, body: TerminalCloseJson | None = None
) -> TerminalClosedJson:
    """Closes a Terminal, as `terminal close` does: its processes get SIGHUP.

    With `only_at_prompt`, one open whose shell is not at its prompt as it is about to close,
    e.g. running vim, or a command Terminal, is refused with 409, naming the program. With
    `only_detached`, one that a client shows, e.g. `terminal attach` or a Terminal View, as
    listed right before it closes, is left as it is (`attached`), before what runs counts: for a
    Terminal View that is not connected, which leaves it to that client. One whose processes
    ignore SIGHUP is `closing`, until none is left, which the Daemon looks for each second.
    """
    body = body or {}
    try:
        closed = _closed(
            paths,
            request,
            terminal_id,
            force=False,
            only_at_prompt=body.get("only_at_prompt", False),
            only_detached=body.get("only_detached", False),
        )
    except AttachedElsewhereError:
        return TerminalClosedJson(became="attached")
    return TerminalClosedJson(became="closed" if closed.closing is None else "closing")


@router.post("/terminals/{terminal_id}/kill", status_code=204)
def terminal_kill(paths: PathsOf, request: Request, terminal_id: uuid.UUID) -> None:
    """Kills a Terminal, as `terminal kill` does: SIGKILL first; for a closing one, what is left.

    What it cannot kill, e.g. a process of root, is refused with 400, naming it.
    """
    _closed(paths, request, terminal_id, force=True)


def _closed(  # noqa: PLR0913 - all but the first three keyword-only
    paths: Paths,
    request: Request,
    terminal_id: uuid.UUID,
    *,
    force: bool,
    only_at_prompt: bool = False,
    only_detached: bool = False,
) -> terminal_actions.Closed:
    """Closes a Terminal; one left closing, the Daemon looks at each second until it is gone.

    One killed with processes left that could not be killed is refused with what the CLI says.
    """
    closing = cast("Callable[[], None] | None", request.app.state.closing)
    try:
        closed = terminal_actions.close(
            paths,
            terminal_id,
            force=force,
            only_at_prompt=only_at_prompt,
            only_detached=only_detached,
        )
    except terminals.NoSuchTerminalError:
        raise _not_found("terminal", terminal_id) from None
    except terminal_actions.NotKilledError:
        if closing is not None:
            closing()
        raise
    if closed.closing is not None and closing is not None:
        closing()
    return closed


@router.post("/terminals/{terminal_id}/restore")
def terminal_restore(
    paths: PathsOf, terminal_id: uuid.UUID, body: TerminalSizeJson | None = None
) -> TerminalJson:
    """Starts a lost Terminal again, as attaching from the CLI does; one open or ended stays.

    At the size of the View about to show it. Refused for one ended whose screen went, and for
    one lost while processes of it are left, e.g. one that ignored SIGHUP.
    """
    try:
        restored = terminal_actions.restore(paths, terminal_id, size=_size(body))
    except terminals.NoSuchTerminalError:
        raise _not_found("terminal", terminal_id) from None
    return _terminal_json(paths, restored)


def _working_tree(
    paths: Paths, clone: uuid.UUID | None, worktree: uuid.UUID | None, *, bare: bool = False
) -> Path:
    """The working tree of a Clone or a Worktree on this Machine.

    A bare Clone's repository instead, if `bare` allows it, for what only compares commits.
    """
    if clone is not None and worktree is not None:
        raise HTTPException(400, "clone and worktree are mutually exclusive")
    if clone is None and worktree is None:
        raise HTTPException(400, "clone or worktree is required")
    with read_session(paths) as session:
        local = {details.clone.id for details in clones.on_this_machine(session)}
        for details in clones.details(session):
            if details.clone.id == clone:
                if details.state.bare and not bare:
                    raise HTTPException(
                        400, f"{details.clone.display_path} is bare: no working tree"
                    )
                top, lock = details.clone.resolved_path, None
                what = f"the clone at {short_path(details.clone.display_path)}"
                about = ErrorCheckoutJson(clone=str(clone), worktree=None, gone=None)
            elif found := next((wt for wt in details.worktrees if wt.id == worktree), None):
                top, lock = found.path, found.lock_reason
                what = f"the worktree at {short_path(found.path)}"
                about = ErrorCheckoutJson(
                    clone=str(details.clone.id), worktree=str(worktree), gone=None
                )
            else:
                continue
            if details.clone.id not in local:
                raise CheckoutError(404, f"{what} is on another machine", about)
            if not top.is_dir():
                # A locked Worktree may be away for a while; any other was moved or deleted.
                missing = " (no such directory)" if lock is None else f" (locked: {lock})"
                raise CheckoutError(404, f"{what} is missing{missing}", about)
            return top
        if clone is not None:
            raise _absent_clone(session, clone)
        raise _absent_worktree(session, cast("uuid.UUID", worktree))


def _commits_only(from_: str | None, to: str | None, commit: str | None) -> bool:
    """Whether a request compares only commits, which a bare Clone has too."""
    revisions = {from_, to} - {None}
    uncommitted = {changes.INDEX, changes.WORKING_TREE}
    return commit is not None or (bool(revisions) and not revisions & uncommitted)


def _revisions(top: Path, from_: str | None, to: str | None, commit: str | None) -> tuple[str, str]:
    """The revisions compared: `from` and `to`, or a commit's parent and itself."""
    if commit is not None:
        if from_ is not None or to is not None:
            other = "from" if from_ is not None else "to"
            raise HTTPException(400, f"commit and {other} are mutually exclusive")
        return changes.commit_revisions(top, commit)
    if from_ is None or to is None:
        missing = "from" if from_ is None else "to"
        raise HTTPException(400, f"{missing} is required unless commit is set")
    return from_, to


@router.get("/changes")
def changes_show(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    commit: str | None = None,
    path: str | None = None,
) -> ChangesJson:
    """What changed in a Clone's or Worktree's working tree, as git compares it, read now.

    From one revision to another (`index`, `working-tree`, or a commit, e.g. `HEAD`), or what a
    `commit` changed, with the commit; without them, in the groups `git status` shows. `path`
    limits it to a file or directory in the Checkout.
    """
    top = _working_tree(paths, clone, worktree, bare=_commits_only(from_, to, commit))
    limits = config.settings().gui.diff
    shown = None
    if commit is not None:
        shown = _shown_commit(paths, top, commit)
        if shown["commit"] is None:
            return serialize.changes_json(changes.Changes(None, ()), shown)
        from_, to = _revisions(top, from_, to, shown["commit"]["hash"])
    found = changes.changes(
        top, from_, to, path=path, max_files=limits.max_files, max_bytes=limits.max_bytes
    )
    return serialize.changes_json(found, shown)


def _shown_commit(paths: Paths, top: Path, name: str) -> serialize.ShownCommitJson:
    """A commit asked for, with where amends of it led if no branch, tag or HEAD leads to it."""
    shown = history.commit(top, name)
    amended_as = None
    if not shown.reachable:
        with read_session(paths) as session:
            amended_as = events.amended_as(session, shown.commit.hash if shown.commit else name)
    return serialize.shown_commit_json(name, shown, amended_as)


@router.get("/diff")
def diff_show(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    commit: str | None = None,
    path: str,
    context: Annotated[int, Query(ge=0)] = 3,
) -> DiffJson:
    """A file's change, as in `/api/changes`, with git's patch: `context` lines around each hunk."""
    top = _working_tree(paths, clone, worktree, bare=_commits_only(from_, to, commit))
    base, target = _revisions(top, from_, to, commit)
    max_bytes = config.settings().gui.diff.max_bytes
    found = changes.diff(top, base, target, path, max_bytes=max_bytes, context=context)
    return serialize.diff_json(found)


@router.get("/diffs")
def diffs_show(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    commit: str | None = None,
    context: Annotated[int, Query(ge=0)] = 3,
    skip: Annotated[int, Query(ge=0)] = 0,
    new: bool = False,
) -> DiffsJson:
    """The diffs of a comparison's files, as `/api/diff` gives each, but untracked files'.

    A page of them, from `skip` on, up to `gui.diff.max_bytes` in all; `next` asks for the rest.
    With `new`, the files' new versions too, as `/api/diff/files` has them.
    """
    top = _working_tree(paths, clone, worktree, bare=_commits_only(from_, to, commit))
    base, target = _revisions(top, from_, to, commit)
    limits = config.settings().gui.diff
    found = changes.diffs(
        top,
        base,
        target,
        max_files=limits.max_files,
        max_bytes=limits.max_bytes,
        context=context,
        skip=skip,
        new=new,
    )
    return serialize.diffs_json(found)


@router.get("/diff/files")
def diff_files(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    commit: str | None = None,
    path: str,
) -> DiffFilesJson:
    """A file's contents in both revisions, to show more of it around its changes."""
    top = _working_tree(paths, clone, worktree, bare=_commits_only(from_, to, commit))
    base, target = _revisions(top, from_, to, commit)
    found = changes.versions(
        top, base, target, path, max_bytes=config.settings().gui.diff.max_bytes
    )
    return DiffFilesJson(old=found.old, new=found.new)


_FILES_STATUS = {"invalid": 400, "missing": 404, "denied": 403, "unreadable": 500}  # by reason


@router.get("/files")
def files_list(
    path: str,
    *,
    fields: Annotated[list[files.Field] | None, Query()] = None,
) -> FilesJson:
    """What a Directory holds, read now, as `files list --json`: its entries by name, not below.

    `path` is absolute. Names and kinds always come; repeat `fields` for more: `size`,
    `modified`, and `git` for git's status inside a working tree.
    """
    try:
        found = files.listing(
            Path(path),
            frozenset(fields or ()),
            max_entries=config.settings().files.max_entries,
        )
    except files.FilesError as error:
        raise HTTPException(_FILES_STATUS[error.reason], str(error)) from None
    return serialize.files_json(found)


@router.get("/files/paths")
def files_paths(path: str, *, hidden: bool = True, ignored: bool = False) -> PathsJson:
    """The paths below a Directory, read now, as `files paths --json`: to find files by name.

    `path` is absolute. Hidden ones too unless `hidden` is false, as in the CLI; those git
    ignores only with `ignored`. At most `files.max_paths`, found within `files.search_seconds`;
    `stopped` says which ended it, if either.
    """
    settings = config.settings().files
    try:
        found = file_search.paths(
            Path(path),
            hidden=hidden,
            ignored=ignored,
            max_paths=settings.max_paths,
            seconds=settings.search_seconds,
        )
    except files.FilesError as error:
        raise HTTPException(_FILES_STATUS[error.reason], str(error)) from None
    return serialize.paths_json(found)


@router.get("/history")
def history_show(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    ref: str | None = None,
    path: str | None = None,
    search: str | None = None,
    all_refs: Annotated[bool, Query(alias="all")] = False,
    branches: graph.Branches | None = None,
    hide: Annotated[list[str] | None, Query()] = None,
    order: history.Order | None = None,
    tips_only: Annotated[bool, Query(alias="tips")] = False,
    keep: Annotated[list[str] | None, Query()] = None,
    start: str | None = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1)] = DEFAULT_COMMITS,
) -> HistoryJson:
    """The commits of a Clone or Worktree, newest first, as `git log` walks back from HEAD.

    Or from `ref`, or `all`: from all branches and tags, as `git log --all`; or from `branches`, as
    a graph of the Clone walks: all local ones (`local`) or those of its Checkouts and the default
    branch (`worktrees`), with the HEADs of all, detached ones too, less the branches in `hide`.
    With HEAD and the refs there are to walk from instead. In `order`, by date or topologically,
    each commit comes only after all its children, as a graph needs; else in the order of `git log`.
    `path` keeps those that changed a file or directory, following the renames of a file; `search`,
    those whose message has all of its words. A search for one hash (4 to 40 hex digits) also finds
    its commit, wherever it is, on the first page. The `next` of a page gives `start`, `path` and
    `skip` to go on where it ended, with the same `search`, `all`, `branches`, `hide` and `order`.

    With `tips` and `branches`, branch tips only, in one page: the commits where something happens
    (tips, HEADs, where lines part or join, the first commits), and in `lines` those between them,
    with the commits each leaves out (`tips.py`); without a path or search. Those in `keep` are
    kept too, where the walk has them, as if it started from them.
    """
    top = _working_tree(paths, clone, worktree, bare=True)
    if tips_only:
        if branches is None:
            raise HTTPException(400, "tips requires branches")
        if path is not None or search is not None:
            other = "path" if path is not None else "search"
            raise HTTPException(400, f"tips and {other} are mutually exclusive")
        known = history.refs(top)
        commit_graph.refresh_soon(top)
        starts = graph.starts(top, branches, hide or (), known)
        kept = tips.tips(top, starts, order=order or "topo", keep=keep or ())
        found = history.History(kept.commits, None)
        return serialize.history_json(known, found, lines=kept.lines)
    first = start is None and skip == 0
    if not first and start is None and not all_refs and branches is None:
        raise HTTPException(400, "start is required unless all or branches is set")
    after = None if first else history.Next(start, path, skip)
    starts = (
        None if branches is None else graph.starts(top, branches, hide or (), history.refs(top))
    )
    if order is not None:
        commit_graph.refresh_soon(top)  # in the background: this walk goes on without it
    found = history.history(
        top,
        ref,
        path,
        search=search,
        all_refs=all_refs,
        starts=starts,
        order=order,
        after=after,
        limit=limit,
    )
    anywhere = all_refs or starts is not None  # a hash searched for: where it is, anywhere
    named = history.by_hash(top, search, ref, path, all_refs=anywhere) if first else None
    return serialize.history_json(history.refs(top), found, named)


@router.get("/graph")
def graph_show(
    paths: PathsOf, *, clone: uuid.UUID | None = None, worktree: uuid.UUID | None = None
) -> GraphJson:
    """What a graph of the Clone of a Checkout shows besides its commits.

    Its commits come from `/api/history` with `branches`. This gives its default branch, how far
    each local branch is ahead of it and behind it, and the HEAD of each of its Checkouts, by
    their IDs where registered.
    """
    top = _working_tree(paths, clone, worktree, bare=True)
    known = history.refs(top)
    default = graph.default_branch(top, known)
    heads = graph.heads(top)
    return serialize.graph_json(
        known,
        default,
        heads,
        _checkout_ids(paths),
        standings=graph.standings(top, default, known),
        detached=graph.detached_standings(top, default, heads.found),
    )


@router.get("/graph/lines")
def graph_lines(  # noqa: PLR0913 - one parameter per choice
    paths: PathsOf,
    *,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    branches: graph.Branches,
    hide: Annotated[list[str] | None, Query()] = None,
    order: history.Order,
    until_commit: Annotated[list[str] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)],
) -> GraphLinesJson:
    """The commits of the walk of a graph as it lays them out: hashes, parents and refs only.

    The walk of `/api/history` with the same `branches`, `hide` and `order`, so that its graph is
    the same; up to `limit` commits, and only until each `until_commit` has come, e.g. the
    HEADs of the Checkouts, to know their lines before their pages are listed.
    """
    top = _working_tree(paths, clone, worktree, bare=True)
    starts = graph.starts(top, branches, hide or (), history.refs(top))
    commit_graph.refresh_soon(top)
    found = history.lines(top, starts, order=order, until_commits=until_commit or (), limit=limit)
    return serialize.graph_lines_json(found)


def _checkout_ids(paths: Paths) -> dict[Path, tuple[uuid.UUID, uuid.UUID | None]]:
    """The Clones and Worktrees on this Machine by their resolved paths: (Clone, Worktree)."""
    with read_session(paths) as session:
        local = {details.clone.id for details in clones.on_this_machine(session)}
        found: dict[Path, tuple[uuid.UUID, uuid.UUID | None]] = {}
        for details in clones.details(session):
            if details.clone.id not in local:
                continue
            found[details.clone.resolved_path.resolve()] = (details.clone.id, None)
            for each in details.worktrees:
                found[each.path.resolve()] = (details.clone.id, each.id)
    return found


@router.get("/events")
def event_list(  # noqa: PLR0913 - one parameter per filter
    paths: PathsOf,
    *,
    kind: Annotated[list[str] | None, Query()] = None,
    priority: PriorityName | None = None,
    machine: Annotated[list[uuid.UUID] | None, Query()] = None,
    since: str | None = None,
    repository: Annotated[list[uuid.UUID] | None, Query()] = None,
    clone: uuid.UUID | None = None,
    worktree: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=0)] = DEFAULT_LIMIT,
    before: uuid.UUID | None = None,
) -> list[EventJson]:
    """Events, newest first, as `event list --reverse --json`.

    `before` an Event pages back from it. `kind` as in `event list`; repeat it, `machine` or
    `repository` for several. `since` is a duration (`2h`) or a date; `limit` 0 for all.
    """
    since_time = _time("since", since, datetime.now(UTC))
    with read_session(paths) as session:
        found = events.recent(
            session,
            limit=limit or None,
            kinds=kind or (),
            min_priority=Priority[priority.upper()] if priority else None,
            recorded_by=machine or (),
            since=since_time,
            repository_ids=repository or (),
            clone_id=clone,
            worktree_id=worktree,
            before=before,
        )
        return serialize.events_json(session, found)


@router.get("/events/kinds")
def event_kinds() -> list[EventKindJson]:
    """The kinds of Events this Daemon records, as `event kinds --json`."""
    return serialize.event_kinds_json()


@router.get("/events/{event_id}")
def event_show(paths: PathsOf, event_id: uuid.UUID) -> EventJson:
    """An Event, as `event show --json`."""
    with read_session(paths) as session:
        event = events.get(session, event_id)
        if event is None:
            raise _not_found("event", event_id)
        return serialize.events_json(session, [event])[0]


@router.get("/daemon")
def daemon(paths: PathsOf) -> DaemonJson:
    """How the Daemon is doing, as `daemon status --json`."""
    return report.report_json(report.report(paths), datetime.now(UTC))


@router.get("/status")
async def status(paths: PathsOf, request: Request) -> StatusJson:
    """The setup of this Machine, as the Daemon finds it, and how it is doing, as `status --json`.

    The Daemon records these checks in its status, which `status` shows beside its own.
    """
    found = await asyncio.to_thread(checks.run)  # in the Daemon: no shell to compare with
    record = cast("RecordChecks | None", request.app.state.record)
    if record is not None:
        record(found)  # in the event loop, as the other parts of the Daemon report
    now = datetime.now(UTC)
    return await asyncio.to_thread(
        lambda: report.status_json(paths, found, about_of(), report.report(paths), now)
    )


@router.post("/observe", status_code=204)
async def observe(request: Request) -> None:
    """Observes this Machine in a pass that starts after this request; answers once it ended.

    What changed, the other endpoints show, with what other passes changed; live connections
    get their invalidations at once.
    """
    outcome = await cast("Observe", request.app.state.observe)("api")
    cast("Live", request.app.state.live).wake()
    if isinstance(outcome, PassFailed):
        raise HTTPException(503, f"the pass failed: {outcome.message}")


@router.get("/config")
def config_show(paths: PathsOf) -> ConfigJson:
    """The settings, as `config show --json` in the Daemon: also what it applies."""
    return serialize.config_json(paths.config_dir, socket.gethostname())


@router.get("/db/tables")
def db_tables(paths: PathsOf) -> TablesJson:
    """The database's tables, as `db tables --json`."""
    with read_session(paths, check_schema=False) as session:
        return serialize.tables_json(session)


@router.get("/db/tables/{table}")
def db_dump(
    paths: PathsOf,
    table: str,
    *,
    column: Annotated[list[str] | None, Query()] = None,
    limit: Annotated[int, Query(ge=0)] = DEFAULT_ROWS,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RowsJson:
    """A table's rows, newest first, as `db dump --reverse --json`; `offset` skips that many."""
    with read_session(paths, check_schema=False) as session:
        if table not in raw.stored_tables(session):
            raise HTTPException(404, f"no table {table}; `hephaistos db tables` lists them")
        return serialize.rows_json(session, table, column or (), limit or None, offset)


@router.get("/log")
def log_show(  # noqa: PLR0913 - one parameter per filter
    paths: PathsOf,
    *,
    since: str | None = None,
    until: str | None = None,
    level: LevelName | None = None,
    process: ProcessName | None = None,
    pid: int | None = None,
    limit: Annotated[int, Query(ge=0)] = DEFAULT_RECORDS,
    before: str | None = None,
) -> LogJson:
    """The newest records of the log, newest first, as `log show --reverse --json`.

    `before` a record's position pages back from it. `since` and `until` take a duration
    (`2h`) or a date; `limit` 0 for all.
    """
    now = datetime.now(UTC)
    try:
        position = logs.Position.parse(before) if before is not None else None
    except ValueError as error:
        raise HTTPException(400, f"before: {error}") from None
    selection = logs.Selection(
        since=_time("since", since, now),
        until=_time("until", until, now),
        level=logging.getLevelNamesMapping()[level.upper()] if level else logging.NOTSET,
        process=process,
        pid=pid,
    )
    return serialize.log_json(paths.state_dir, selection, limit, position)


def _time(name: str, value: str | None, now: datetime) -> datetime | None:
    """A time parameter, as `--since` takes it; raises HTTPException if it is not one."""
    if value is None:
        return None
    try:
        return times.parse_time(value, now)
    except ValueError as error:
        raise HTTPException(400, f"{name}: {error}") from None
