"""What `--json` prints and the Server's API returns, built in one place.

Entities, and the settings, database and log behind them; and a Checkout's changes, which
only the API shows.

These shapes are the API's contract with its clients: API_VERSION counts how they changed.
Other entities are referred to by ID, with a name for showing them.
"""

import os
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict, cast

from hephaistos.core import config
from hephaistos.core.db import raw
from hephaistos.core.db.sessions import ReadSession
from hephaistos.core.db.values import ValueType
from hephaistos.core.events import subjects, summaries
from hephaistos.core.events.events import Event
from hephaistos.core.events.kinds import EventKind
from hephaistos.core.registry import clones, machines, repositories
from hephaistos.core.registry.clones import CloneDetails
from hephaistos.core.registry.filesystems import Filesystem
from hephaistos.core.registry.machines import LocalSetup, Machine
from hephaistos.core.registry.mounts import Mount, mounts_of
from hephaistos.core.registry.repositories import RepositorySummary
from hephaistos.core.state import terminals as terminal_states
from hephaistos.core.state.checkouts import CheckoutState
from hephaistos.core.state.terminals import TerminalState
from hephaistos.core.state.worktrees import WorktreeState
from hephaistos.core.utils import (
    changes,
    file_search,
    files,
    git,
    graph,
    history,
    logs,
    processes,
    tips,
)
from hephaistos.core.utils.ids import Timestamp, id_datetime
from hephaistos.core.utils.paths import DESKTOP_LOG_NAME, Paths, code_directory, tree_size
from hephaistos.core.utils.text import number_text, utf8
from hephaistos.core.utils.times import iso_text


class ApiVersion(NamedTuple):
    """The API's version: `major` counts changes that break clients, `minor` additions since.

    While `major` is 0, the API may still change in any way, and `minor` counts every change.
    """

    major: int
    minor: int


API_VERSION = ApiVersion(0, 43)


class Ref(TypedDict):
    """Another entity: its ID, and its name if known (a Machine not yet synced is not)."""

    id: str
    name: str | None


class CloneRef(TypedDict):
    """A Clone: its ID and path."""

    id: str
    path: str


class MountJson(TypedDict):
    """Where a Machine sees a Filesystem."""

    path: str
    filesystem: Ref


class PathJson(TypedDict):
    """A directory where hephaistos keeps files."""

    path: str
    exists: bool
    size: int | None  # bytes of what it holds; only where measured, as `status` does


class CodeJson(PathJson):
    """Where the code of hephaistos is."""

    checkout: bool  # the checkout it runs from, else the installed package


class HephaistosPathsJson(TypedDict):
    """Where hephaistos keeps its files, as the process that answers sees them."""

    code: CodeJson
    config: PathJson  # `config.toml`, and `config.<hostname>.toml` for single Machines
    data: PathJson  # the database and the token of the Server
    logs: PathJson  # the state directory: the logs, which alone its size counts, and more
    desktop: PathJson  # the user data directory of the Desktop, mostly its caches


class SetupJson(TypedDict):
    """How this Machine keeps its files and database."""

    paths: HephaistosPathsJson
    journal_mode: str
    data_fstype: str
    schema_version: int


class MachineJson(TypedDict):
    """A Machine; `setup` only for this one, where shown."""

    id: str
    name: str
    hostname: str
    chassis: str | None
    os_machine_id: str | None
    created_at: str
    this: bool
    mounts: list[MountJson]
    setup: SetupJson | None


class _CheckoutJson(TypedDict):
    """What Clones and Worktrees share."""

    observed_at: str
    observed_by: Ref
    active_at: str | None
    present: bool
    head: str | None
    branch: str | None
    upstream: str | None
    ahead: int | None
    behind: int | None
    staged: int | None
    unstaged: int | None
    untracked: int | None
    unmerged: int | None
    error: str | None


class WorktreeJson(_CheckoutJson):
    """A Worktree with its State."""

    id: str
    repository: Ref
    clone: CloneRef
    name: str
    path: str
    lock_reason: str | None


class CloneJson(_CheckoutJson):
    """A Clone with its State and Worktrees."""

    id: str
    repository: Ref
    filesystem: Ref
    path: str
    resolved_path: str
    created_at: str
    bare: bool
    branches: list[str]
    root_commits: list[str]
    remotes: dict[str, str]
    worktrees: list[WorktreeJson]


class RepositoryJson(TypedDict):
    """A Repository with its main remotes and Clones."""

    id: str
    name: str
    created_at: str
    active_at: str | None
    remotes: list[str]
    clones: list[CloneJson]


class CheckoutRef(TypedDict):
    """A Checkout: its Repository, its Clone, and its Worktree if it is one."""

    repository: Ref
    clone: CloneRef
    worktree: Ref | None


