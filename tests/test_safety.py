from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import MakeRepo, try_symlink

from verdictwise import UnsafeInputError, run_tests
from verdictwise.safety import resolve_repo, validate_node_id

PY = sys.executable


@pytest.mark.parametrize(
    "node_id",
    [
        "-p evil",
        "--rootdir=/",
        "-x",
        "tests/test_a.py::test\x00x",
        "tests/test_a.py::test\nx",
        "tests/test_a.py::test\rx",
        "",
        "::test_a",
    ],
)
def test_bad_node_ids_are_rejected(make_repo: MakeRepo, node_id: str) -> None:
    repo = make_repo({"tests/test_a.py": "def test_a():\n    pass\n"})
    with pytest.raises(UnsafeInputError):
        run_tests(repo, [node_id], python=PY, timeout_s=60)


@pytest.mark.parametrize(
    "node_id",
    [
        "tests/test_a.py::test_x[a|b]",
        "tests/test_a.py::test_x[$10]",
        "tests/test_a.py::test_x[a;b]",
        "tests/test_a.py::test_x[two words]",
        "tests/test_a.py::test_x[$(rm -rf ~)]",
        "tests/test_a.py::TestC::test_x[-1]",
        "tests",
    ],
)
def test_shell_characters_are_allowed(make_repo: MakeRepo, node_id: str) -> None:
    repo = resolve_repo(make_repo({"tests/test_a.py": ""}))
    assert validate_node_id(repo, node_id) == node_id


def test_path_outside_repo_is_rejected(make_repo: MakeRepo, tmp_path: Path) -> None:
    repo = make_repo({"tests/test_a.py": "def test_a():\n    pass\n"})
    outside = tmp_path / "outside_test.py"
    outside.write_text("def test_o():\n    pass\n", encoding="utf-8")
    for node_id in ("../outside_test.py::test_o", str(outside) + "::test_o"):
        with pytest.raises(UnsafeInputError, match="outside the repo"):
            run_tests(repo, [node_id], python=PY, timeout_s=60)


def test_symlink_escaping_repo_is_rejected(make_repo: MakeRepo, tmp_path: Path) -> None:
    repo = make_repo({"tests/test_a.py": "def test_a():\n    pass\n"})
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "test_o.py").write_text("def test_o():\n    pass\n", encoding="utf-8")
    try_symlink(repo / "linked", outside, is_dir=True)
    with pytest.raises(UnsafeInputError, match="outside the repo"):
        run_tests(repo, ["linked/test_o.py::test_o"], python=PY, timeout_s=60)


def test_symlink_inside_repo_is_allowed(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_a.py": "def test_a():\n    pass\n"})
    try_symlink(repo / "alias.py", repo / "tests" / "test_a.py")
    assert validate_node_id(resolve_repo(repo), "alias.py::test_a") == "alias.py::test_a"


def test_missing_repo_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UnsafeInputError, match="does not exist"):
        run_tests(tmp_path / "nope", None, python=PY, timeout_s=60)


def test_repo_that_is_a_file_is_rejected(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(UnsafeInputError, match="not a directory"):
        run_tests(f, None, python=PY, timeout_s=60)
