"""Re-running failures with real tiny pytest projects (no mocks of pytest).

State that decides whether a test passes (counters, PID and argv logs) lives in tmp_path,
outside the repo, so the repo is never written to.
"""

from __future__ import annotations

import json
import sys
import textwrap
from itertools import count
from pathlib import Path

import pytest
from conftest import MakeRepo, wait_dead

from verdictwise import (
    AttemptOutcome,
    Classification,
    Outcome,
    RetryStatus,
    RunResult,
    RunStatus,
    TestResult,
    rerun_failures,
    run_tests,
)
from verdictwise import retry as retry_mod
from verdictwise.retry import ALONE_NOTE, BUDGET_NOTE, GROUP_NOTE, default_budget

PY = sys.executable


def counter(path: Path) -> str:
    """Source for bump(): returns how many times it was called before (0 on the first call)."""
    return textwrap.dedent(
        f"""\
        from pathlib import Path as _Path

        def bump():
            c = _Path({str(path)!r})
            n = int(c.read_text()) if c.exists() else 0
            c.write_text(str(n + 1))
            return n

        """
    )


def argv_logger(log: Path) -> str:
    """A conftest.py that appends each pytest process's command line to ``log``."""
    return textwrap.dedent(
        f"""\
        import json

        def pytest_configure(config):
            with open({str(log)!r}, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(list(config.invocation_params.args)) + "\\n")
        """
    )


