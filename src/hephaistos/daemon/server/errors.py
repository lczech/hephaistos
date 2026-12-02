"""The Server's errors: one shape for every answer other than success."""

from collections.abc import Mapping
from typing import Literal, TypedDict

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from hephaistos.core.utils import redaction

#: Bytes a WebSocket close reason may take: a control frame holds 125, 2 of them for the code.
REASON_BYTES = 123


class ErrorCheckoutJson(TypedDict):
    """The Checkout an error is about: a Clone, or a Worktree with its Clone."""

    clone: str
    worktree: str | None
    gone: Literal["clone", "worktree"] | None  # which was unregistered or removed, if one was


class ErrorJson(TypedDict):
    """An answer other than success, with the message of the CLI.

    Its status: 400, 401, 403, 404, 409, 410, 500 or 503.
    """

    error: str
    checkout: ErrorCheckoutJson | None  # None unless the error is about a Checkout


class CheckoutError(HTTPException):
    """An error about a Checkout, which the answer names: e.g. 410 for one that is gone."""

    def __init__(self, status: int, message: str, checkout: ErrorCheckoutJson) -> None:
        """An error with `status` and `message` about `checkout`."""
        super().__init__(status, message)
        self.checkout = checkout


def error_response(
    message: str,
    status: int,
    headers: Mapping[str, str] | None = None,
    checkout: ErrorCheckoutJson | None = None,
) -> JSONResponse:
    """`message` as an ErrorJson, with this status.

    Each secret this process knows is hidden in it: a request may hold the token where it is
    refused, e.g. in its Host header or the name of a parameter.
    """
    error = ErrorJson(error=redaction.redacted(message), checkout=checkout)
    return JSONResponse(error, status_code=status, headers=headers)


def close_reason(text: str) -> str:
    """`text` as the reason to close a WebSocket: what `error_response` is to a request.

    Each secret this process knows hidden in it first, as in `error_response`, then cut to what a
    close reason may take, in UTF-8, without splitting a character.
    """
    cut = redaction.redacted(text).encode(errors="replace")[:REASON_BYTES]
    return cut.decode(errors="ignore")  # only the end may be a part of one
