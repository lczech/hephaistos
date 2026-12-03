import dataclasses
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hephaistos.cli import tty
from hephaistos.cli.main import app
from hephaistos.core import config
from hephaistos.core.utils import logs
from hephaistos.core.utils.paths import Paths
from support import executable

runner = CliRunner()

TRACEBACK = "Traceback (most recent call last):\n  File \"x.py\", line 1\nKeyError: 'branch'"


def _write(paths: Paths, at: datetime, message: str, level: str = "INFO", **fields: object) -> None:
    record = {"at": at.isoformat(), "level": level, "process": "cli", "pid": 7, "message": message}
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with logs.day_file(paths.state_dir, at.date()).open("a", encoding="utf-8") as file:
        file.write(logs.json_text(record | fields) + "\n")


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 10, 8, 12, 0, 0, 123000, tzinfo=UTC),
        datetime(2026, 10, 8, 0, 0, 30, 123000, tzinfo=UTC),  # records on the day before too
    ],
)
def test_show(paths: Paths, now: datetime) -> None:
    """At times of its own, not of the clock: the same whatever the time of day it runs."""
    _write(paths, now - timedelta(days=1), "yesterday", "WARNING")
    _write(paths, now - timedelta(minutes=2), "unexpected KeyError", "ERROR", error=TRACEBACK)
    _write(paths, now - timedelta(minutes=1), "recorded clone.registered", event="e1")
    with logs.day_file(paths.state_dir, now.date()).open("a", encoding="utf-8") as file:
        file.write("cut sho\n")

    result = runner.invoke(app, ["log", "show"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == 6
    assert lines[0].endswith("WARNING cli[7] yesterday")
    assert lines[1].endswith("ERROR cli[7] unexpected KeyError")
    assert lines[-1].endswith("INFO  cli[7] recorded clone.registered event=e1")
    assert result.stderr == "skipped 1 unreadable line\n"

    reverse = runner.invoke(app, ["log", "show", "--reverse", "-n", "2"]).stdout.splitlines()
    assert reverse[0].endswith("INFO  cli[7] recorded clone.registered event=e1")
    assert reverse[1].endswith("ERROR cli[7] unexpected KeyError")
    brief = runner.invoke(app, ["log", "show", "--brief", "-n", "2", "--level", "error"])
    assert brief.stdout.splitlines()[1:] == ["    ↳ KeyError: 'branch'"]
    ninety_seconds_before = (now - timedelta(seconds=90)).isoformat()
    since = runner.invoke(app, ["log", "show", "--since", ninety_seconds_before, "--json"])
    [entry] = [json.loads(line) for line in since.stdout.splitlines()]
    assert entry["record"]["event"] == "e1"
    assert entry["position"].startswith(f"{(now - timedelta(minutes=1)).date()}:")  # its own day


@pytest.mark.usefixtures("paths")
@pytest.mark.parametrize("refused", ["--until", "--reverse"])
def test_show_follow_refuses(refused: str) -> None:
    args = [refused, "1h"] if refused == "--until" else [refused]
    result = runner.invoke(app, ["log", "show", "--follow", *args])
    assert result.exit_code == 2
    assert f"leave out {refused}" in result.output


def test_pages_on_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paged = tmp_path / "paged"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("PAGER", f"sh -c 'cat > {paged}'")
    tty.page("one\ntwo")
    assert paged.read_text(encoding="utf-8") == "one\ntwo\n"


def test_pages_with_less_without_a_pager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A `less` that writes what it gets and the LESS it runs with: FRX, unless the user set one.
    executable((tmp_path / "less"), f'#!/bin/sh\n{{ echo "$LESS"; cat; }} > {tmp_path / "paged"}\n')
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("PAGER", "")
    monkeypatch.delenv("LESS", raising=False)
    tty.page("one")
    assert (tmp_path / "paged").read_text(encoding="utf-8") == "FRX\none\n"
    monkeypatch.setenv("LESS", "S")
    tty.page("one")
    assert (tmp_path / "paged").read_text(encoding="utf-8") == "S\none\n"


def test_prune(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    # The clock, as `prune` reads it as it runs; files kept or deleted with a day of margin, so
    # that a midnight between this and the command changes nothing.
    now = datetime.now(UTC)
    today = now.date()
    for days in (40, 9, 6, 0):  # not 8 or 7, beside the limit
        _write(paths, now - timedelta(days=days), f"{days} days ago")
    (paths.state_dir / "notes.txt").write_text("not a log", encoding="utf-8")

    refused = runner.invoke(app, ["log", "prune", "--keep", "7d"])
    assert refused.exit_code == 1
    assert "add --yes to delete them" in str(refused.exception)

    monkeypatch.setattr(tty, "interactive", lambda: True)
    declined = runner.invoke(app, ["log", "prune", "--keep", "7d"], input="n\n")
    assert declined.exit_code == 1
    assert declined.output.splitlines()[1].endswith(
        f"{today - timedelta(days=40)} to {today - timedelta(days=9)}: 2 files"
    )
    assert len(logs.day_files(paths.state_dir)) == 4

    result = runner.invoke(app, ["log", "prune", "--keep", "7d", "--yes"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Deleted 2 log files (")
    assert [day for day, _ in logs.day_files(paths.state_dir)] == [
        today - timedelta(days=6),
        today,
    ]
    assert (paths.state_dir / "notes.txt").exists()
    assert runner.invoke(app, ["log", "prune", "--keep", "7d"]).output == "Nothing to prune\n"

    retention = dataclasses.replace(config.DEFAULTS.log, retention_days=1)  # today's, if it moved
    config.activate(dataclasses.replace(config.DEFAULTS, log=retention))
    everything = runner.invoke(app, ["log", "prune", "--yes"])
    assert everything.output.startswith("Deleted 1 log file (")
    assert [day for day, _ in logs.day_files(paths.state_dir)] == [today]


def test_prune_leaves_out_a_file_deleted_meanwhile(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    for days in (40, 8):
        _write(paths, now - timedelta(days=days), f"{days} days ago")
    listed = logs.day_files

    def deleted_once_listed(directory: Path) -> list[tuple[date, Path]]:
        found = listed(directory)
        found[0][1].unlink()  # as a `log prune` beside this one would
        monkeypatch.setattr(logs, "day_files", listed)
        return found

    monkeypatch.setattr(logs, "day_files", deleted_once_listed)
    result = runner.invoke(app, ["log", "prune", "--keep", "7d", "--yes"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Deleted 1 log file (")


@pytest.mark.usefixtures("paths")
def test_prune_takes_days() -> None:
    result = runner.invoke(app, ["log", "prune", "--keep", "2w"])
    assert result.exit_code == 2
    assert "not a number of days like 7d" in result.output
