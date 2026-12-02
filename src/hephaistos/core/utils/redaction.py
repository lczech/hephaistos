"""Secrets kept out of what is shown or logged: those this process knows exactly.

The token of the Server, the current one and each this process read before (`hide`), becomes `…`
wherever `redacted` is applied: the values of log records, excerpts, uncaught exceptions, and
the messages of failed programs. Nothing else of free text is scanned for secrets; a URL is
redacted only where it is held as one, by its parser (`git.without_credentials`, the request log
of the Server, `gui/shared/redaction.ts`).
"""

import threading

MASK = "…"
#: Secrets shorter than this are not hidden: an owner may set any token, and a short one, as a
#: word, would hide other text too. The tokens hephaistos makes are 43 characters long.
MIN_SECRET = 16

# The secrets, longest first, so that one holding another is hidden whole. A tuple that `hide`
# replaces in one assignment, so that `redacted` reads it without a lock: it runs in the log
# formatter and the hooks of uncaught exceptions, where a lock could be taken again by the same
# thread, e.g. from a signal handler or by logging within logging, and never be released.
_secrets: tuple[str, ...] = ()
_hiding = threading.Lock()  # between callers of `hide` alone, so that none loses another's


def hide(secret: str) -> None:
    """Hides `secret` from now on, in this process, wherever `redacted` is applied."""
    global _secrets  # noqa: PLW0603 - the secrets of this process
    if len(secret) < MIN_SECRET:
        return
    with _hiding:
        if secret not in _secrets:
            _secrets = tuple(sorted((*_secrets, secret), key=len, reverse=True))


def redacted(text: str) -> str:
    """`text` with each secret in it hidden as `…`."""
    for secret in _secrets:
        text = text.replace(secret, MASK)
    return text
