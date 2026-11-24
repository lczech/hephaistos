"""What keeps the tests away from the real files of the user: the checks of `conftest.py`."""

import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from hephaistos.core.utils.paths import HOME_VARIABLE, Paths

#: The variables that lead to the files of the user.
HOMES = ("HOME", HOME_VARIABLE)
DATABASE = "the database"


def homes(env: Mapping[str, str]) -> dict[str, str | None]:
    """The values of HOMES in `env`, and the database the Core would use with it."""
    found: dict[str, str | None] = {name: env.get(name) for name in HOMES}
    found[DATABASE] = str(Paths.from_environment(env).database)
    return found


#: Those as the tests found them, once conftest.py imported this: the real ones.
REAL = {name: Path(value).resolve() for name, value in homes(os.environ).items() if value}


def check_homes(base: Path, env: Mapping[str, str] = os.environ) -> None:
    """Fails the test unless HOME, HEPHAISTOS_HOME and the database are in `base`, the temporary
    folder of pytest, and none is the real one.

    A relative path counts from the current directory; where that is gone, it leads nowhere.
    """
    for name, value in homes(env).items():
        if value is None:
            pytest.fail(f"{name} is not set: a test could reach the real files", pytrace=False)
        try:
            path = Path(value).resolve()
        except FileNotFoundError:  # relative, in a current directory that is gone
            continue
        if path == REAL.get(name):
            pytest.fail(f"{name} is {value}, the real one", pytrace=False)
        if not path.is_relative_to(base):
            pytest.fail(
                f"{name} is {value}, not in {base}, the temporary folder of pytest:"
                " a test could reach the real files",
                pytrace=False,
            )
