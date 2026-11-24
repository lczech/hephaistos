"""The Server's web app: the API, for clients with the token, and the GUI's files."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter
from starlette.exceptions import HTTPException

from hephaistos.core.serialize import API_VERSION
from hephaistos.core.terminals.keeper import (
    KeeperError,
    NameTakenError,
    NoSuchSessionError,
    ProgramRunningError,
)
from hephaistos.core.utils.errors import DatabaseBusyError, HephaistosError
from hephaistos.core.utils.paths import Paths
from hephaistos.daemon.server import api, live, streams, web
from hephaistos.daemon.server.api import Observe, RecordChecks
from hephaistos.daemon.server.errors import CheckoutError, error_response
from hephaistos.daemon.server.guard import Counts, Guard


async def _http_error(_: Request, error: Exception) -> Response:
    """An error the app or its routing raised on purpose, e.g. 404."""
    if not isinstance(error, HTTPException):
        raise error
    checkout = error.checkout if isinstance(error, CheckoutError) else None
    return error_response(str(error.detail), error.status_code, checkout=checkout)


async def _invalid_request(_: Request, error: Exception) -> Response:
    """Parameters that do not fit, e.g. an ID that is not one."""
    if not isinstance(error, RequestValidationError):
        raise error
    problems = [
        f"{' '.join(str(part) for part in problem['loc'])}: {problem['msg']}"
        for problem in error.errors()
    ]
    return error_response("; ".join(problems), 400)


async def _refused_by_core(_: Request, error: Exception) -> Response:
    """What the Core refuses, with the message the CLI would print."""
    return error_response(str(error), 400)


async def _program_running(_: Request, error: Exception) -> Response:
    """A Terminal asked to close only at its prompt runs a program: the GUI may ask, then close."""
    return error_response(str(error), 409)


async def _unavailable(_: Request, error: Exception) -> Response:
    """A fault of this Machine, e.g. tmux missing, or the database busy: maybe only for now."""
    return error_response(str(error), 503)


def create_app(  # noqa: PLR0913 - what the Daemon gives its Server
    paths: Paths,
    counts: Counts,
    version: str,
    observe: Observe,
    gui: Path | None,
    *,
    record: RecordChecks | None = None,
    closing: Callable[[], None] | None = None,
) -> FastAPI:
    """The Server's app for this Machine, counting its requests in `counts`.

    `observe` has the Watcher run a pass; `gui` holds the built files of the GUI, if there are
    any; `record`, if given, records the checks run for a client in the status of the Daemon;
    `closing`, if given, has the Daemon look at the Terminals that close, from any thread: after
    the Server closes or kills one, and after live connections find the database changed.
    """
    app = FastAPI(
        title="hephaistos",
        version=f"{API_VERSION.major}.{API_VERSION.minor}",
        summary="This machine's server: what the CLI's `--json` shows, for GUIs.",
        docs_url=None,  # its pages run scripts from a CDN, which would see the token
        redoc_url=None,
    )
    app.state.paths = paths
    app.state.version = version
    app.state.observe = observe
    app.state.record = record
    app.state.closing = closing
    app.state.gui = gui
    guard = Guard(paths, counts)
    app.state.live = live.Live(paths, counts, guard, closing=closing)
    app.state.streams = streams.Streams(paths, guard)
    app.middleware("http")(guard)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    # Starlette takes the handler of the closest class: of the Keeper, a session taken or
    # missing is a fault of the request, the rest one of this Machine.
    app.add_exception_handler(HephaistosError, _refused_by_core)
    app.add_exception_handler(DatabaseBusyError, _unavailable)
    app.add_exception_handler(KeeperError, _unavailable)
    app.add_exception_handler(NameTakenError, _refused_by_core)
    app.add_exception_handler(NoSuchSessionError, _refused_by_core)
    app.add_exception_handler(ProgramRunningError, _program_running)
    app.include_router(api.router)
    app.add_api_websocket_route("/api/live", app.state.live.serve)
    app.add_api_websocket_route("/api/terminals/{terminal_id}/stream", app.state.streams.serve)
    app.include_router(web.router)
    app.openapi = _with_messages(app.openapi)
    return app


def _with_messages(openapi: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    """The API's schema with the messages of its WebSockets, which no HTTP endpoint names."""

    def described() -> dict[str, Any]:
        schema = openapi()
        schemas = schema.setdefault("components", {}).setdefault("schemas", {})
        for message in (*live.MESSAGES, *streams.MESSAGES):
            found = TypeAdapter(message).json_schema(
                mode="serialization", ref_template="#/components/schemas/{model}"
            )
            schemas.update(found.pop("$defs", {}))
            schemas[message.__name__] = found
        return schema

    return described
