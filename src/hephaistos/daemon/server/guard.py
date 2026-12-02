"""The Server's guard: lets requests and live connections through only with the token.

A client sends the token as `Authorization: Bearer <token>`, and only so: a cookie would also
go to every other port on localhost, and a URL ends up in logs. A live connection, which cannot
carry headers from a browser, sends it as its first message. Both must name this Machine as
`localhost` or `127.0.0.1`, so that no other site's name can be pointed at it (DNS rebinding).
The guard counts and logs what the app answers.
"""

import contextlib
import logging
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from fastapi import Request, Response, WebSocket
from fastapi.security.utils import get_authorization_scheme_param
from starlette.requests import HTTPConnection

from hephaistos.core.db.sessions import read_session
from hephaistos.core.registry import machines
from hephaistos.core.utils.paths import Paths
from hephaistos.core.utils.text import escaped, is_utf8
from hephaistos.daemon.server import web
from hephaistos.daemon.server.errors import error_response
from hephaistos.daemon.server.token import TokenFile, matches

HOSTS = frozenset({"localhost", "127.0.0.1"})
#: WebSockets accepted and waiting for their token at once, live connections and streams
#: together, past which more are refused at once: each holds a connection open without the token
#: for a while, and uvicorn limits none (its `limit_concurrency` counts no WebSockets). A GUI
#: opens one live connection, and a stream for each Terminal View, each sending its token first.
MAX_UNAUTHENTICATED = 16

log = logging.getLogger(__name__)

type CallNext = Callable[[Request], Awaitable[Response]]


@dataclass
class Counts:
    """The requests the Server answered and refused, and its live connections open."""

    requests: int = 0
    refused: int = 0
    last_request_at: datetime | None = None
    live: int = 0


def _query(connection: HTTPConnection) -> bytes:
    """The query of a request or connection as sent.

    From the scope, not `url`, which Starlette decodes as UTF-8, raising for other bytes.
    """
    return cast("bytes", connection.scope["query_string"])


def shown_request(request: Request) -> str:
    r"""A request's method and path as logged: with its query decoded, but never a token.

    The value of a parameter `token`, however spelt, is `…`; bytes that are not UTF-8 show as
    `\xff`, so that the query is the one the request sent.
    """
    pairs = urllib.parse.parse_qsl(
        _query(request).decode(errors="backslashreplace"),
        keep_blank_values=True,
        errors="backslashreplace",
    )
    query = "&".join(
        f"{name}={'…' if name.strip().lower() == 'token' else value}" for name, value in pairs
    )
    return f"{request.method} {request.scope['path']}{f'?{query}' if query else ''}"


def malformed_parameter(query: bytes) -> str | None:
    r"""The first parameter of `query` that is not UTF-8, as sent or percent-encoded.

    Its name alone, escaped (`\xff`), as its value may be a secret; None if all are UTF-8.
    """
    pairs = urllib.parse.parse_qsl(
        query.decode(errors="surrogateescape"), keep_blank_values=True, errors="surrogateescape"
    )
    return next(
        (escaped(name) for name, value in pairs if not (is_utf8(name) and is_utf8(value))), None
    )


def query_refusal(query: bytes) -> str | None:
    """Why a request is refused for its query; None if it is UTF-8."""
    if (name := malformed_parameter(query)) is None:
        return None
    return f"parameter {name} of the query is not UTF-8; encode it in UTF-8"


def _foreign_host(connection: HTTPConnection) -> str | None:
    """Why a request or live connection is refused for the host it names; None if it is not.

    The Host header is read as the authority of a URL, by `urlsplit`: it must be that whole, a
    host and maybe a port in range, without user information, and the host one of HOSTS, which
    `hostname` gives in lowercase. Anything else, missing or malformed too, is refused.
    """
    given = connection.headers.get("host")
    if given is None:
        return "no host given: this server accepts only localhost"
    try:
        parts = urllib.parse.urlsplit(f"//{given}")
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        parts = None
    if parts is None or parts.netloc != given or parts.username is not None:
        host = given  # malformed: as given
    elif parts.hostname in HOSTS:
        return None
    else:
        host = parts.hostname or ""
    return f"host {escaped(host)} not allowed: this server accepts only localhost"


