"""Text for people."""

import unicodedata

from hephaistos.core.utils.errors import HephaistosError

_NAMED = {"\t": "\\t", "\n": "\\n", "\r": "\\r"}
_SURROGATES = range(0xDC80, 0xDD00)  # bytes that are not UTF-8, as `surrogateescape` keeps them


def escaped(text: str) -> str:
    r"""`text` safe to print on one line: control characters as `\t`, `\n` or `\x01`.

    Also bytes that are not UTF-8 as `\xff`, and Unicode line separators as `\u2028`. Names
    and paths may hold any of them; nothing else changes.
    """
    if text.isprintable():
        return text
    shown: list[str] = []
    for character in text:
        code = ord(character)
        if code in _SURROGATES:
            shown.append(f"\\x{code - 0xDC00:02x}")
        elif unicodedata.category(character) in ("Cc", "Cs"):
            shown.append(_NAMED.get(character, f"\\x{code:02x}"))
        elif unicodedata.category(character) in ("Zl", "Zp"):
            shown.append(f"\\u{code:04x}")
        else:
            shown.append(character)
    return "".join(shown)


def program_text(program: str) -> str:
    """A program as messages name it: in single quotes, escaped, `'vim'`.

    A program named in what users read goes in single quotes, through this helper.
    """
    return f"'{escaped(program)}'"


# Text from outside, e.g. a name, a path or what a program printed, may hold bytes that are not
# UTF-8, which Python keeps as lone surrogates (`surrogateescape`); a JSON `\udcff` gives one too.
# hephaistos takes only UTF-8: a name or path it acts on is checked where it enters, and refused
# or skipped (`check_utf8`), never changed, as a name with its bytes replaced may name another
# thing; text that is only shown is made UTF-8 (`utf8`).


class NotUTF8Error(HephaistosError):
    """A name or path from outside is not UTF-8, as hephaistos needs."""


def is_utf8(text: str) -> bool:
    """Whether `text`, e.g. a path, is one that UTF-8 can hold: without lone surrogates."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def check_utf8(text: str, what: str, remedy: str) -> None:
    """Raises NotUTF8Error unless `text` is UTF-8: `<what> <text, escaped> is not UTF-8; <remedy>`.

    For a name or path that hephaistos acts on or keeps, where it enters.
    """
    if not is_utf8(text):
        raise NotUTF8Error(f"{what} {escaped(text)} is not UTF-8; {remedy}")


def backslashed(text: str) -> str:
    r"""A message, e.g. from git, as UTF-8 can hold it: bytes that are not UTF-8 as `\xff`.

    Unlike `escaped`, it keeps line breaks; for messages of several lines.
    """
    return text.encode(errors="surrogateescape").decode(errors="backslashreplace")


def utf8(text: str) -> str:
    """Text only to show, as UTF-8 can hold it: bytes that are not UTF-8 as `�`."""
    return text.encode(errors="surrogateescape").decode(errors="replace")


def number_text(count: int, noun: str, plural: str | None = None) -> str:
    """`1 Clone`, `2 Clones`; `plural` for nouns not ending in `s` there."""
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


_THOUSAND = 1000


def size_text(size: int) -> str:
    """A size in bytes, as `512 B`, `3.4 kB`, `12 kB`, `1.2 MB`, as the GUI shows it.

    In the unit its rounded amount stays below 1000 in: 999,600 bytes are `1.0 MB`, not `1000 kB`.
    """
    if size < _THOUSAND:
        return f"{size} B"
    for factor, unit in ((1e3, "kB"), (1e6, "MB")):
        if round(size / factor) < _THOUSAND:
            return _amount(size / factor, unit)
    return _amount(size / 1e9, "GB")


def _amount(value: float, unit: str) -> str:
    """One decimal below 10 (as rounded: 9.96 is `10`), else whole: `3.4 kB`, `12 kB`."""
    tenth = f"{value:.1f}"
    return f"{tenth} {unit}" if float(tenth) < 10 else f"{round(value)} {unit}"  # noqa: PLR2004
