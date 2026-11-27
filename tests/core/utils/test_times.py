"""Points in time in Unix milliseconds, in ISO form and as local time text."""

import time
from datetime import UTC, datetime

import pytest

from hephaistos.core.utils.times import TimeSpec, iso_text, local_time_text, ms_datetime, unix_ms

_AT = datetime(2026, 10, 5, 14, 3, 21, 123_600, tzinfo=UTC)


def test_unix_ms_rounds_or_floors_and_comes_back() -> None:
    assert unix_ms(_AT) == 1_791_209_001_124
    assert unix_ms(_AT, floor=True) == 1_791_209_001_123
    assert ms_datetime(1_791_209_001_123) == _AT.replace(microsecond=123_000)


def test_iso_text_is_that_of_json_or_none() -> None:
    assert iso_text(_AT) == "2026-10-05T14:03:21.123600+00:00"
    assert iso_text(None) is None


@pytest.mark.parametrize(
    ("timespec", "text"),
    [
        ("minutes", "2026-10-05 16:03"),
        ("seconds", "2026-10-05 16:03:21"),
        ("milliseconds", "2026-10-05 16:03:21.123"),
    ],
)
def test_local_time_text_is_to_the_timespec(
    monkeypatch: pytest.MonkeyPatch, timespec: TimeSpec, text: str
) -> None:
    with monkeypatch.context() as zone:
        zone.setenv("TZ", "Europe/Berlin")  # local times, not UTC, whatever the zone of the tests
        time.tzset()
        try:
            assert local_time_text(_AT, timespec) == text
        finally:
            zone.undo()
            time.tzset()
