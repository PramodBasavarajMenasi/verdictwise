from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from conftest import MakeRepo, try_symlink, write_repo

from verdictwise import Outcome, RunStatus, run_tests
from verdictwise.pyenv import PythonUnavailable, resolve_python, venv_interpreter
from verdictwise.safety import resolve_repo

NO_ENV: dict[str, str] = {}


def test_explicit_python_wins_over_everything(repo_with_dotvenv: Path) -> None:
    env = {"VIRTUAL_ENV": str(repo_with_dotvenv / ".venv")}
    choice = resolve_python(resolve_repo(repo_with_dotvenv), sys.executable, env)
    assert choice.source == "option"
    assert choice.path == Path(sys.executable).absolute()


def test_explicit_python_missing_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(PythonUnavailable, match="--python"):
        resolve_python(tmp_path, str(tmp_path / "no-python"), NO_ENV)
    with pytest.raises(PythonUnavailable, match="not found on PATH"):
        resolve_python(tmp_path, "no-such-python-xyz", NO_ENV)


def test_virtual_env_wins_over_dotvenv(repo_with_dotvenv: Path, repo_with_bare_venv: Path) -> None:
    env = {"VIRTUAL_ENV": str(repo_with_bare_venv / "venv")}
    choice = resolve_python(resolve_repo(repo_with_dotvenv), None, env)
    assert choice.source == "VIRTUAL_ENV"
    assert choice.path == venv_interpreter(repo_with_bare_venv / "venv").absolute()


def test_virtual_env_without_interpreter_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(PythonUnavailable, match="VIRTUAL_ENV"):
        resolve_python(tmp_path, None, {"VIRTUAL_ENV": str(tmp_path / "gone")})


def test_dotvenv_in_repo(repo_with_dotvenv: Path) -> None:
    choice = resolve_python(resolve_repo(repo_with_dotvenv), None, NO_ENV)
    assert choice.source == ".venv"
    assert "found .venv/" in choice.why


def test_venv_in_repo(repo_with_bare_venv: Path) -> None:
    choice = resolve_python(resolve_repo(repo_with_bare_venv), None, NO_ENV)
    assert choice.source == "venv"


def test_nothing_found_is_unavailable_with_how_to_fix(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_a.py": ""})
    with pytest.raises(PythonUnavailable, match="pass --python"):
        resolve_python(resolve_repo(repo), None, NO_ENV)


def test_venv_symlink_escaping_repo_is_ignored(
    make_repo: MakeRepo, repo_with_dotvenv: Path
) -> None:
    repo = make_repo({"tests/test_a.py": ""})
    try_symlink(repo / ".venv", repo_with_dotvenv / ".venv", is_dir=True)
    with pytest.raises(PythonUnavailable, match="outside the repo"):
        resolve_python(resolve_repo(repo), None, NO_ENV)


def test_run_with_dotvenv_reports_which_python(repo_with_dotvenv: Path) -> None:
    result = run_tests(repo_with_dotvenv, None, env=_base_env(), timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.python is not None and result.python.source == ".venv"
    assert [t.outcome for t in result.tests] == [Outcome.PASSED]


def test_run_without_pytest_is_unknown_not_regression(repo_with_bare_venv: Path) -> None:
    result = run_tests(repo_with_bare_venv, None, env=_base_env(), timeout_s=120)
    assert result.status is RunStatus.UNKNOWN
    assert "pytest cannot be imported" in result.reason
    assert "found venv/" in result.reason
    assert result.tests == ()


def test_run_with_no_python_is_unknown(tmp_path: Path) -> None:
    repo = write_repo(tmp_path / "r", {"tests/test_a.py": "def test_a():\n    pass\n"})
    result = run_tests(repo, None, env=_base_env(), timeout_s=60)
    assert result.status is RunStatus.UNKNOWN
    assert "pass --python" in result.reason
    assert result.python is None


def _base_env() -> dict[str, str]:
    """A minimal environment without VIRTUAL_ENV (Windows needs SYSTEMROOT to start Python)."""
    keep = ("SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "HOME", "USERPROFILE", "PATH")
    return {k: v for k, v in os.environ.items() if k in keep}


def _plant(dir_: Path, name: str) -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    exe = dir_ / (name + ".exe" if sys.platform == "win32" else name)
    exe.write_text("planted", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_bare_python_name_found_inside_repo_is_refused(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = resolve_repo(make_repo({"tests/test_a.py": ""}))
    _plant(repo / "bin", "pyplanted")
    monkeypatch.setenv("PATH", str(repo / "bin"))
    with pytest.raises(PythonUnavailable, match="inside the repo"):
        resolve_python(repo, "pyplanted", NO_ENV)


def test_bare_python_name_ignores_current_directory(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = resolve_repo(make_repo({"tests/test_a.py": ""}))
    cwd = tmp_path / "cwd"
    _plant(cwd, "pyplanted")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(PythonUnavailable, match="not found on PATH"):
        resolve_python(repo, "pyplanted", NO_ENV)


def test_bare_python_name_on_path_outside_repo(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = resolve_repo(make_repo({"tests/test_a.py": ""}))
    exe = _plant(tmp_path / "tools", "pyplanted")
    monkeypatch.setenv("PATH", "." + os.pathsep + str(tmp_path / "tools"))
    choice = resolve_python(repo, "pyplanted", NO_ENV)
    assert choice.path == exe and choice.source == "option"