def _wrong_token(given: str | None, token: str) -> str | None:
    """Why a token given is refused; None if it is the token."""
    if not given:
        return "no token; see `hephaistos daemon token`"
    if not matches(given, token):
        return "wrong token; see `hephaistos daemon token`"
    return None


def _given_token(request: Request) -> str | None:
    """The token in a request's Authorization header."""
    scheme, credentials = get_authorization_scheme_param(request.headers.get("authorization"))
    return credentials if scheme.lower() == "bearer" and credentials else None


def _refused(reason: str, status: int) -> Response:
    """The answer to a refused request."""
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None  # noqa: PLR2004 - from HTTP
    return error_response(reason, status, headers)


def _secured(response: Response) -> Response:
    """A response with the headers that keep the GUI's page to itself."""
    response.headers.update(web.HEADERS)
    return response


class Guard:
    """Lets requests and live connections through with the token, counting and logging them."""

    def __init__(self, paths: Paths, counts: Counts) -> None:
        """Checks requests against the token in `paths`, counting them in `counts`."""
        self._tokens = TokenFile(paths)
        self._counts = counts
        self._unauthenticated = 0  # WebSockets accepted, without their token yet
        with read_session(paths) as session:
            self._machine = machines.this(session).name

    def token(self) -> str:
        """The token now."""
        return self._tokens.current()

    def _refusal(self, request: Request, token: str) -> tuple[str, int] | None:
        """Why a request is refused, and with which status; None if it is not."""
        if (foreign := _foreign_host(request)) is not None:
            return foreign, 400
        if (malformed := query_refusal(_query(request))) is not None:
            return malformed, 400
        if web.is_open(request.scope["path"]):
            return None
        if (wrong := _wrong_token(_given_token(request), token)) is not None:
            return wrong, 401
        return None

    def socket_refusal(self, websocket: WebSocket) -> str | None:
        """Why a live connection is refused before its token; None if it is not.

        Browsers let any page open WebSockets to any host, so a browser's (with an `Origin`)
        must come from this Server's own page; other clients send none. Past
        `MAX_UNAUTHENTICATED` waiting for their token, none is let in until one gives it or ends.
        """
        if (foreign := _foreign_host(websocket)) is not None:
            return foreign
        origin = websocket.headers.get("origin")
        if origin is not None and origin != f"http://{websocket.headers.get('host')}":
            return f"origin {origin} not allowed: only the page of this server may connect"
        if self._unauthenticated >= MAX_UNAUTHENTICATED:
            waiting = f"too many connections waiting to authenticate ({MAX_UNAUTHENTICATED})"
            return f"{waiting}; try again later"
        return None

    @contextlib.contextmanager
    def waiting_for_token(self) -> Generator[None]:
        """Counts a WebSocket as waiting for its token, from before it is accepted until it gave it.

        Entered right after `socket_refusal`, with nothing awaited between, so that no other
        connection is let through meanwhile.
        """
        self._unauthenticated += 1
        try:
            yield
        finally:
            self._unauthenticated -= 1

    def token_refusal(self, given: str) -> str | None:
        """Why a live connection is refused for the token it gave; None if it is not."""
        return _wrong_token(given, self.token())

    def refused(self, shown: str, client: str, reason: str) -> None:
        """Counts and logs a refusal."""
        self._counts.refused += 1
        log.warning("refused %s from %s: %s", shown, client, reason)

    def admitted(self) -> None:
        """Counts what was let through."""
        self._counts.requests += 1
        self._counts.last_request_at = datetime.now(UTC)

    async def __call__(self, request: Request, call_next: CallNext) -> Response:
        """Answers a request: refused, or by the app."""
        started = time.monotonic()
        shown = shown_request(request)
        token = self._tokens.current()
        if (refusal := self._refusal(request, token)) is not None:
            reason, status = refusal
            self.refused(shown, request.client.host if request.client else "?", reason)
            return _secured(_refused(reason, status))
        try:
            response = await call_next(request)
        except Exception:
            log.exception("failed: %s", shown)
            error = f"internal error; see the log on {self._machine}"
            response = error_response(error, 500)
        self.admitted()
        milliseconds = round((time.monotonic() - started) * 1000)
        log.debug("%s %d %d ms", shown, response.status_code, milliseconds)
        return _secured(response)
