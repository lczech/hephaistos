import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hephaistos.core.utils import logs, redaction
from support import Spawn


def _record(message: str, at: datetime | None = None, **fields: object) -> logging.LogRecord:
    record = logging.makeLogRecord({"name": "hephaistos.test", "msg": message, **fields})
    record.levelname = "INFO"
    if at is not None:
        record.created = at.timestamp()
    return record


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_records_are_json_lines(tmp_path: Path) -> None:
    handler = logs.DayFileHandler(tmp_path / "logs", "cli")
    at = datetime(2026, 10, 8, 12, 0, 0, 123000, tzinfo=UTC)
    handler.emit(_record("recorded %s", at, args=("clone.moved",), event=Path("/x"), count=2))
    try:
        raise ValueError("a bug")  # noqa: TRY301 - for a real traceback
    except ValueError:
        handler.emit(_record("failed\nbadly", at, exc_info=sys.exc_info()))

    path = tmp_path / "logs" / "2026-10-08.jsonl"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    first, second = _lines(path)
    assert first == {
        "at": "2026-10-08T12:00:00.123Z",
        "level": "INFO",
        "process": "cli",
        "pid": first["pid"],
        "logger": "hephaistos.test",
        "message": "recorded clone.moved",
        "event": "/x",
        "count": 2,
    }
    assert second["message"] == "failed\nbadly"
    error = str(second["error"])
    assert error.startswith("Traceback (most recent call last):")
    assert error.endswith("ValueError: a bug")


def test_undecodable_text_stays_one_valid_line(tmp_path: Path) -> None:
    handler = logs.DayFileHandler(tmp_path, "cli")
    name = b"caf\xe9".decode(errors="surrogateescape")
    handler.emit(_record("observed %s", args=(name,)))
    [path] = [path for _, path in logs.day_files(tmp_path)]
    [line] = _lines(path)
    assert line["message"] == f"observed {name}"
    assert handler.failure is None


def test_records_go_to_the_file_of_their_utc_day(tmp_path: Path) -> None:
    handler = logs.DayFileHandler(tmp_path, "cli")
    late = datetime(2026, 10, 8, 23, 59, 59, tzinfo=UTC)
    for at in (late, late + timedelta(seconds=2), late + timedelta(days=1)):
        handler.emit(_record("tick", at))
    assert [(day, len(_lines(path))) for day, path in logs.day_files(tmp_path)] == [
        (date(2026, 10, 8), 1),
        (date(2026, 10, 9), 2),
    ]


def test_first_record_of_a_day_deletes_files_past_retention(tmp_path: Path) -> None:
    today = date(2026, 10, 8)
    for days in (31, 30, 1):
        logs.day_file(tmp_path, today - timedelta(days=days)).write_text("{}\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a log", encoding="utf-8")
    handler = logs.DayFileHandler(tmp_path, "cli")  # retention_days = 30
    handler.emit(_record("first", datetime(2026, 10, 8, 9, tzinfo=UTC)))
    assert [day for day, _ in logs.day_files(tmp_path)] == [
        date(2026, 9, 8),
        date(2026, 10, 7),
        today,
    ]
    assert (tmp_path / "notes.txt").exists()


def test_a_day_already_begun_deletes_nothing(tmp_path: Path) -> None:
    today = date(2026, 10, 8)
    old = logs.day_file(tmp_path, today - timedelta(days=40))
    old.write_text("{}\n", encoding="utf-8")
    logs.day_file(tmp_path, today).write_text(
        "{}\n", encoding="utf-8"
    )  # another process wrote today
    logs.DayFileHandler(tmp_path, "cli").emit(_record("later", datetime(2026, 10, 8, tzinfo=UTC)))
    assert old.exists()


