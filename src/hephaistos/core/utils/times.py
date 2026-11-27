"""Points in time: as people give and read them (`2h` ago, a date), as JSON and in Unix ms."""

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 60 * 60, "d": 24 * 60 * 60}
_DURATION = re.compile(r"(\d+)([smhd])")


def parse_time(value: str, now: datetime) -> datetime:
    """A duration before `now` (`2h`), or a date or time in ISO form, local unless it says.

    Raises ValueError, saying what it takes.
    """
    if match := _DURATION.fullmatch(value):
        return now - timedelta(seconds=int(match[1]) * _UNIT_SECONDS[match[2]])
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"{value!r} is neither a duration like 2h nor a date like 2026-10-05"
        ) from None
    return parsed if parsed.tzinfo else parsed.astimezone()


def ms_datetime(ms: int) -> datetime:
    """Unix milliseconds as a datetime in UTC."""
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def unix_ms(moment: datetime, *, floor: bool = False) -> int:
    """A datetime in Unix milliseconds, rounded; `floor` for the millisecond it falls in."""
    ms = moment.timestamp() * 1000
    return math.floor(ms) if floor else round(ms)


def iso_text(moment: datetime | None) -> str | None:
    """A time in ISO form, as JSON gives it, e.g. `2026-10-05T14:03:21.123456+00:00`; or None."""
    return None if moment is None else moment.isoformat()


type TimeSpec = Literal["minutes", "seconds", "milliseconds"]


def local_time_text(moment: datetime, timespec: TimeSpec = "seconds") -> str:
    """A time in local time, to `timespec` as `datetime.isoformat` takes it.

    `2026-10-05 14:03`, `2026-10-05 14:03:21`, `2026-10-05 14:03:21.123`.
    """
    return moment.astimezone().replace(tzinfo=None).isoformat(" ", timespec)