def logged_runs(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def node_ids_of(argv: list[str]) -> list[str]:
    return argv[argv.index("--") + 1 :]


def snapshot(repo: Path) -> dict[str, bytes]:
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def first(repo: Path) -> RunResult:
    # The import check is covered by the runner tests; skipping it saves a process per test.
    result = run_tests(repo, None, python=PY, timeout_s=120, check_pytest=False)
    assert result.status is RunStatus.COMPLETED, result.reason + result.stdout
    return result


ALWAYS_FAILS = "def test_always():\n    assert 1 == 2, 'still broken'\n"


def test_all_passed_nothing_rerun(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_ok.py": "def test_ok():\n    pass\n"})
    result = rerun_failures(repo, first(repo), budget_s=30)
    assert result.status is RetryStatus.OK
    assert result.tests == ()
    assert result.processes == 0


def test_consistent_failure_fails_all_four_times(make_repo: MakeRepo) -> None:
    repo = make_repo(
        {"tests/test_bad.py": ALWAYS_FAILS, "tests/test_ok.py": "def test_ok():\n    pass\n"}
    )
    result = rerun_failures(repo, first(repo), budget_s=60)
    (t,) = result.tests
    assert t.node_id == "tests/test_bad.py::test_always"
    assert t.classification is Classification.CONSISTENT
    assert [a.outcome for a in t.attempts] == [AttemptOutcome.FAILED] * 4
    assert [a.run for a in t.attempts] == [0, 1, 2, 3]
    assert all("still broken" in a.message for a in t.attempts)
    assert all("\n" not in a.message for a in t.attempts)
    assert [a.tests_in_process for a in t.reruns] == [1, 1, 1]
    assert result.processes == 3
    assert t.notes == ()
    assert result.rerun_time_s > 0


def test_flaky_stops_after_the_pass(make_repo: MakeRepo, tmp_path: Path) -> None:
    calls = tmp_path / "flaky-calls"
    repo = make_repo(
        {
            # Fails in the first run and re-run 1, passes in re-run 2.
            "tests/test_flaky.py": counter(calls) + "def test_flaky():\n    assert bump() >= 2\n",
            "tests/test_ok.py": "def test_ok():\n    pass\n",
        }
    )
    result = rerun_failures(repo, first(repo), budget_s=60)
    (flaky,) = result.tests
    assert flaky.node_id == "tests/test_flaky.py::test_flaky"
    assert flaky.classification is Classification.FLAKY
    assert [a.outcome for a in flaky.attempts] == [
        AttemptOutcome.FAILED,
        AttemptOutcome.FAILED,
        AttemptOutcome.PASSED,
    ]
    assert flaky.notes == (ALONE_NOTE,)
    assert calls.read_text() == "3"  # not run again in re-run 3
    assert result.processes == 2


ORDER = """
    import os

    def test_a_pollutes():
        os.environ["VW_TEST_POLLUTED"] = "1"

    def test_b_victim():
        assert "VW_TEST_POLLUTED" not in os.environ

    {extra}
"""


def test_order_dependent_passes_alone(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_order.py": ORDER.format(extra="")})
    run1 = first(repo)
    assert run1.count(Outcome.FAILED) == 1
    result = rerun_failures(repo, run1, budget_s=60)
    (t,) = result.tests
    assert t.node_id == "tests/test_order.py::test_b_victim"
    assert t.classification is Classification.FLAKY
    assert t.notes == (ALONE_NOTE,)
    assert result.processes == 1


def test_order_dependent_group_rerun_note(make_repo: MakeRepo) -> None:
    extra = 'def test_c_victim():\n        assert "VW_TEST_POLLUTED" not in os.environ\n'
    repo = make_repo({"tests/test_order.py": ORDER.format(extra=extra)})
    result = rerun_failures(repo, first(repo), budget_s=60)
    assert [t.classification for t in result.tests] == [Classification.FLAKY] * 2
    assert all(t.notes == (GROUP_NOTE,) for t in result.tests)
    assert all(t.attempts[1].tests_in_process == 2 for t in result.tests)
    assert result.processes == 1


def test_collection_error_is_rerun_once(make_repo: MakeRepo, tmp_path: Path) -> None:
    log = tmp_path / "argv.log"
    repo = make_repo(
        {
            "conftest.py": argv_logger(log),
            "tests/test_broken.py": "import module_that_does_not_exist\n",
            "tests/test_bad.py": ALWAYS_FAILS,
        }
    )
    result = rerun_failures(repo, first(repo), budget_s=60, max_reruns=2)
    by_id = {t.node_id: t for t in result.tests}
    broken = by_id["tests/test_broken.py"]
    assert broken.collection_error
    assert broken.classification is Classification.CONSISTENT
    assert [a.outcome for a in broken.attempts] == [AttemptOutcome.ERROR] * 2
    assert by_id["tests/test_bad.py::test_always"].classification is Classification.CONSISTENT
    reruns = [node_ids_of(a) for a in logged_runs(log)[1:]]
    assert reruns == [
        ["tests/test_broken.py", "tests/test_bad.py::test_always"],
        ["tests/test_bad.py::test_always"],
    ]


def _imports_second_time(calls: Path, body: str) -> str:
    return (
        counter(calls) + "if bump() == 0:\n    raise ImportError('first import fails')\n\n" + body
    )


def test_collection_error_that_imports_and_passes_is_flaky(
    make_repo: MakeRepo, tmp_path: Path
) -> None:
    body = "def test_one():\n    pass\n\ndef test_two():\n    pass\n"
    repo = make_repo({"tests/test_mod.py": _imports_second_time(tmp_path / "calls", body)})
    result = rerun_failures(repo, first(repo), budget_s=60)
    (t,) = result.tests
    assert t.node_id == "tests/test_mod.py" and t.collection_error
    assert t.classification is Classification.FLAKY
    (note,) = t.notes
    assert "all 2 tests in it passed" in note
    assert "tests/test_mod.py::test_one" in note and "tests/test_mod.py::test_two" in note
    assert result.processes == 1


def test_collection_error_that_imports_but_a_test_fails_is_undecided(
    make_repo: MakeRepo, tmp_path: Path
) -> None:
    body = "def test_one():\n    pass\n\ndef test_two():\n    assert False\n"
    repo = make_repo({"tests/test_mod.py": _imports_second_time(tmp_path / "calls", body)})
    result = rerun_failures(repo, first(repo), budget_s=60)
    (t,) = result.tests
    assert t.classification is Classification.UNDECIDED
    assert t.notes == ("imported on re-run but 1 tests failed: tests/test_mod.py::test_two",)
    assert t.attempts[1].outcome is AttemptOutcome.FAILED
    assert result.processes == 1  # no further re-runs


def test_more_than_50_failures_are_not_rerun(make_repo: MakeRepo) -> None:
    repo = make_repo(
        {
            "tests/test_many.py": """
                import pytest

                @pytest.mark.parametrize("i", range(51))
                def test_many(i):
                    assert False
            """,
        }
    )
    result = rerun_failures(repo, first(repo), budget_s=60)
    assert result.processes == 0
    assert len(result.tests) == 51
    assert all(t.classification is Classification.CONSISTENT for t in result.tests)
    assert all(t.notes == ("too many failures to re-run (51)",) for t in result.tests)
    assert all(len(t.attempts) == 1 for t in result.tests)


@pytest.mark.parametrize(
    "status", [RunStatus.TIMED_OUT, RunStatus.UNKNOWN], ids=["timed_out", "unknown"]
)
def test_first_run_without_results_is_unknown(make_repo: MakeRepo, status: RunStatus) -> None:
    repo = make_repo({"tests/test_ok.py": "def test_ok():\n    pass\n"})
    run1 = RunResult(status, reason="pytest did not finish within 5s")
    result = rerun_failures(repo, run1, python=PY, budget_s=30)
    assert result.status is RetryStatus.UNKNOWN
    assert status.value in result.reason and "did not finish" in result.reason
    assert result.processes == 0


def test_first_run_usage_error_is_unknown(make_repo: MakeRepo) -> None:
    repo = make_repo({"conftest.py": "import module_that_does_not_exist\n", "test_a.py": ""})
    run1 = run_tests(repo, None, python=PY, timeout_s=120)
    assert run1.exit_code == 4
    result = rerun_failures(repo, run1, budget_s=30)
    assert result.status is RetryStatus.UNKNOWN
    assert "exit 4" in result.reason
    assert result.processes == 0


def test_no_tests_first_run_is_ok(make_repo: MakeRepo) -> None:
    repo = make_repo({"src/app.py": "X = 1\n"})
    result = rerun_failures(repo, RunResult(RunStatus.NO_TESTS), python=PY, budget_s=30)
    assert result.status is RetryStatus.OK
    assert result.tests == ()


def test_rerun_timeout_is_budget_reached(make_repo: MakeRepo, tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    pids = tmp_path / "pids"
    body = textwrap.dedent(
        f"""\
        import os, subprocess, sys, time

        def test_slow_on_rerun():
            if bump() == 0:
                assert False, "fast failure in the first run"
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
            with open({str(pids)!r}, "a") as fh:
                fh.write(f"{{os.getpid()}} {{child.pid}} ")
            time.sleep(600)
        """
    )
    repo = make_repo({"tests/test_slow.py": counter(calls) + body})
    result = rerun_failures(repo, first(repo), budget_s=2)
    (t,) = result.tests
    assert t.classification is Classification.UNDECIDED
    assert t.notes == (BUDGET_NOTE,)
    assert t.attempts[1].outcome is AttemptOutcome.TIMED_OUT
    assert result.processes == 1
    assert result.rerun_time_s < 30
    if pids.exists():  # pytest may not have reached the test within 2 s on a slow machine
        for pid in map(int, pids.read_text().split()):
            assert wait_dead(pid)


def test_budget_used_up_before_later_reruns(
    make_repo: MakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(
        {
            "tests/test_a.py": ALWAYS_FAILS,
            "tests/test_b.py": ALWAYS_FAILS,
        }
    )
    run1 = first(repo)
    ticks = count()
    # Clock calls: start, before re-run 1, then the budget is gone before re-run 2.
    monkeypatch.setattr(retry_mod, "_now", lambda: 0.0 if next(ticks) < 2 else 1_000.0)
    result = rerun_failures(repo, run1, budget_s=60)
    assert result.processes == 1
    for t in result.tests:
        assert t.classification is Classification.UNDECIDED
        assert t.notes == (BUDGET_NOTE,)
        assert [a.outcome for a in t.attempts] == [AttemptOutcome.FAILED] * 2


def test_skipped_in_rerun_is_undecided(make_repo: MakeRepo, tmp_path: Path) -> None:
    body = textwrap.dedent(
        """\
        import pytest

        def test_then_skips():
            if bump() == 0:
                assert False
            pytest.skip("environment changed")
        """
    )
    repo = make_repo({"tests/test_s.py": counter(tmp_path / "calls") + body})
    result = rerun_failures(repo, first(repo), budget_s=60)
    (t,) = result.tests
    assert t.classification is Classification.UNDECIDED
    assert [a.outcome for a in t.attempts] == [AttemptOutcome.FAILED, AttemptOutcome.SKIPPED]
    assert t.notes == ("skipped in re-run 1; a skip is not a pass",)
    assert result.processes == 1


PARAMS = ["a|b", "$(echo hi) x", "ok"]


def test_reruns_use_exactly_the_failing_node_ids(make_repo: MakeRepo, tmp_path: Path) -> None:
    log = tmp_path / "argv.log"
    repo = make_repo(
        {
            "conftest.py": argv_logger(log),
            "tests/test_params.py": f"""
                import pytest

                @pytest.mark.parametrize("v", {PARAMS!r}, ids=lambda v: v)
                def test_p(v):
                    assert v == "ok"
            """,
            "tests/test_other.py": "def test_ok():\n    pass\n",
        }
    )
    run1 = first(repo)
    failing = [f"tests/test_params.py::test_p[{p}]" for p in PARAMS if p != "ok"]
    result = rerun_failures(repo, run1, budget_s=60, max_reruns=2)
    assert [t.node_id for t in result.tests] == failing
    assert all(t.classification is Classification.CONSISTENT for t in result.tests)

    runs = logged_runs(log)
    assert node_ids_of(runs[0]) == []  # the first run: full suite
    assert node_ids_of(runs[1]) == failing  # re-run 1 together
    assert [node_ids_of(r) for r in runs[2:]] == [[i] for i in failing]  # re-run 2: alone
    assert result.processes == 3

    def options(argv: list[str]) -> list[str]:
        opts = argv[: argv.index("--")]
        return [o for o in opts if not o.startswith("--junitxml=")]

    assert all(options(r) == options(runs[0]) for r in runs[1:])  # same pytest arguments


def test_alone_limit_runs_later_reruns_together(make_repo: MakeRepo, tmp_path: Path) -> None:
    log = tmp_path / "argv.log"
    repo = make_repo(
        {
            "conftest.py": argv_logger(log),
            "tests/test_a.py": ALWAYS_FAILS,
            "tests/test_b.py": ALWAYS_FAILS,
            "tests/test_c.py": ALWAYS_FAILS,
        }
    )
    result = rerun_failures(repo, first(repo), budget_s=60, alone_limit=2, max_reruns=2)
    assert result.processes == 2
    assert all(a.tests_in_process == 3 for t in result.tests for a in t.reruns)
    assert [len(node_ids_of(r)) for r in logged_runs(log)[1:]] == [3, 3]


def test_no_process_left_and_nothing_written(make_repo: MakeRepo, tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    repo = make_repo(
        {
            "tests/test_spawns.py": f"""
                import subprocess, sys

                def test_spawns_then_fails():
                    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
                    with open({str(pids)!r}, "a") as fh:
                        fh.write(f"{{child.pid}} ")
                    assert False
            """,
        }
    )
    before = snapshot(repo)
    result = rerun_failures(repo, first(repo), budget_s=60, max_reruns=1)
    assert result.tests[0].classification is Classification.CONSISTENT
    spawned = [int(p) for p in pids.read_text().split()]
    assert len(spawned) == 2  # first run + 1 re-run
    assert all(wait_dead(pid) for pid in spawned)
    assert snapshot(repo) == before


def test_unsafe_recorded_node_id_is_undecided_and_not_run(make_repo: MakeRepo) -> None:
    repo = make_repo({"tests/test_ok.py": "def test_ok():\n    pass\n"})
    run1 = RunResult(
        RunStatus.COMPLETED,
        tests=(TestResult("--collect-only", Outcome.FAILED, message="boom"),),
    )
    result = rerun_failures(repo, run1, python=PY, budget_s=30)
    (t,) = result.tests
    assert t.classification is Classification.UNDECIDED
    assert t.notes[0].startswith("node ID cannot be passed to pytest safely")
    assert result.processes == 0


def test_bad_arguments(make_repo: MakeRepo) -> None:
    repo = make_repo({})
    run1 = RunResult(RunStatus.NO_TESTS)
    with pytest.raises(ValueError, match="max_reruns"):
        rerun_failures(repo, run1, max_reruns=0)
    with pytest.raises(ValueError, match="budget_s"):
        rerun_failures(repo, run1, budget_s=0)


@pytest.mark.parametrize(("duration", "budget"), [(0.0, 60.0), (45.0, 90.0), (1_000.0, 600.0)])
def test_default_budget(duration: float, budget: float) -> None:
    assert default_budget(RunResult(RunStatus.COMPLETED, duration_s=duration)) == budget
