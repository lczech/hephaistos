import os
import stat
import threading
from typing import Any

import pytest

from hephaistos.core.utils import redaction
from hephaistos.core.utils.paths import TOKEN_NAME, Paths
from hephaistos.daemon.server import token
from hephaistos.daemon.server.token import TokenFile


def _mode(paths: Paths) -> int:
    return stat.S_IMODE(paths.token.stat().st_mode)


def test_created_once_readable_only_by_its_user(paths: Paths) -> None:
    first = token.token(paths)
    assert len(first) == 43
    assert first.replace("-", "").replace("_", "").isalnum()
    assert token.token(paths) == first
    assert _mode(paths) == 0o600
    assert not token.tighten(paths)


def test_renewed(paths: Paths) -> None:
    first = token.token(paths)
    renewed = token.renew(paths)
    assert renewed != first
    assert token.token(paths) == renewed
    assert _mode(paths) == 0o600
    assert [path.name for path in paths.data_dir.iterdir()] == [TOKEN_NAME]


def test_an_empty_file_gets_a_new_token(paths: Paths) -> None:
    paths.data_dir.mkdir(parents=True)
    paths.token.touch()
    assert len(token.token(paths)) == 43


def test_two_creating_it_at_once_both_give_the_one_kept(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first, e.g. the Server starting, pauses right after opening the file it writes; the
    second, e.g. `daemon token`, creates the token meanwhile. Neither may give another one."""
    opened = threading.Event()
    release = threading.Event()
    given: dict[str, str] = {}
    open_ = os.open

    def paused(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401 - of os.open
        descriptor = open_(*args, **kwargs)
        if threading.current_thread().name == "first" and not opened.is_set():
            opened.set()
            assert release.wait(10)
        return descriptor

    def first() -> None:
        given["first"] = token.token(paths)

    monkeypatch.setattr(os, "open", paused)
    creating = threading.Thread(target=first, name="first")
    creating.start()
    try:
        assert opened.wait(10)
        given["second"] = token.token(paths)
    finally:
        release.set()
        creating.join(10)
    assert not creating.is_alive()
    kept = paths.token.read_text(encoding="utf-8").strip()
    assert given == {"first": kept, "second": kept}
    assert _mode(paths) == 0o600
    assert [path.name for path in paths.data_dir.iterdir()] == [TOKEN_NAME]


def test_tightened(paths: Paths) -> None:
    token.token(paths)
    paths.token.chmod(0o644)
    assert token.tighten(paths)
    assert _mode(paths) == 0o600


def test_the_server_sees_a_renewed_token(paths: Paths) -> None:
    known = TokenFile(paths)
    first = known.current()
    assert first == token.token(paths)
    assert known.current() == first
    renewed = token.renew(paths)
    assert known.current() == renewed
    os.unlink(paths.token)  # noqa: PTH108 - as a user might
    assert known.current() not in {first, renewed}


def test_a_token_renewed_while_read_is_seen(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    known = TokenFile(paths)
    known.current()
    token.renew(paths)
    read = token.token

    def renewed_right_after(paths: Paths) -> str:
        value = read(paths)
        token.renew(paths)  # as a concurrent `daemon token --renew` would
        return value

    monkeypatch.setattr(token, "token", renewed_right_after)
    known.current()
    monkeypatch.setattr(token, "token", read)
    assert known.current() == token.token(paths)


def test_a_token_renewed_while_created_is_seen(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    known = TokenFile(paths)
    read = token.token

    def renewed_right_after(paths: Paths) -> str:
        value = read(paths)  # creates it: there was none
        token.renew(paths)  # as a concurrent `daemon token --renew` would
        return value

    monkeypatch.setattr(token, "token", renewed_right_after)
    known.current()
    monkeypatch.setattr(token, "token", read)
    assert known.current() == token.token(paths)


def test_matches() -> None:
    assert token.matches("abc", "abc")
    assert not token.matches("abd", "abc")
    assert not token.matches("", "abc")


def test_the_token_is_hidden_in_what_is_logged_or_shown(paths: Paths) -> None:
    """The current one, and each before it, wherever it would appear."""
    first = token.token(paths)
    renewed = token.renew(paths)
    assert redaction.redacted(f"pasted {first} and {renewed}") == "pasted … and …"