class TerminalJson(TypedDict):
    """A Terminal with its State, and the Checkout it started in, if any."""

    id: str
    name: str
    status: str  # open, ended, closing or lost
    directory: str  # where it started
    current_directory: str | None
    program: str
    # The process group in the foreground of its terminal, e.g. that of vim, while open; None
    # where the OS does not say. At its prompt, that of its shell.
    tpgid: int | None
    at_prompt: bool  # open, a shell waiting for a command; never for a command Terminal
    command: list[str] | None  # None for a shell
    attached: int
    panes: int
    started_at: str
    active_at: str
    # How an ended one ended: its exit status, or the signal, if the Keeper says which; and when,
    # or when first seen ended.
    exit_status: int | None
    exit_signal: int | None
    exit_signal_name: str | None  # e.g. SIGTERM, as this Machine names it; None if unnamed
    ended_at: str | None
    # Whether an ended one was seen ended, so that the Keeper said how: false for one whose
    # session closed while it ran, e.g. a shell that exited, which nothing says how it ended.
    ending_known: bool
    # When its session was found gone, and why (`reboot`, `server`, `closed`): while lost, or
    # ended with its last screen gone too; `closed` for one ended that closed by itself, e.g. a
    # shell that exited, with processes of it left.
    noticed_at: str | None
    gone_because: str | None
    # When hephaistos was asked to close it, from before its session ends; while closing, as
    # processes of it are left, since when. Once `terminals.kill_after_seconds` passed since, the
    # programs still running, which a kill ends. Once its session is gone otherwise, e.g. lost as
    # its server ended, or closed by itself: the programs left of it, at once.
    closed_at: str | None
    still_running: list[str]
    observed_at: str
    observed_by: Ref
    checkout: CheckoutRef | None


class SubjectRef(TypedDict):
    """What an Event is about: its ID, type (`clone`), and its name or its path, if known."""

    id: str
    type: str
    name: str | None  # Machines, Filesystems, Repositories
    path: str | None  # Mounts, Clones, Worktrees
    chassis: str | None  # Machines: what kind of computer, as systemd names it, if known


class DetailJson(TypedDict):
    """A field of an Event's payload, as text."""

    field: str
    text: str


class EventJson(TypedDict):
    """An Event."""

    id: str
    recorded_at: str
    recorded_by: Ref
    occurred_at: str | None
    priority: int
    kind: str
    subject: SubjectRef
    repository: Ref | None  # of the subject: itself, or that of its Clone or Worktree
    summary: str  # what the payload says, in short; empty where the subject says it all
    details: list[DetailJson]  # what the payload says, field by field
    payload: dict[str, Any]
    key: str | None


class EventKindJson(TypedDict):
    """A kind of Event this version records, with the priority its Events get."""

    kind: str
    priority: int


def _checkout_ref(found: clones.CheckoutDetails) -> CheckoutRef:
    details, worktree = found.clone, found.worktree
    return CheckoutRef(
        repository=Ref(id=str(details.repository.id), name=details.repository.name),
        clone=CloneRef(id=str(details.clone.id), path=str(details.clone.display_path)),
        worktree=None if worktree is None else Ref(id=str(worktree.id), name=worktree.name),
    )


def terminal_json(
    session: ReadSession,
    state: TerminalState,
    names: Mapping[uuid.UUID, str] | None = None,
    known: Sequence[CloneDetails] | None = None,
) -> TerminalJson:
    """A Terminal, with the innermost Checkout containing the directory it started in.

    `known` are the Clones of this Machine, if read already.
    """
    names = names if names is not None else machines.names(session, [state.observed_by])
    checkout = clones.recorded_checkout(session, state.directory, known)
    current = state.current_directory
    return TerminalJson(
        id=str(state.id),
        name=state.name,
        status=state.status.value,
        directory=str(state.directory),
        current_directory=None if current is None else str(current),
        program=state.program,
        tpgid=state.tpgid,
        at_prompt=state.at_prompt,
        command=None if state.command is None else list(state.command),
        attached=state.attached,
        panes=state.panes,
        started_at=state.started_at.isoformat(),
        active_at=state.active_at.isoformat(),
        exit_status=state.exit_status,
        exit_signal=state.exit_signal,
        exit_signal_name=processes.signal_name(state.exit_signal),
        ended_at=iso_text(state.ended_at),
        ending_known=state.ending_known,
        noticed_at=iso_text(state.noticed_at),
        gone_because=None if state.gone_because is None else state.gone_because.value,
        closed_at=iso_text(state.closed_at),
        still_running=list(state.still_running),
        observed_at=state.observed_at.datetime.isoformat(),
        observed_by=machine_ref(state.observed_by, names),
        checkout=None if checkout is None else _checkout_ref(checkout),
    )


def terminals_json(session: ReadSession) -> list[TerminalJson]:
    """The Terminals of this Machine, by name."""
    found = terminal_states.on_this_machine(session)
    names = machines.names(session, {state.observed_by for state in found})
    known = clones.on_this_machine(session)
    return [terminal_json(session, state, names, known) for state in found]


def machine_ref(machine_id: uuid.UUID, names: Mapping[uuid.UUID, str]) -> Ref:
    """A Machine, named if `names` knows it."""
    return Ref(id=str(machine_id), name=names.get(machine_id))


