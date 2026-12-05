from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import MakeRepo, wait_dead, write_repo

from verdictwise import Limits, Outcome, RunResult, RunStatus, TestResult, run_tests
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
    result = run_tests(repo, None, python=PY, timeout_s=120)

    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.selected == ()
    assert result.full_suite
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


@pytest.fixture(scope="module")
def outcome_run(tmp_path_factory: pytest.TempPathFactory) -> RunResult:
    """One run of the failing, error and skipped sample tests, shared by the checks below."""
    repo = write_repo(tmp_path_factory.mktemp("outcomes") / "repo", SAMPLE)
    ids = [f"tests/test_sample.py::{name}" for name in ("test_fail", "test_error", "test_skip")]
    return run_tests(repo, ids, python=PY, timeout_s=120)


def _one(result: RunResult, name: str) -> TestResult:
    (found,) = [t for t in result.tests if t.node_id == f"tests/test_sample.py::{name}"]
    return found


def test_failing_test_has_message_and_traceback(outcome_run: RunResult) -> None:
    assert outcome_run.status is RunStatus.COMPLETED
    assert outcome_run.exit_code == 1
    assert len(outcome_run.tests) == 3
    failed = _one(outcome_run, "test_fail")
    assert failed.outcome is Outcome.FAILED
    assert "math is broken" in failed.message
    assert "test_sample.py" in failed.traceback
    assert "assert" in failed.traceback


def test_error_in_fixture(outcome_run: RunResult) -> None:
    err = _one(outcome_run, "test_error")
    assert err.outcome is Outcome.ERROR
    assert "fixture exploded" in err.traceback


def test_skipped_has_reason(outcome_run: RunResult) -> None:
    skipped = _one(outcome_run, "test_skip")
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
    # The kill must land after the test has started its grandchild. On a loaded machine pytest
    # can take longer than the first limit just to start: then nothing was spawned yet, so the
    # run proves nothing and is repeated with a longer limit (never a weaker assertion).
    for limit in (4, 8, 16, 32):
        result = run_tests(repo, ["tests/test_slow.py::test_hangs"], python=PY, timeout_s=limit)
        assert result.status is RunStatus.TIMED_OUT
        assert f"{limit}s" in result.reason and "killed" in result.reason
        assert result.exit_code is None
        assert result.tests == ()
        if pid_file.exists() and len(pid_file.read_text().split()) == 2:
            break
    else:
        pytest.fail("pytest never reached the test within 32 s")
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
    result = run_tests(repo, None, python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED
    pid = int(pid_file.read_text())
    assert wait_dead(pid), "background process still running after the run"


def test_no_tests_collected(make_repo: MakeRepo) -> None:
    repo = make_repo({"src/app.py": "X = 1\n"})
    result = run_tests(repo, None, python=PY, timeout_s=120)
    assert result.status is RunStatus.NO_TESTS
    assert result.exit_code == 5


def test_usage_error_is_unknown_not_a_failure(make_repo: MakeRepo) -> None:
    repo = make_repo({"conftest.py": "import module_that_does_not_exist\n", "test_a.py": ""})
    result = run_tests(repo, None, python=PY, timeout_s=120)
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
    result = run_tests(repo, None, python=PY, timeout_s=120, limits=Limits(output_bytes=cap))
    assert result.status is RunStatus.COMPLETED
    assert result.output_truncated
    assert len(result.stdout.encode()) <= cap
    assert len(result.stderr.encode()) <= cap


def test_long_failure_message_is_capped(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_big.py": "def test_big():\n    assert False, 'z' * 100_000\n"})
    result = run_tests(
        repo, None, python=PY, timeout_s=120, limits=Limits(message_chars=500, traceback_chars=1000)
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
    result = run_tests(repo, None, python=PY, timeout_s=2)
    assert result.status is RunStatus.TIMED_OUT
    assert list(temp_root.iterdir()) == []


def test_empty_node_id_list_is_an_error(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    with pytest.raises(ValueError, match="pass None"):
        run_tests(repo, [], python=PY, timeout_s=60)


def test_string_instead_of_list_is_an_error(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    with pytest.raises(TypeError):
        run_tests(repo, "tests/test_sample.py", python=PY, timeout_s=60)


def test_full_suite_uses_pytest_config(make_repo: MakeRepo) -> None:
    """None runs pytest with no node IDs, so the project's testpaths decide what runs."""
    repo = make_repo(
        {
            "pytest.ini": "[pytest]\ntestpaths = checks\n",
            "checks/test_in_testpaths.py": "def test_a():\n    pass\n",
            "other/test_outside.py": "def test_b():\n    pass\n",
        }
    )
    result = run_tests(repo, None, python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.full_suite
    assert [t.node_id for t in result.tests] == ["checks/test_in_testpaths.py::test_a"]


def test_selected_run_is_not_full_suite(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    result = run_tests(repo, ["tests/test_sample.py::test_pass"], python=PY, timeout_s=120)
    assert not result.full_suite
    assert result.selected == ("tests/test_sample.py::test_pass",)


def test_collection_error_does_not_hide_other_files(make_repo: MakeRepo) -> None:
    repo = make_repo(
        {
            "tests/test_broken.py": "import module_that_does_not_exist\n\ndef test_a(): pass\n",
            "tests/test_ok.py": "def test_ok():\n    pass\n\ndef test_bad():\n    assert 0\n",
        }
    )
    result = run_tests(repo, None, python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    # --continue-on-collection-errors: exit 1 (not 2), and the healthy file still ran.
    assert result.exit_code == 1
    outcomes = {t.node_id: t.outcome for t in result.tests}
    assert outcomes == {
        "tests/test_broken.py": Outcome.ERROR,
        "tests/test_ok.py::test_ok": Outcome.PASSED,
        "tests/test_ok.py::test_bad": Outcome.FAILED,
    }
    assert result.collection_errors == ("tests/test_broken.py",)
    (broken,) = [t for t in result.tests if t.collection_error]
    assert "module_that_does_not_exist" in broken.traceback


def test_collection_error_alone_is_never_a_clean_run(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_broken.py": "raise RuntimeError('import time')\n"})
    result = run_tests(repo, ["tests/test_broken.py"], python=PY, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    assert result.exit_code == 1
    assert result.collection_errors == ("tests/test_broken.py",)


def test_interrupted_run_is_unknown(make_repo: MakeRepo) -> None:
    repo = make_repo(
        {
            "tests/test_x.py": """
                import pytest

                def test_a():
                    pass

                def test_b():
                    pytest.exit("stopping early")

                def test_c():
                    pass
            """,
        }
    )
    result = run_tests(repo, None, python=PY, timeout_s=120)
    assert result.exit_code == 2
    assert result.status is RunStatus.UNKNOWN
    assert "interrupted" in result.reason and "partial" in result.reason
    assert result.tests == ()


def test_duration_and_skipping_the_pytest_check(make_repo: MakeRepo) -> None:
    repo = make_repo(SAMPLE)
    ids = ["tests/test_sample.py::test_pass"]
    checked = run_tests(repo, ids, python=PY, timeout_s=120)
    unchecked = run_tests(repo, ids, python=PY, timeout_s=120, check_pytest=False)
    assert checked.pytest_version and unchecked.pytest_version == ""
    assert unchecked.status is RunStatus.COMPLETED
    assert [t.outcome for t in unchecked.tests] == [Outcome.PASSED]
    assert 0 < checked.duration_s < 120
