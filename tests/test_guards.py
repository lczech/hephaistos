"""The guards of `conftest.py`, which no test can undo, and the rule that no test tries."""

import ast
import os
from pathlib import Path

import pytest

import guards
from hephaistos.core.utils.paths import HOME_VARIABLE
from hephaistos.desktop import apparmor

TESTS = Path(__file__).parent


def test_undoing_the_monkeypatch_of_a_test_keeps_the_guards(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    guarded = dict(os.environ)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    monkeypatch.setattr(apparmor, "RESTRICTION", tmp_path / "restriction")
    monkeypatch.undo()  # the one call that test_no_test_undoes_its_monkeypatch allows
    assert dict(os.environ) == guarded
    base = tmp_path_factory.getbasetemp()
    guards.check_homes(base)
    assert apparmor.RESTRICTION.is_relative_to(base)


def test_the_guards_are_set_up_before_the_monkeypatch_of_a_test(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So that pytest undoes the changes of the test first, and those of the guards last."""
    del monkeypatch
    assert request.fixturenames.index("guarded") < request.fixturenames.index("monkeypatch")


def _failure(base: Path, env: dict[str, str]) -> str:
    """The message with which `check_homes` fails for `env`."""
    with pytest.raises(pytest.fail.Exception) as failed:
        guards.check_homes(base, env)
    return str(failed.value)


def test_homes_outside_the_temporary_folder_fail(tmp_path: Path) -> None:
    base = tmp_path / "base"
    inside = {"HOME": str(base / "user"), HOME_VARIABLE: str(base / "home")}
    guards.check_homes(base, inside)
    assert _failure(base, {**inside, "HOME": "/elsewhere"}) == (
        f"HOME is /elsewhere, not in {base}, the temporary folder of pytest:"
        " a test could reach the real files"
    )
    assert _failure(base, {"HOME": inside["HOME"]}) == (
        "HEPHAISTOS_HOME is not set: a test could reach the real files"
    )


def test_the_real_homes_fail_even_inside_the_temporary_folder(tmp_path: Path) -> None:
    real = guards.REAL["HOME"]
    env = {"HOME": str(real), HOME_VARIABLE: str(tmp_path)}
    assert _failure(real.parent, env) == f"HOME is {real}, the real one"


def test_a_relative_home_counts_from_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    (base / "work").mkdir(parents=True)
    env = {"HOME": str(base / "user"), HOME_VARIABLE: "home"}
    monkeypatch.chdir(base / "work")
    guards.check_homes(base, env)
    monkeypatch.chdir(tmp_path)
    assert _failure(base, env).startswith(f"HEPHAISTOS_HOME is home, not in {base}")
    (tmp_path / "gone").mkdir()
    monkeypatch.chdir(tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    guards.check_homes(base, env)  # leads nowhere


@pytest.mark.xfail(raises=pytest.fail.Exception, strict=True, reason="the guard fails it")
def test_a_test_that_leaves_its_files_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/nonexistent/hephaistos-tests/user")


def _undoes_a_monkeypatch(path: Path) -> list[str]:
    """Where `path` calls `monkeypatch.undo()`, by file and line; but in the test above."""
    tree = ast.parse(path.read_text())
    allowed = test_undoing_the_monkeypatch_of_a_test_keeps_the_guards.__name__
    spared = {
        node
        for function in ast.walk(tree)
        if path == Path(__file__) and isinstance(function, ast.FunctionDef)
        if function.name == allowed
        for node in ast.walk(function)
    }
    return [
        f"{path}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "undo"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "monkeypatch"
        and node not in spared
    ]


def test_no_test_undoes_its_monkeypatch() -> None:
    """It would undo what its fixtures changed, mid-test; `monkeypatch.context()` scopes one."""
    files = sorted(TESTS.rglob("*.py"))
    assert Path(__file__) in files
    found = [where for path in files for where in _undoes_a_monkeypatch(path)]
    assert found == []


def test_an_undone_monkeypatch_is_found(tmp_path: Path) -> None:
    sample = tmp_path / "test_sample.py"
    sample.write_text(
        "def test_x(monkeypatch):\n"
        "    with monkeypatch.context() as scoped:\n"
        "        scoped.undo()\n"
        "    monkeypatch.undo()\n"
    )
    assert [line.rpartition(":")[2] for line in _undoes_a_monkeypatch(sample)] == ["4"]