def machine_json(
    machine: Machine,
    mounts: Sequence[tuple[Mount, Filesystem]],
    *,
    this: bool,
    setup: LocalSetup | None = None,
) -> MachineJson:
    """A Machine with its mounts, and, if given, this Machine's setup."""
    return MachineJson(
        id=str(machine.id),
        name=machine.name,
        hostname=machine.hostname,
        chassis=machine.chassis,
        os_machine_id=machine.os_machine_id,
        created_at=id_datetime(machine.id).isoformat(),
        this=this,
        mounts=[
            MountJson(path=str(mount.path), filesystem=Ref(id=str(fs.id), name=fs.name))
            for mount, fs in mounts
        ],
        setup=None if setup is None else _setup_json(setup),
    )


def _path_json(path: Path, size: Callable[[Path], int] | None = None) -> PathJson:
    """A directory, with its size if `size` measures it, and it exists."""
    exists = path.is_dir()
    return PathJson(path=str(path), exists=exists, size=size(path) if size and exists else None)


def _logs_size(directory: Path) -> int:
    """The bytes of the logs in the state directory: those of each day, and of the Desktop."""
    files = [path for _, path in logs.day_files(directory)]
    total = 0
    for path in [*files, directory / DESKTOP_LOG_NAME]:
        try:
            total += path.stat().st_size
        except OSError:
            continue  # deleted meanwhile, or the Desktop never ran
    return total


def hephaistos_paths_json(paths: Paths, *, sized: bool = False) -> HephaistosPathsJson:
    """Where hephaistos keeps its files; `sized` measures data, logs and the Desktop user data.

    Measuring walks the user data directory of the Desktop, thousands of files, so only `status`
    does it.
    """
    code, checkout = code_directory()
    return HephaistosPathsJson(
        code=CodeJson(**_path_json(code), checkout=checkout),
        config=_path_json(paths.config_dir),
        data=_path_json(paths.data_dir, tree_size if sized else None),
        logs=_path_json(paths.state_dir, _logs_size if sized else None),
        desktop=_path_json(paths.desktop_user_data, tree_size if sized else None),
    )


def _setup_json(setup: LocalSetup) -> SetupJson:
    """This Machine's setup."""
    return SetupJson(
        paths=hephaistos_paths_json(setup.paths),
        journal_mode=setup.journal_mode,
        data_fstype=setup.data_fstype,
        schema_version=setup.schema_version,
    )


def machines_json(session: ReadSession) -> list[MachineJson]:
    """All Machines, sorted by name."""
    return [
        machine_json(machine, mounts_of(session, machine.id), this=machine.id == session.machine_id)
        for machine in machines.listing(session)
    ]


def observer_names(session: ReadSession, found: Iterable[CloneDetails]) -> dict[uuid.UUID, str]:
    """The names of the Machines that observed these Clones and their Worktrees."""
    ids = {state.observed_by for details in found for state in (details.state, *details.worktrees)}
    return machines.names(session, ids)


def _checkout_json(state: CheckoutState, names: Mapping[uuid.UUID, str]) -> _CheckoutJson:
    """A Checkout's State, as Clones and Worktrees show it."""
    return _CheckoutJson(
        observed_at=state.observed_at.datetime.isoformat(),
        observed_by=machine_ref(state.observed_by, names),
        active_at=iso_text(state.active_at),
        present=state.present,
        head=state.head,
        branch=state.branch,
        upstream=state.upstream,
        ahead=state.ahead,
        behind=state.behind,
        staged=state.staged,
        unstaged=state.unstaged,
        untracked=state.untracked,
        unmerged=state.unmerged,
        error=state.error,
    )


def worktree_json(
    worktree: WorktreeState, details: CloneDetails, names: Mapping[uuid.UUID, str]
) -> WorktreeJson:
    """A Worktree of the Clone in `details`; `names` names the Machines that observed it."""
    repository = details.repository
    return WorktreeJson(
        id=str(worktree.id),
        repository=Ref(id=str(repository.id), name=repository.name),
        clone=CloneRef(id=str(details.clone.id), path=str(details.clone.display_path)),
        name=worktree.name,
        path=str(worktree.path),
        lock_reason=worktree.lock_reason,
        **_checkout_json(worktree, names),
    )


def clone_json(details: CloneDetails, names: Mapping[uuid.UUID, str]) -> CloneJson:
    """A Clone with its Worktrees; `names` names the Machines that observed them."""
    clone, state = details.clone, details.state
    return CloneJson(
        id=str(clone.id),
        repository=Ref(id=str(details.repository.id), name=details.repository.name),
        filesystem=Ref(id=str(details.filesystem.id), name=details.filesystem.name),
        path=str(clone.display_path),
        resolved_path=str(clone.resolved_path),
        created_at=id_datetime(clone.id).isoformat(),
        bare=state.bare,
        **_checkout_json(state, names),
        branches=list(state.branches),
        root_commits=list(state.root_commits),
        remotes=dict(state.remotes),
        worktrees=[worktree_json(worktree, details, names) for worktree in details.worktrees],
    )


def clones_json(
    session: ReadSession,
    *,
    repository_id: uuid.UUID | None = None,
    clone_id: uuid.UUID | None = None,
) -> list[CloneJson]:
    """The Clones, or those of one Repository, or one; sorted by Repository and path."""
    found = clones.details(session, repository_id=repository_id, clone_id=clone_id)
    names = observer_names(session, found)
    return [clone_json(details, names) for details in found]


