from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import MakeRepo, pid_alive, wait_dead

from verdictwise import Limits, Outcome, RunStatus, run_tests
from verdictwise.leakcheck import assert_no_secrets

PY = sys.executable  # the dev environment has pytest

SAMPLE = {
    "tests/test_sample.py": """
        import pytest

        def test_pass():
            assert 1 + 1 == 2

        def test_fail():
            assert 1 + 1 == 3, "math is broken"

        @pytest.fixture
        def broken():
            raise RuntimeError("fixture exploded")

        def test_error(broken):
            pass

        @pytest.mark.skip(reason="not today")
        def test_skip():
            pass

        class TestGroup:
            def test_in_class(self):
                assert True
    """,
}


def test_full_suite_when_selection_is_empty(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, [], python=PY, timeout_s=120)

    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.selected == ()
    assert result.python is not None and result.python.source == "option"
    assert result.pytest_version
    outcomes = {t.node_id: t.outcome for t in result.tests}
    assert outcomes == {
        "tests/test_sample.py::test_pass": Outcome.PASSED,
        "tests/test_sample.py::test_fail": Outcome.FAILED,
        "tests/test_sample.py::test_error": Outcome.ERROR,
        "tests/test_sample.py::test_skip": Outcome.SKIPPED,
        "tests/test_sample.py::TestGroup::test_in_class": Outcome.PASSED,
    }
    assert result.count(Outcome.PASSED) == 2
    # pytest must not have written caches or bytecode into the user's repo.
    assert not (repo / ".pytest_cache").exists()
    assert not list(repo.rglob("__pycache__"))
    assert_no_secrets(repr(result))


