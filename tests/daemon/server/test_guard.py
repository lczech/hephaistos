"""The checks of the Guard on what a request names, apart from the Server."""

import pytest
from starlette.requests import Request

from hephaistos.daemon.server import guard

REFUSED = "not allowed: this server accepts only localhost"


def _host_refusal(host: str | None) -> str | None:
    headers = [] if host is None else [(b"host", host.encode("latin-1"))]
    request = Request({"type": "http", "headers": headers})
    return guard._foreign_host(request)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "localhost:8264",
        "127.0.0.1:8264",
        "127.0.0.1:08264",  # the same port
        "LOCALHOST:8264",  # a host name is the same in any case (RFC 3986, 3.2.2)
        "localhost:",  # an empty port, which RFC 3986 allows
    ],
)
def test_the_hosts_of_this_machine_are_allowed(host: str) -> None:
    assert _host_refusal(host) is None


@pytest.mark.parametrize(
    ("host", "shown"),
    [
        (None, None),  # missing
        ("", ""),
        ("localhost:bogus", "localhost:bogus"),
        ("localhost:99999", "localhost:99999"),  # past the ports there are
        ("localhost:8264:1", "localhost:8264:1"),
        ("localhost: 8264", "localhost: 8264"),
        ("a@localhost", "a@localhost"),  # user information
        ("@localhost", "@localhost"),
        ("[::1", "[::1"),  # brackets unclosed
        ("[localhost]", "[localhost]"),  # brackets around what is no IPv6 address
        ("localhost/x", "localhost/x"),  # more than an authority
        ("localhost?x", "localhost?x"),
        ("localhost#x", "localhost#x"),
        ("localhost\t", "localhost\\t"),  # what `urlsplit` would drop
        (":8264", ""),  # no host
        ("evil.example:8264", "evil.example"),
        ("localhost.", "localhost."),  # another name, as far as the allowlist goes
        ("[::1]:8264", "::1"),  # this Machine too, but the Server listens on IPv4 alone
        ("%6cocalhost", "%6cocalhost"),  # percent-encoded: not decoded
        ("127.0.0.2", "127.0.0.2"),
    ],
)
def test_other_and_malformed_hosts_are_refused(host: str | None, shown: str | None) -> None:
    expected = "no host given: this server accepts only localhost"
    if shown is not None:
        expected = f"host {shown} {REFUSED}"
    assert _host_refusal(host) == expected