def worktrees_json(
    session: ReadSession, *, repository_id: uuid.UUID | None = None
) -> list[WorktreeJson]:
    """The Worktrees, or those of one Repository; sorted by Clone, then path."""
    found = clones.details(session, repository_id=repository_id)
    names = observer_names(session, found)
    return [
        worktree_json(worktree, details, names)
        for details in found
        for worktree in details.worktrees
    ]


def repository_json(
    summary: RepositorySummary,
    its_clones: Collection[CloneDetails],
    names: Mapping[uuid.UUID, str],
) -> RepositoryJson:
    """A Repository with its Clones; `names` names the Machines that observed them."""
    repository = summary.repository
    return RepositoryJson(
        id=str(repository.id),
        name=repository.name,
        created_at=id_datetime(repository.id).isoformat(),
        active_at=iso_text(summary.active_at),
        remotes=list(summary.remotes),
        clones=[clone_json(details, names) for details in its_clones],
    )


def repositories_json(
    session: ReadSession, repository_id: uuid.UUID | None = None
) -> list[RepositoryJson]:
    """The Repositories, or one, sorted by name."""
    found = clones.details(session, repository_id=repository_id)
    names = observer_names(session, found)
    return [
        repository_json(
            summary,
            [details for details in found if details.repository.id == summary.repository.id],
            names,
        )
        for summary in repositories.summaries(session, repository_id)
    ]


@dataclass(frozen=True)
class EventContext:
    """What Events refer to, by ID: their subjects' names and paths, Repositories, Machines."""

    names: Mapping[uuid.UUID, str]
    paths: Mapping[uuid.UUID, Path]
    repositories: Mapping[uuid.UUID, uuid.UUID]  # by subject
    repository_names: Mapping[uuid.UUID, str]
    machine_names: Mapping[uuid.UUID, str]
    chassis: Mapping[uuid.UUID, str]  # of Machines that are subjects

    @classmethod
    def of(cls, session: ReadSession, listed: Sequence[Event]) -> "EventContext":
        """The context of these Events."""
        repository_ids = subjects.repository_ids(session, listed)
        return cls(
            names=subjects.names(session, listed),
            paths=subjects.paths(session, listed),
            repositories=repository_ids,
            repository_names=repositories.names(session, set(repository_ids.values())),
            machine_names=machines.names(session, {event.recorded_by for event in listed}),
            chassis=machines.chassis_of(
                session, {event.subject for event in listed if event.subject_type == "machine"}
            ),
        )

    def repository(self, event: Event) -> Ref | None:
        """The Repository the Event's subject belongs to."""
        found = self.repositories.get(event.subject)
        return None if found is None else Ref(id=str(found), name=self.repository_names.get(found))


def event_json(event: Event, context: EventContext) -> EventJson:
    """An Event, with what it refers to named where `context` knows it."""
    path = context.paths.get(event.subject)
    return EventJson(
        id=str(event.id),
        recorded_at=event.recorded_at.datetime.isoformat(),
        recorded_by=machine_ref(event.recorded_by, context.machine_names),
        occurred_at=iso_text(event.occurred_at),
        priority=event.priority,
        kind=event.kind,
        subject=SubjectRef(
            id=str(event.subject),
            type=event.subject_type,
            name=context.names.get(event.subject),
            path=None if path is None else str(path),
            chassis=context.chassis.get(event.subject),
        ),
        repository=context.repository(event),
        summary=summaries.summary(event),
        details=[DetailJson(field=field, text=text) for field, text in summaries.details(event)],
        payload=event.payload,
        key=None if event.key is None else event.key.hex(),
    )


def events_json(session: ReadSession, listed: Sequence[Event]) -> list[EventJson]:
    """These Events, naming what they refer to."""
    context = EventContext.of(session, listed)
    return [event_json(event, context) for event in listed]


def event_kinds_json() -> list[EventKindJson]:
    """Every kind of Event this version records; Peers on a newer one may record others."""
    return [EventKindJson(kind=kind, priority=kind.default_priority) for kind in EventKind]


type SettingValue = bool | int | float | str


class SettingJson(TypedDict):
    """A setting: its value now and where that comes from, and the value this process uses."""

    key: str
    description: str  # from `defaults.toml`
    type: config.SettingType  # in JSON, a `float` may look like an `int`: `30` for 30.0
    value: SettingValue
    source: str  # a file's path, a variable's name, or `default`
    applied: SettingValue  # differs after an edit, until the process starts again


class SourceJson(TypedDict):
    """A config file or variable, in the order they apply."""

    source: str
    kind: Literal["file", "variable"]
    state: Literal["read", "not found", "broken"]
    error: str | None


class UnknownVariableJson(TypedDict):
    """A `HEPHAISTOS_*` variable that names no setting, with the closest one that does."""

    name: str
    closest: str | None


class ConfigJson(TypedDict):
    """The settings as this process finds them, and where they come from."""

    host: str
    settings: list[SettingJson]
    sources: list[SourceJson]
    other_hosts: list[str]  # config files for other hosts, unused here
    unknown_variables: list[UnknownVariableJson]


def _setting_value(value: object) -> SettingValue:
    """A setting's value as JSON gives it: an enumeration as its text."""
    if isinstance(value, StrEnum):
        return value.value
    return cast("SettingValue", value)