def test_passing_run(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, ["tests/test_sample.py::test_pass"], python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.exit_code == 0
    assert [(t.node_id, t.outcome) for t in result.tests] == [
        ("tests/test_sample.py::test_pass", Outcome.PASSED)
    ]


def test_failing_test_has_message_and_traceback(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, ["tests/test_sample.py::test_fail"], python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED
    assert result.exit_code == 1
    (failed,) = result.tests
    assert failed.outcome is Outcome.FAILED
    assert "math is broken" in failed.message
    assert "test_sample.py" in failed.traceback
    assert "assert" in failed.traceback


def test_error_in_fixture(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, ["tests/test_sample.py::test_error"], python=PY, timeout_s=120)
    (err,) = result.tests
    assert err.outcome is Outcome.ERROR
    assert "fixture exploded" in err.traceback


def test_skipped_has_reason(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, ["tests/test_sample.py::test_skip"], python=PY, timeout_s=120)
    (skipped,) = result.tests
    assert skipped.outcome is Outcome.SKIPPED
    assert "not today" in skipped.message


def test_parametrized_ids_with_shell_characters_are_accepted_and_run(
    make_repo: MakeRepo,
) -> None:
    repo = make_repo(
        {
            "tests/test_params.py": """
                import pytest

                @pytest.mark.parametrize(
                    "value",
                    ["a|b", "$10", "x;y", "two words", "[br]", "$(echo hi)", "`tick`&"],
                    ids=lambda v: v,
                )
                def test_value(value):
                    assert value
            """,
        }
    )
    ids = [
        "tests/test_params.py::test_value[a|b]",
        "tests/test_params.py::test_value[$10]",
        "tests/test_params.py::test_value[x;y]",
        "tests/test_params.py::test_value[two words]",
        "tests/test_params.py::test_value[$(echo hi)]",
        "tests/test_params.py::test_value[`tick`&]",
    ]
    result = run_tests(repo, ids, python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason + result.stdout
    assert {t.node_id: t.outcome for t in result.tests} == dict.fromkeys(ids, Outcome.PASSED)


def test_timeout_kills_the_whole_tree(make_repo: MakeRepo, tmp_path: Path) -> None:
    pid_file = tmp_path / "pids.txt"
    repo = make_repo(
        {
            "tests/test_slow.py": f"""
                import os, subprocess, sys, time

                def test_hangs():
                    child = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(600)"]
                    )
                    with open({str(pid_file)!r}, "w") as fh:
                        fh.write(f"{{os.getpid()}} {{child.pid}}")
                    time.sleep(600)
            """,
        }
    )
    result = run_tests(repo, ["tests/test_slow.py::test_hangs"], python=PY, timeout_s=8)

    assert result.status is RunStatus.TIMED_OUT
    assert "8s" in result.reason and "killed" in result.reason
    assert result.exit_code is None
    assert result.tests == ()
    pytest_pid, grandchild_pid = map(int, pid_file.read_text().split())
    assert wait_dead(pytest_pid), "pytest process still running after timeout"
    assert wait_dead(grandchild_pid), "grandchild process still running after timeout"


def test_stray_background_process_is_killed_after_normal_exit(
    make_repo: MakeRepo, tmp_path: Path
) -> None:
    pid_file = tmp_path / "pid.txt"
    repo = make_repo(
        {
            "tests/test_bg.py": f"""
                import subprocess, sys

                def test_leaves_child():
                    child = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(600)"]
                    )
                    with open({str(pid_file)!r}, "w") as fh:
                        fh.write(str(child.pid))
            """,
        }
    )
    result = run_tests(repo, [], python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED
    pid = int(pid_file.read_text())
    assert wait_dead(pid)
    assert not pid_alive(pid)


def test_no_tests_collected(make_repo: MakeRepo) -> None:
    repo = make_repo({"src/app.py": "X = 1\n"})
    result = run_tests(repo, [], python=PY, timeout_s=120)
    assert result.status is RunStatus.NO_TESTS
    assert result.exit_code == 5


def test_usage_error_is_unknown_not_a_failure(make_repo: MakeRepo) -> None:
    repo = make_repo({"conftest.py": "import module_that_does_not_exist\n", "test_a.py": ""})
    result = run_tests(repo, [], python=PY, timeout_s=120)
    assert result.status is RunStatus.UNKNOWN
    assert "exit 4" in result.reason


def test_output_is_capped(make_repo: MakeRepo) -> None:
    repo = make_repo(
        {
            "tests/test_loud.py": """
                import sys

                def test_loud():
                    sys.stdout.write("x" * 3_000_000)
                    sys.stderr.write("y" * 3_000_000)
                    assert False  # pytest prints captured output for failures
            """,
        }
    )
    cap = 64 * 1024
    result = run_tests(repo, [], python=PY, timeout_s=120, limits=Limits(output_bytes=cap))
    assert result.status is RunStatus.COMPLETED
    assert result.output_truncated
    assert len(result.stdout.encode()) <= cap
    assert len(result.stderr.encode()) <= cap


def test_long_failure_message_is_capped(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_big.py": "def test_big():\n    assert False, 'z' * 100_000\n"})
    result = run_tests(
        repo, [], python=PY, timeout_s=120, limits=Limits(message_chars=500, traceback_chars=1000)
    )
    (failed,) = result.tests
    assert len(failed.message) < 600
    assert len(failed.traceback) < 1100
    assert "truncated" in failed.traceback


def test_temp_dir_is_removed(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    temp_root = tmp_path / "tmp-root"
    temp_root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp_root))
    repo = make_repo(SAMPLE)
    run_tests(repo, ["tests/test_sample.py::test_pass"], python=PY, timeout_s=120)
    assert list(temp_root.iterdir()) == []


def test_temp_dir_is_removed_after_timeout(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    temp_root = tmp_path / "tmp-root"
    temp_root.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp_root))
    repo = make_repo({"tests/test_s.py": "import time\ndef test_s():\n    time.sleep(600)\n"})
    result = run_tests(repo, [], python=PY, timeout_s=5)
    assert result.status is RunStatus.TIMED_OUT
    assert list(temp_root.iterdir()) == []
