"""The helpers of `support.py` that decide whether a test runs."""

import errno
from pathlib import Path

import pytest

from support import RAW, raw_name


def test_a_name_that_is_not_utf8_is_made_where_the_filesystem_takes_it(tmp_path: Path) -> None:
    assert raw_name(tmp_path) == RAW
    assert not (tmp_path / RAW).exists()


def test_a_filesystem_that_refuses_names_that_are_not_utf8_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path) -> None:  # as APFS does
        raise OSError(errno.EILSEQ, "Illegal byte sequence", str(path))

    monkeypatch.setattr(Path, "touch", refuse)
    with pytest.raises(pytest.skip.Exception):
        raw_name(tmp_path)


def test_another_failure_to_make_the_name_fails(tmp_path: Path) -> None:
    try:
        with pytest.raises(FileNotFoundError):
            raw_name(tmp_path / "missing")
    except pytest.skip.Exception as skipped:  # would hide that the directory is not there
        pytest.fail(f"skipped: {skipped}")