def config_json(directory: Path, hostname: str, env: Mapping[str, str] = os.environ) -> ConfigJson:
    """The settings as the files in `directory` for `hostname` and `env` say now.

    Each also with the value this process applies, which it loaded when it started.
    """
    found = config.layers(directory, hostname, env)
    loaded = config.merged(found)
    applied = config.settings()
    # Names of files and variables are only shown: those not UTF-8 with `�`.
    return ConfigJson(
        host=utf8(hostname),
        settings=[
            SettingJson(
                key=key,
                description=config.DESCRIPTIONS[key],
                type=config.setting_type(key),
                value=_setting_value(loaded.values[key]),
                source=loaded.sources[key],
                applied=_setting_value(config.value_of(applied, key)),
            )
            for key in config.KEYS
        ],
        sources=[
            SourceJson(
                source=layer.source,
                kind="variable" if layer.path is None else "file",
                state=cast("Literal['read', 'not found', 'broken']", layer.state),
                error=None if layer.error is None else str(layer.error),
            )
            for layer in found
        ],
        other_hosts=[utf8(str(path)) for path in config.other_hosts_files(directory, hostname)],
        unknown_variables=[
            UnknownVariableJson(name=utf8(name), closest=closest)
            for name, closest in config.unknown_variables(env).items()
        ],
    )


def stored_value_json(value: object) -> object:
    """A value decoded from the database, for JSON: clock values with their counter."""
    match value:
        case uuid.UUID():
            return str(value)
        case Timestamp():
            return f"{value.datetime.isoformat(timespec='milliseconds')} #{value.counter}"
        case datetime():
            return value.isoformat(timespec="milliseconds")
        case _:
            return value


class TableJson(TypedDict):
    """A table of the database: its category, rows and latest change."""

    table: str
    category: str | None  # None for a table this version does not know
    rows: int | None  # None if this version's table is missing
    latest: str | None  # a clock value, as in rows: `2026-10-14T20:27:20.096+00:00 #3`


class TablesJson(TypedDict):
    """The tables of the database, and what is unusual about them."""

    tables: list[TableJson]
    warnings: list[str]


class ColumnJson(TypedDict):
    """A table's column, and what its values are: `clock` values are `… #3`, `id`s text."""

    name: str
    type: ValueType


class RowsJson(TypedDict):
    """A table's rows, decoded, newest first."""

    columns: list[ColumnJson]
    rows: list[dict[str, Any]]
    warnings: list[str]


def db_warnings(session: ReadSession, found: Sequence[raw.TableSummary] = ()) -> list[str]:
    """What is unusual about the database: another schema, unknown tables among `found`."""
    warnings: list[str] = []
    if (mismatch := session.schema_mismatch) is not None:
        warnings.append(f"{mismatch}; showing it as stored")
    if unknown := [table.name for table in found if table.category is None]:
        tables = number_text(len(unknown), "table")
        warnings.append(f"{tables} not in the schema of this version: {', '.join(unknown)}")
    return warnings


def tables_json(session: ReadSession) -> TablesJson:
    """The database's tables: this version's in schema order, then any others."""
    found = raw.tables(session)
    return TablesJson(
        tables=[
            TableJson(
                table=table.name,
                category=table.category,
                rows=table.rows,
                latest=cast("str | None", stored_value_json(table.latest)),
            )
            for table in found
        ],
        warnings=db_warnings(session, found),
    )


def rows_json(
    session: ReadSession,
    table: str,
    columns: Sequence[str] = (),
    limit: int | None = None,
    offset: int = 0,
) -> RowsJson:
    """A table's rows, newest first: only `columns` if given; `offset` skips that many."""
    found = raw.rows(session, table, columns, limit, offset)
    return RowsJson(
        columns=[
            ColumnJson(name=name, type=type_)
            for name, type_ in zip(found.columns, found.types, strict=True)
        ],
        rows=[
            {name: stored_value_json(value) for name, value in zip(found.columns, row, strict=True)}
            for row in found.values
        ],
        warnings=db_warnings(session),
    )


class LogEntryJson(TypedDict):
    """A log record as written, and where its line starts: day and byte, `2026-10-14:18734`."""

    position: str
    record: dict[str, Any]


class LogJson(TypedDict):
    """Log entries, newest first, and how many lines were not records."""

    entries: list[LogEntryJson]
    skipped: int


def log_entry_json(entry: logs.Entry) -> LogEntryJson:
    """A log record and its position."""
    return LogEntryJson(position=str(entry.position), record=entry.record)


def log_json(
    directory: Path,
    selection: logs.Selection,
    limit: int = 0,
    before: logs.Position | None = None,
) -> LogJson:
    """The newest `limit` selected records of the log in `directory` (0: all), newest first.

    `before` a record's position pages back from it.
    """
    reading = logs.read(directory, selection, limit, before=before)
    return LogJson(
        entries=[log_entry_json(entry) for entry in reading.entries], skipped=reading.skipped
    )