def test_a_write_cut_short_loses_its_record_and_writing_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its half line ended by the next write, so that readers take every whole record."""
    handler = logs.DayFileHandler(tmp_path, "cli")
    now = datetime.now(UTC).replace(microsecond=0)  # within the days kept, as the warning
    write = os.write
    sizes: list[int] = []

    def short(descriptor: int, data: bytes) -> int:
        sizes.append(len(data))
        return write(descriptor, data[:64])  # as write(2) may, e.g. at a limit of file size

    monkeypatch.setattr(os, "write", short)
    handler.emit(_record("x" * 1000, now))
    # The rest is not written: after the record of another process, it would break both.
    assert len(sizes) == 1
    assert isinstance(handler.failure, OSError)
    monkeypatch.setattr(os, "write", write)
    logging.getLogger().addHandler(handler)  # for the warning of the loss
    try:
        handler.emit(_record("written", now))
    finally:
        logging.getLogger().removeHandler(handler)
    assert handler.failure is None
    reading = logs.read(tmp_path, logs.Selection())
    messages = {str(entry.record["message"]) for entry in reading.entries}
    since = now.isoformat(sep=" ")
    assert messages == {"written", f"lost 1 records of the log since {since}: writing them failed"}
    assert reading.skipped == 1  # the half line


def test_a_failed_write_loses_its_record_and_writing_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. while the disk is full; the first write that succeeds after tells of the loss."""
    handler = logs.DayFileHandler(tmp_path, "cli")
    now = datetime.now(UTC).replace(microsecond=0)  # within the days kept, as the warning
    write = os.write

    def full(_descriptor: int, _data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", full)
    handler.emit(_record("lost", now))
    handler.emit(_record("also lost", now))
    assert isinstance(handler.failure, OSError)
    monkeypatch.setattr(os, "write", write)
    logging.getLogger().addHandler(handler)
    try:
        handler.emit(_record("written", now))
    finally:
        logging.getLogger().removeHandler(handler)
    assert handler.failure is None
    reading = logs.read(tmp_path, logs.Selection())
    messages = {str(entry.record["message"]) for entry in reading.entries}
    since = now.isoformat(sep=" ")
    assert messages == {"written", f"lost 2 records of the log since {since}: writing them failed"}
    assert reading.skipped == 0


def test_a_failure_to_write_is_kept_quietly(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the directory should be", encoding="utf-8")
    handler = logs.DayFileHandler(blocked / "logs", "cli")
    handler.emit(_record("lost"))
    assert isinstance(handler.failure, OSError)
    handler.emit(_record("also lost"))


def _fail() -> None:
    raise ZeroDivisionError


def test_start_logs_uncaught_exceptions_in_threads(tmp_path: Path) -> None:
    handler = logs.start(logs.Setup(tmp_path, "daemon", logging.INFO))
    try:
        thread = threading.Thread(target=_fail, name="observer")
        thread.start()
        thread.join()
    finally:
        logs.stop()
    [path] = [path for _, path in logs.day_files(tmp_path)]
    [line] = _lines(path)
    assert line["level"] == "CRITICAL"
    assert line["message"] == "uncaught ZeroDivisionError in observer"
    assert "ZeroDivisionError" in str(line["error"])
    assert logging.getLogger().handlers.count(handler) == 0


UNCAUGHT = """
import logging, sys, threading
from pathlib import Path
from hephaistos.core.utils import logs, redaction
logs.start(logs.Setup(Path(sys.argv[1]), "cli", logging.INFO, shown=sys.argv[2] == "shown"))
redaction.hide("known-value-0123456789")
def fail():
    raise ValueError("known-value-0123456789 at https://example.org/a")
thread = threading.Thread(target=fail, name="observer")
thread.start()
thread.join()
fail()
"""


@pytest.mark.parametrize("shown", ["shown", "not shown"])
def test_uncaught_exceptions_reach_stderr_redacted_once(
    tmp_path: Path, spawned: Spawn, shown: str
) -> None:
    """In the main thread and another: shown as a record, or else as Python shows them."""
    process = spawned(
        [sys.executable, "-c", UNCAUGHT, str(tmp_path), shown],
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    _, stderr = process.communicate(timeout=60)
    assert process.returncode == 1
    assert "known-value" not in stderr
    assert stderr.count("ValueError: … at https://example.org/a") == 2  # once each


def test_start_logs_at_its_level_also_from_loggers_set_lower(tmp_path: Path) -> None:
    lower = logging.getLogger("hephaistos.test")
    lower.setLevel(logging.DEBUG)
    logs.start(logs.Setup(tmp_path, "cli", logging.WARNING))
    try:
        lower.info("left out")
        lower.warning("kept")
    finally:
        logs.stop()
        lower.setLevel(logging.NOTSET)
    [path] = [path for _, path in logs.day_files(tmp_path)]
    assert [line["message"] for line in _lines(path)] == ["kept"]


def test_debug_records_of_ours_are_captured(caplog: pytest.LogCaptureFixture) -> None:
    """For the report of a failed test, as tests/conftest.py sets our loggers; others not."""
    logging.getLogger("hephaistos.test").debug("ours")
    logging.getLogger("elsewhere").debug("theirs")
    assert caplog.record_tuples == [("hephaistos.test", logging.DEBUG, "ours")]


WRITER = """
import logging, sys
from pathlib import Path
from hephaistos.core.utils import logs
logs.start(logs.Setup(Path(sys.argv[1]), "cli", logging.INFO))
for number in range(300):
    logging.getLogger("hephaistos.test").info("record %d", number, extra={"pad": "x" * 2000})
"""


def test_processes_appending_at_once_keep_every_record_whole(
    tmp_path: Path, spawned: Spawn
) -> None:
    writers = [spawned([sys.executable, "-c", WRITER, str(tmp_path)]) for _ in range(4)]
    assert [writer.wait(timeout=60) for writer in writers] == [0] * 4
    lines = [line for _, path in logs.day_files(tmp_path) for line in _lines(path)]
    assert len(lines) == 4 * 300
    assert len({(line["pid"], line["message"]) for line in lines}) == 4 * 300


def _line(at: datetime, message: str, level: str = "INFO", pid: int = 1, **fields: object) -> str:
    record = {"at": at.isoformat(), "level": level, "process": "cli", "pid": pid}
    return logs.json_text(record | {"message": message, **fields}) + "\n"


def _write(directory: Path, *lines: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for line in lines:
        at = datetime.fromisoformat(json.loads(line)["at"])
        with logs.day_file(directory, at.astimezone(UTC).date()).open(
            "a", encoding="utf-8"
        ) as file:
            file.write(line)


DAY = datetime(2026, 10, 8, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    "line",
    [
        b"",
        b"{",
        b"[1]",
        b'{"at": "x", "level": "INFO", "message": "m"}',
        b'{"at": "2026-10-08"}',
        b'{"at": "2026-10-08T10:00:00", "level": "INFO", "message": "a time without its offset"}',
    ],
)
def test_lines_that_arent_records(line: bytes) -> None:
    assert logs.parsed(line) is None


def _messages(reading: logs.Reading) -> list[object]:
    return [entry.record["message"] for entry in reading.entries]


def test_read_the_newest_selected_records_newest_first(tmp_path: Path) -> None:
    _write(
        tmp_path,
        _line(DAY - timedelta(days=2), "old"),
        _line(DAY - timedelta(days=1), "warned", "WARNING", pid=2),
        _line(DAY, "first"),
        _line(DAY + timedelta(minutes=1), "failed", "ERROR", pid=2),
    )
    with logs.day_file(tmp_path, DAY.date() - timedelta(days=1)).open(
        "a", encoding="utf-8"
    ) as file:
        file.write("not a record\n")
    everything = logs.read(tmp_path, logs.Selection(), today=DAY.date())
    assert _messages(everything) == ["failed", "first", "warned", "old"]
    assert everything.skipped == 1
    newest = logs.read(tmp_path, logs.Selection(), 2, today=DAY.date())
    assert _messages(newest) == ["failed", "first"]
    warnings = logs.Selection(level=logging.WARNING)
    assert _messages(logs.read(tmp_path, warnings, today=DAY.date())) == ["failed", "warned"]
    assert _messages(logs.read(tmp_path, logs.Selection(pid=2), 1, today=DAY.date())) == ["failed"]
    yesterday = logs.Selection(since=DAY - timedelta(days=1), until=DAY - timedelta(hours=1))
    assert _messages(logs.read(tmp_path, yesterday, today=DAY.date())) == ["warned"]
    assert logs.read(tmp_path, logs.Selection(process="daemon"), today=DAY.date()).entries == []


def test_read_pages_back_by_position(tmp_path: Path) -> None:
    # Records of the same millisecond, across two days: each page goes on where the last ended.
    _write(
        tmp_path,
        *(_line(DAY - timedelta(days=1), f"yesterday {n}") for n in range(3)),
        *(_line(DAY, f"today {n}", "DEBUG" if n == 1 else "INFO") for n in range(4)),
    )
    selection = logs.Selection(level=logging.INFO)
    pages: list[list[object]] = []
    before: logs.Position | None = None
    while page := logs.read(tmp_path, selection, 2, before=before, today=DAY.date()).entries:
        pages.append([entry.record["message"] for entry in page])
        before = page[-1].position
    assert pages == [
        ["today 3", "today 2"],
        ["today 0", "yesterday 2"],
        ["yesterday 1", "yesterday 0"],
    ]


def test_positions_are_day_and_offset(tmp_path: Path) -> None:
    first, second = _line(DAY, "first"), _line(DAY, "second")
    _write(tmp_path, first, second)
    entries = logs.read(tmp_path, logs.Selection(), today=DAY.date()).entries
    assert [str(entry.position) for entry in entries] == [
        f"2026-10-08:{len(first)}",
        "2026-10-08:0",
    ]
    assert logs.Position.parse("2026-10-08:42") == logs.Position(DAY.date(), 42)
    for text in ("2026-10-08", "2026-13-01:0", "2026-10-08:-1", "x:1"):
        with pytest.raises(ValueError, match="is not a position like 2026-10-14:18734"):
            logs.Position.parse(text)


def test_read_leaves_out_a_line_still_being_written(tmp_path: Path) -> None:
    _write(tmp_path, _line(DAY, "done"))
    path = logs.day_file(tmp_path, DAY.date())
    complete = path.stat().st_size
    with path.open("a", encoding="utf-8") as file:
        file.write('{"at": "2026-10-08T12:00:01+00:00", "le')
    reading = logs.read(tmp_path, logs.Selection(), today=DAY.date())
    assert _messages(reading) == ["done"]
    assert (reading.skipped, reading.offset) == (0, complete)


def test_follow_continues_where_reading_stopped_and_into_the_next_day(tmp_path: Path) -> None:
    _write(tmp_path, _line(DAY, "before"))
    reading = logs.read(tmp_path, logs.Selection(), today=DAY.date())
    days = iter([DAY.date(), DAY.date() + timedelta(days=1)])
    following = logs.follow(
        tmp_path,
        logs.Selection(level=logging.INFO),
        reading,
        today=lambda: next(days),
        sleep=lambda _: None,
    )
    path = logs.day_file(tmp_path, DAY.date())
    with path.open("a", encoding="utf-8") as file:
        file.write(_line(DAY, "debug", "DEBUG") + _line(DAY, "after")[:10])
    with path.open("a", encoding="utf-8") as file:
        file.write(_line(DAY, "after")[10:])
    after = next(following)
    assert after.record["message"] == "after"
    assert after.position == logs.Position(
        DAY.date(), len(_line(DAY, "before") + _line(DAY, "debug", "DEBUG"))
    )
    _write(tmp_path, _line(DAY + timedelta(days=1), "tomorrow"))
    tomorrow = next(following)
    assert tomorrow.record["message"] == "tomorrow"
    assert tomorrow.position == logs.Position(DAY.date() + timedelta(days=1), 0)


def test_start_shows_records_on_stderr_and_is_remembered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = logs.Setup(tmp_path, "daemon", logging.DEBUG, shown=True)
    logs.start(setup)
    try:
        assert logs.active() == setup
        logging.getLogger("hephaistos.test").debug("shown %d", 1, extra={"count": 2})
    finally:
        logs.stop()
    assert logs.active() is None
    shown = capsys.readouterr().err.split(" ", 1)[1]  # after the time
    assert shown == f"DEBUG daemon[{os.getpid()}] shown 1 count=2\n"
    [path] = [path for _, path in logs.day_files(tmp_path)]
    assert [line["message"] for line in _lines(path)] == ["shown 1"]


def test_record_text(monkeypatch: pytest.MonkeyPatch) -> None:
    at = datetime(2026, 10, 8, 12, 0, 1, 5000, tzinfo=UTC)
    record: logs.Record = {
        "at": at.isoformat(),
        "level": "ERROR",
        "process": "cli",
        "pid": 7,
        "logger": "hephaistos.cli.main",
        "message": "unexpected KeyError",
        "path": "/x",
        "count": 2,
        "error": "Traceback (most recent call last):\n  File \"x.py\", line 1\nKeyError: 'branch'",
    }
    head = "ERROR cli[7] unexpected KeyError path=/x count=2"
    with monkeypatch.context() as zone:
        zone.setenv("TZ", "Asia/Tokyo")  # local times, not UTC, whatever the zone of the tests
        time.tzset()
        try:
            assert logs.record_text(record).splitlines() == [
                f"21:00:01.005 {head}",
                "    Traceback (most recent call last):",
                '      File "x.py", line 1',
                "    KeyError: 'branch'",
            ]
            assert logs.record_text(record, dated=True, brief=True).splitlines() == [
                f"2026-10-08 21:00:01.005 {head}",
                "    ↳ KeyError: 'branch'",
            ]
        finally:
            zone.undo()
            time.tzset()


def test_structured_fields_show_no_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Nested, or written as text by JSON, as a Path; in the log file and on stderr alike."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "known-value-0123456789"  # as the token of the Server
    redaction.hide(known)
    record = logging.LogRecord("other", logging.WARNING, __file__, 1, "note", (), None)
    record.payload = {"tokens": [known, f"x{known}"], "count": 3}
    record.path = tmp_path / known
    written = logs.JsonFormatter("daemon").format(record)
    fields = json.loads(written)
    assert fields["payload"] == {"tokens": ["…", "x…"], "count": 3}
    assert fields["path"] == f"{tmp_path}/…"
    shown = logs.TextFormatter("daemon").format(record)
    assert known not in written + shown


def test_the_names_of_fields_show_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the log file and on stderr alike, as other loggers may name a field anyhow."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "known-value-0123456789"
    redaction.hide(known)
    record = logging.LogRecord("other", logging.WARNING, __file__, 1, "note", (), None)
    setattr(record, known, "value")
    written = logs.JsonFormatter("daemon").format(record)
    assert json.loads(written)["…"] == "value"
    shown = logs.TextFormatter("daemon").format(record)
    assert "…=value" in shown
    assert known not in written + shown


def test_an_excerpt_is_redacted_before_it_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """A secret across the cut would leave its first part, which redaction no longer knows."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "k" * 43
    redaction.hide(known)
    text = "x" * (logs.QUOTED - 42) + known
    assert logs.excerpt(text) == "x" * (logs.QUOTED - 42) + "…"
    assert logs.excerpt(text.encode()) == ("x" * (logs.QUOTED - 42) + "…").encode()


def test_records_show_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the message, a text field and the traceback, whichever logger made it."""
    monkeypatch.setattr(redaction, "_secrets", ())
    known = "k" * 43
    redaction.hide(known)
    error = ValueError(f"bad {known}")
    raised = (ValueError, error, error.__traceback__)
    record = logging.LogRecord("other", logging.ERROR, __file__, 1, "at %s", (known,), raised)
    record.stderr = f"fatal: {known}"
    fields = json.loads(logs.JsonFormatter("daemon").format(record))
    assert fields["message"] == "at …"
    assert fields["stderr"] == "fatal: …"
    assert "ValueError: bad …" in fields["error"]
    assert "k" * 20 not in json.dumps(fields)
