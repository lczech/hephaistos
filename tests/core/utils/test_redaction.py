import pytest

from hephaistos.core.utils import redaction


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Secrets hidden by this test alone."""
    monkeypatch.setattr(redaction, "_secrets", ())


def test_secrets_hidden_are_hidden_anywhere_in_text() -> None:
    token, renewed = "a" * 43, "b" * 43
    redaction.hide(token)
    redaction.hide(renewed)
    assert redaction.redacted(f"bad message {{'token': '{token}'}} {renewed}") == (
        "bad message {'token': '…'} …"
    )


def test_a_longer_secret_is_hidden_whole_where_it_holds_a_shorter_one() -> None:
    redaction.hide("c" * 20)
    redaction.hide("c" * 30)
    assert redaction.redacted("c" * 30) == "…"


def test_short_secrets_are_not_hidden_as_text() -> None:
    redaction.hide("a")
    assert redaction.redacted("a cat") == "a cat"


def test_nothing_else_is_redacted() -> None:
    """No URL or `token=` in free text is looked for: only exact secrets are hidden."""
    text = "https://user:pw@example.org/?token=abc"
    assert redaction.redacted(text) == text