class ChangeJson(TypedDict):
    """A changed file, or a new directory (its path ending in `/`) with the files in it.

    Lines are counted for text; sizes, in bytes, are given for files without counted lines.
    """

    path: str
    status: str  # git's letter: A, M, D, R, T; U unmerged; ? untracked
    orig_path: str | None  # the path before a rename
    added: int | None  # None for binary files, those too large, and directories
    deleted: int | None
    binary: bool
    size: int | None  # of the new version; None if deleted, or not needed
    old_size: int | None  # of the old version; None if added, or not needed
    files: int | None  # in a new directory; at most 10,000 are counted
    more_files: bool  # a new directory with more files than counted


# A group of changes: those `from` one state `to` another, at most `gui.diff.max_files` of
# them, sorted by path, and how many there are.
ChangeGroupJson = TypedDict(
    "ChangeGroupJson",
    {
        "name": changes.GroupName,
        "from": str,
        "to": str,
        "changes": list[ChangeJson],
        "count": int,
    },
)


class BranchJson(TypedDict):
    """A Checkout's branch, as `git status` says it."""

    head: str | None
    branch: str | None  # None when HEAD is detached
    upstream: str | None
    ahead: int | None
    behind: int | None


class PersonJson(TypedDict):
    """Who wrote or committed a commit, and when."""

    name: str
    email: str
    at: str


class RefJson(TypedDict):
    """A branch, remote-tracking branch or tag, by its short and full names, and its commit."""

    name: str  # to show: `main`
    full: str  # to name it: `refs/heads/main`
    kind: history.RefKind
    commit: str


class SkippedRefsJson(TypedDict):
    """How many refs of each kind were left out, as their names are not UTF-8."""

    branch: int
    remote: int
    tag: int


def _skipped_refs_json(refs: history.Refs) -> SkippedRefsJson:
    return SkippedRefsJson(
        branch=refs.skipped.count("branch"),
        remote=refs.skipped.count("remote"),
        tag=refs.skipped.count("tag"),
    )


class CommitJson(TypedDict):
    """A commit, with the refs pointing at it."""

    hash: str
    parents: list[str]  # the first is what its changes are compared with
    subject: str
    body: str  # the message after the subject; empty for one line
    author: PersonJson
    committer: PersonJson
    refs: list[RefJson]
    renamed_from: str | None  # in a file's history: its path before this commit


class ShownCommitJson(TypedDict):
    """A commit asked for by name, if git still has it.

    One that no branch, tag or HEAD leads to was amended, rebased or reset away; `amended_as`
    is where amends of it led, as the Events recorded them.
    """

    name: str
    commit: CommitJson | None
    reachable: bool
    amended_as: str | None


class ChangesJson(TypedDict):
    """A Checkout's changes in groups; with its branch, unless only commits were compared.

    With the commit, when one commit's changes were asked for.
    """

    branch: BranchJson | None
    groups: list[ChangeGroupJson]
    skipped: int  # changes left out of the groups, as their paths are not UTF-8
    commit: ShownCommitJson | None


def _branch_json(status: git.Status) -> BranchJson:
    return BranchJson(
        head=status.head,
        branch=status.branch,
        upstream=status.upstream,
        ahead=status.ahead,
        behind=status.behind,
    )


def change_json(change: changes.Change) -> ChangeJson:
    """A changed file, as the API gives it."""
    return ChangeJson(
        path=change.path,
        status=change.status,
        orig_path=change.orig_path,
        added=change.added,
        deleted=change.deleted,
        binary=change.binary,
        size=change.size,
        old_size=change.old_size,
        files=change.files,
        more_files=change.more_files,
    )


def _person_json(person: history.Person) -> PersonJson:
    return PersonJson(name=person.name, email=person.email, at=person.at.isoformat())


def _ref_json(ref: history.Ref) -> RefJson:
    return RefJson(name=ref.name, full=ref.full, kind=ref.kind, commit=ref.commit)


def commit_json(commit: history.Commit) -> CommitJson:
    """A commit, as the API gives it."""
    return CommitJson(
        hash=commit.hash,
        parents=list(commit.parents),
        subject=commit.subject,
        body=commit.body,
        author=_person_json(commit.author),
        committer=_person_json(commit.committer),
        refs=[_ref_json(ref) for ref in commit.refs],
        renamed_from=commit.renamed_from,
    )


def shown_commit_json(name: str, shown: history.Shown, amended_as: str | None) -> ShownCommitJson:
    """A commit asked for by `name`, as the API gives it."""
    return ShownCommitJson(
        name=name,
        commit=None if shown.commit is None else commit_json(shown.commit),
        reachable=shown.reachable,
        amended_as=amended_as,
    )


class HistoryNextJson(TypedDict):
    """Where the next page of a history goes on, as `/api/history` takes it back."""

    start: str | None  # None: from all branches and tags
    path: str | None
    skip: int


class FoundCommitJson(TypedDict):
    """The commit a search names by its hash, and where it is, against the commits searched."""

    commit: CommitJson
    where: history.Where  # listed, path (where they walk, not changing it), refs, or none
    refs: list[RefJson]  # for `refs`: the branches and tags leading to it


class TipsLineJson(TypedDict):
    """With branch tips only: a line from a commit kept to a parent kept, and what it leaves out."""

    commit: str
    parent: str  # the commit kept it ends in, its own parent where `count` is 0
    count: int  # the commits left out: those `commit` has and `parent` has not
    newest: str | None  # the author dates of the newest and oldest of them; None without any
    oldest: str | None


class HistoryJson(TypedDict):
    """A page of a Checkout's commits, newest first, with HEAD and the refs to walk from."""

    head: str | None  # its commit; None before the first
    branch: str | None  # None when detached
    refs: list[RefJson]  # branches, remote-tracking branches, tags; the most recent first in each
    skipped: SkippedRefsJson  # refs left out, as their names are not UTF-8
    commits: list[CommitJson]
    next: HistoryNextJson | None  # None at the end
    found: FoundCommitJson | None  # on the first page of a search for a hash
    # With branch tips only, the lines between the commits kept, by commit in the order of its
    # parents; None otherwise.
    lines: list[TipsLineJson] | None


def history_json(
    refs: history.Refs,
    found: history.History,
    named: history.Found | None = None,
    *,
    lines: Iterable[tips.Between] | None = None,
) -> HistoryJson:
    """A page of a Checkout's history, as the API gives it, with a commit a search named.

    With branch tips only, the lines between its commits.
    """
    after = found.next
    return HistoryJson(
        head=refs.head,
        branch=refs.branch,
        refs=[_ref_json(ref) for ref in refs.refs],
        skipped=_skipped_refs_json(refs),
        commits=[commit_json(commit) for commit in found.commits],
        found=None
        if named is None
        else FoundCommitJson(
            commit=commit_json(named.commit),
            where=named.where,
            refs=[_ref_json(ref) for ref in named.refs],
        ),
        next=None
        if after is None
        else HistoryNextJson(start=after.start, path=after.path, skip=after.skip),
        lines=None
        if lines is None
        else [
            TipsLineJson(
                commit=line.commit,
                parent=line.parent,
                count=line.count,
                newest=iso_text(line.newest),
                oldest=iso_text(line.oldest),
            )
            for line in lines
        ],
    )


class GraphBranchJson(TypedDict):
    """A local branch, and how far it is ahead of the default branch and behind it."""

    name: str
    commit: str
    # Against the default branch; the default branch against its upstream; None without either.
    ahead: int | None
    behind: int | None
    against: str | None  # what it is counted against: `main`, `origin/main`


class GraphHeadJson(TypedDict):
    """Where a Checkout of the Clone is: its main working tree or a Worktree."""

    path: str
    commit: str | None  # None on an unborn branch
    branch: str | None  # None when detached
    main: bool  # the main working tree
    clone: str | None  # the Clone it is, or whose Worktree it is; None if not registered
    worktree: str | None  # the Worktree it is, if registered
    # Against the default branch, as its branch is, or when detached from its commit; None if
    # neither can be counted.
    ahead: int | None
    behind: int | None
    against: str | None


class GraphSkippedJson(TypedDict):
    """The local branches and the HEADs of Checkouts left out, as their names are not UTF-8.

    A HEAD is left out for its path or its branch: the branch then counts too, once.
    """

    branches: int
    heads: int


class GraphJson(TypedDict):
    """What a graph of a Clone shows besides its commits."""

    default_branch: str | None  # None if none of those that may be is here
    branches: list[GraphBranchJson]  # the local ones, the most recent first
    heads: list[GraphHeadJson]  # the main working tree first, unless bare
    skipped: GraphSkippedJson


def graph_json(  # noqa: PLR0913 - all that a graph shows
    known: history.Refs,
    default: str | None,
    heads: graph.Heads,
    ids: Mapping[Path, tuple[uuid.UUID, uuid.UUID | None]],
    *,
    standings: Mapping[str, graph.Standing],
    detached: Mapping[str, graph.Standing],
) -> GraphJson:
    """What a graph of a Clone shows besides its commits, as the API gives it.

    The Checkouts by the IDs of the Clones and Worktrees at their paths (`ids`, by resolved path).
    """
    branches: list[GraphBranchJson] = []
    for ref in known.refs:
        if ref.kind != "branch":
            continue
        standing = standings.get(ref.name)
        branches.append(
            GraphBranchJson(
                name=ref.name,
                commit=ref.commit,
                ahead=None if standing is None else standing.ahead,
                behind=None if standing is None else standing.behind,
                against=None if standing is None else standing.against,
            )
        )
    listed: list[GraphHeadJson] = []
    for head in heads.found:
        clone, worktree = ids.get(head.path.resolve(), (None, None))
        if head.branch is not None:
            standing = standings.get(head.branch)
        else:
            standing = None if head.commit is None else detached.get(head.commit)
        listed.append(
            GraphHeadJson(
                path=str(head.path),
                commit=head.commit,
                branch=head.branch,
                main=head.main,
                clone=None if clone is None else str(clone),
                worktree=None if worktree is None else str(worktree),
                ahead=None if standing is None else standing.ahead,
                behind=None if standing is None else standing.behind,
                against=None if standing is None else standing.against,
            )
        )
    return GraphJson(
        default_branch=default,
        branches=branches,
        heads=listed,
        skipped=GraphSkippedJson(branches=known.skipped.count("branch"), heads=heads.skipped),
    )


class GraphLineJson(TypedDict):
    """A commit as a graph lays it out: its parents and the refs pointing at it."""

    hash: str
    parents: list[str]
    refs: list[RefJson]


class GraphLinesJson(TypedDict):
    """The commits of the walk of a graph, newest first, as it lays them out."""

    commits: list[GraphLineJson]


def graph_lines_json(found: Iterable[history.Line]) -> GraphLinesJson:
    """The commits of the walk of a graph, as the API gives them."""
    return GraphLinesJson(
        commits=[
            GraphLineJson(
                hash=line.hash,
                parents=list(line.parents),
                refs=[_ref_json(ref) for ref in line.refs],
            )
            for line in found
        ]
    )


def changes_json(found: changes.Changes, commit: ShownCommitJson | None = None) -> ChangesJson:
    """A Checkout's changes, as the API gives them."""
    return ChangesJson(
        commit=commit,
        branch=None if found.status is None else _branch_json(found.status),
        groups=[
            {
                "name": group.name,
                "from": group.base,
                "to": group.target,
                "changes": [change_json(change) for change in group.changes],
                "count": group.count,
            }
            for group in found.groups
        ],
        skipped=found.skipped,
    )


class FileEntryJson(TypedDict):
    """A file, directory, symlink or other thing in a Directory.

    `size` and `modified` come with the field `size` or `modified`; `status`, `ignored` and
    `changed` with `git`, inside a working tree; else they are null. A symlink's are the link's.
    """

    name: str
    kind: files.Kind
    hidden: bool  # its name starts with `.`
    target: str | None  # a symlink's, as it reads
    to: Literal["file", "directory", "other"] | None  # what a symlink points to; null if broken
    size: int | None  # in bytes, a file's
    items: int | None  # a directory's entries, with `size`; null if it cannot be listed
    modified: str | None
    status: str | None  # git's letter shown: U unmerged, else the working tree's, else the index's
    index: str | None  # git's letter for what is staged: M, T, A, R, D; ? untracked
    working_tree: str | None  # and for what is not: M, T, D; ? untracked
    ignored: bool | None
    changed: bool | None  # a directory with changes below it


class FilesJson(TypedDict):
    """A Directory's entries by name, at most `files.max_entries`, and how many there are."""

    path: str
    top: str | None  # the working tree it lies in, if git was asked for and it lies in one
    entries: list[FileEntryJson]
    count: int
    skipped: int  # entries left out, not counted, as their names are not UTF-8


def files_json(found: files.Listing) -> FilesJson:
    """A Directory's listing, as the API gives it."""
    return FilesJson(
        path=str(found.path),
        top=None if found.top is None else str(found.top),
        entries=[
            FileEntryJson(
                name=entry.name,
                kind=entry.kind,
                hidden=entry.hidden,
                target=entry.target,
                to=entry.to,
                size=entry.size,
                items=entry.items,
                modified=iso_text(entry.modified),
                status=entry.status,
                index=entry.index,
                working_tree=entry.working_tree,
                ignored=entry.ignored,
                changed=entry.changed,
            )
            for entry in found.entries
        ],
        count=found.count,
        skipped=found.skipped,
    )


class PathsJson(TypedDict):
    """The paths below a Directory, by name, a directory's ending in `/`.

    At most `files.max_paths`, found within `files.search_seconds`. `stopped` says why there may
    be more: `max_paths` listed, or `time` up; `limit`, the number of paths or seconds it stopped
    at.
    """

    path: str
    paths: list[str]
    stopped: file_search.Stop | None
    limit: float | None
    skipped: int  # paths left out, with what is below them, as their names are not UTF-8


def paths_json(found: file_search.Paths, paths: Sequence[str] | None = None) -> PathsJson:
    """The paths below a Directory, as the API gives them; or only `paths` of them, matched."""
    return PathsJson(
        path=str(found.path),
        paths=list(found.paths if paths is None else paths),
        stopped=found.stopped,
        limit=found.limit,
        skipped=found.skipped,
    )


class DiffJson(TypedDict):
    """A file's change, with git's patch for it, if it has one up to `gui.diff.max_bytes`."""

    change: ChangeJson | None  # None if the file does not differ
    patch: str | None  # None without a change, for binary files, and those too large


def diff_json(found: changes.Diff) -> DiffJson:
    """A file's change, as the API gives it."""
    return DiffJson(
        change=None if found.change is None else change_json(found.change),
        patch=found.patch,
    )


class DiffsJson(TypedDict):
    """A page of a comparison's diffs, each as `/api/diff` gives it, in path order."""

    diffs: list[DiffJson]
    new: dict[str, str | None] | None  # by path, the files' new versions, if asked for
    next: int | None  # `skip` for the next page, if there is one
    skipped: int  # files left out of all pages, as their paths are not UTF-8


def diffs_json(found: changes.Diffs) -> DiffsJson:
    """A page of diffs, as the API gives it."""
    return DiffsJson(
        diffs=[diff_json(diff) for diff in found.diffs],
        new=found.new,
        next=found.next,
        skipped=found.skipped,
    )


class DiffFilesJson(TypedDict):
    """A file's contents in the two states compared; None where it does not exist."""

    old: str | None
    new: str | None
