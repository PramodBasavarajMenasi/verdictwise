"""The verdict: decision rules, the JSON shape, the size cap and the safety of every string."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from conftest import MakeRepo

from verdictwise import rerun_failures, run_tests
from verdictwise.basecheck import NOT_CHECKED, BaseCheck, SiftwiseAnswer, not_checked
from verdictwise.changes import ChangedFile, ChangeSet, ChangeStatus, FileStatus
from verdictwise.junit import Outcome, TestResult
from verdictwise.leakcheck import assert_no_secrets
from verdictwise.pyenv import PythonChoice
from verdictwise.retry import (
    Attempt,
    AttemptOutcome,
    Classification,
    RetryResult,
    RetryStatus,
    TestRetry,
)
from verdictwise.runner import RunResult, RunStatus
from verdictwise.select import Selection, SiftwiseInfo
from verdictwise.verdict import NO_TESTS_AFFECTED, Verdict, VerdictKind, build_verdict

PY = sys.executable
F = AttemptOutcome.FAILED
P = AttemptOutcome.PASSED
KEYS = [
    "schema_version", "verdict", "summary", "reason", "tests", "failures", "flaky",
    "pre_existing", "undecided", "base_check", "python", "duration_s", "omitted", "notes",
]  # fmt: skip


# ---- builders ----------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


def changes(repo: Path, *paths: str) -> ChangeSet:
    files = tuple(ChangedFile(p, FileStatus.MODIFIED) for p in (paths or ("src/app.py",)))
    return ChangeSet(ChangeStatus.OK, repo_root=str(repo), files=files)


INFO = SiftwiseInfo("selective", "selected from history", 3, 340, 1000.0, 100.0)


def selected(*node_ids: str) -> Selection:
    reason = f"siftwise selected {len(node_ids)} test file(s): selected from history"
    return Selection("selected", reason, node_ids=node_ids, siftwise_info=INFO)


def passed(node_id: str) -> TestResult:
    return TestResult(node_id, Outcome.PASSED, duration_s=0.01)


def failed(
    node_id: str, message: str = "AssertionError: expected 90.0, got 100.0", **kw: Any
) -> TestResult:
    traceback = kw.pop("traceback", f"def test():\n>       assert total == 90.0\nE       {message}")
    return TestResult(node_id, kw.pop("outcome", Outcome.FAILED), message, traceback, 0.02, **kw)


def run(repo: Path, *tests: TestResult, **kw: Any) -> RunResult:
    choice = PythonChoice(repo / ".venv" / "bin" / "python", ".venv", "found .venv/ in the repo")
    return RunResult(
        kw.pop("status", RunStatus.COMPLETED),
        tests=tests,
        python=choice,
        pytest_version="8.3.4",
        duration_s=1.234,
        **kw,
    )


def retried(
    node_id: str, kind: Classification, outcomes: list[AttemptOutcome], *notes: str, **kw: Any
) -> TestRetry:
    attempts = tuple(Attempt(i, o) for i, o in enumerate(outcomes))
    return TestRetry(node_id, kind, attempts, notes, **kw)


def consistent(node_id: str, **kw: Any) -> TestRetry:
    return retried(node_id, Classification.CONSISTENT, [F, F, F, F], **kw)


def flaky(node_id: str) -> TestRetry:
    return retried(
        node_id,
        Classification.FLAKY,
        [F, P],
        "passed when run alone; may depend on other tests or order",
    )


def undecided(node_id: str, note: str = "time budget reached") -> TestRetry:
    return retried(node_id, Classification.UNDECIDED, [F, AttemptOutcome.TIMED_OUT], note)


def reruns(*tests: TestRetry) -> RetryResult:
    return RetryResult(RetryStatus.OK, tests=tests, rerun_time_s=2.5, processes=3)


def answer(node_id: str, **kw: Any) -> SiftwiseAnswer:
    fields: dict[str, Any] = {
        "verdict": "pre_existing", "confidence": "high", "reasons": ("failing on main",),
        "links": 0, "message_matches": True, "since_sha": "abc1234" + "0" * 33,
        "main_runs_failing": 3,
    }  # fmt: skip
    fields.update(kw)
    return SiftwiseAnswer(node_id, **fields)


def checked(*answers: SiftwiseAnswer) -> BaseCheck:
    pre = sum(1 for a in answers if a.pre_existing)
    return BaseCheck(
        True, f"checked against the base branch with siftwise: {pre} of {len(answers)}", answers
    )


def build(repo: Path, first: RunResult | None, retry: RetryResult | None, **kw: Any) -> Verdict:
    return build_verdict(
        kw.pop("changes", None) or changes(repo),
        kw.pop("selection", None) or selected("tests/test_a.py"),
        first,
        retry,
        env=kw.pop("env", {}),
        **kw,
    )


def as_json(v: Verdict, max_bytes: int = 8192) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(v.to_json(max_bytes))
    return data


PRE_NOTE = "failing on main since abc1234 (3 main runs); siftwise: pre_existing, confidence high"
A, B, C = "tests/test_a.py::test_one", "tests/test_b.py::test_two", "tests/test_c.py::test_three"


# ---- decision rules ------------------------------------------------------------------------


def test_pass(repo: Path) -> None:
    v = build(
        repo, run(repo, passed(A), passed(B), TestResult(C, Outcome.SKIPPED, "not today")), None
    )
    assert v.verdict is VerdictKind.PASS
    assert v.summary == "pass: 2 of 3 tests passed, 1 skipped"
    data = as_json(v)
    assert list(data) == KEYS
    assert data["tests"] == {
        "run": 3, "passed": 2, "failed": 0, "flaky": 0, "skipped": 1, "undecided": 0,
        "pre_existing": 0,
        "selection": {
            "mode": "selected",
            "reason": "siftwise selected 1 test file(s): selected from history",
            "files": 1,
            "siftwise": "3 of 340 known tests (0.9%)",
        },
    }  # fmt: skip
    assert data["base_check"] == NOT_CHECKED
    assert data["python"] == {
        "path": ".venv/bin/python", "why": "found .venv/ in the repo", "pytest": "8.3.4",
    }  # fmt: skip
    assert data["duration_s"] == {"run": 1.23, "reruns": 0.0}


def test_docs_only_change_with_no_tests_selected_is_a_pass_with_the_reason(repo: Path) -> None:
    info = SiftwiseInfo("selective", "no test is linked to docs/guide.md", 0, 340, 1000.0, 0.0)
    selection = Selection("selected", "siftwise selected 0 test file(s)", siftwise_info=info)
    v = build(repo, None, None, selection=selection, changes=changes(repo, "docs/guide.md"))
    assert v.verdict is VerdictKind.PASS
    assert v.tests.run == 0
    assert v.reason == f"{NO_TESTS_AFFECTED} (siftwise: no test is linked to docs/guide.md)"
    assert v.summary.startswith(f"pass: {NO_TESTS_AFFECTED}")


def test_no_changes_is_a_pass_with_no_tests(repo: Path) -> None:
    empty = ChangeSet(ChangeStatus.OK, repo_root=str(repo))
    v = build(
        repo,
        None,
        None,
        changes=empty,
        selection=Selection("selected", "no changes against the base"),
    )
    assert v.verdict is VerdictKind.PASS
    assert v.reason == "no changes against the base branch"


def test_selected_tests_not_run_is_unknown(repo: Path) -> None:
    v = build(repo, None, None)
    assert v.verdict is VerdictKind.UNKNOWN
    assert v.reason == "the selected tests were not run"


def test_regression(repo: Path) -> None:
    v = build(repo, run(repo, passed(B), failed(A)), reruns(consistent(A)))
    assert v.verdict is VerdictKind.REGRESSION
    data = as_json(v)
    assert data["summary"] == (
        "regression: 1 test fails on every run (failed 4 of 4); first: tests/test_a.py::test_one: "
        "AssertionError: expected 90.0, got 100.0"
    )
    assert len(data["summary"]) < 200
    assert data["failures"] == [
        {
            "node_id": A,
            "kind": "failed",
            "message": "AssertionError: expected 90.0, got 100.0",
            "traceback": (
                "def test():\n>       assert total == 90.0\n"
                "E       AssertionError: expected 90.0, got 100.0"
            ),
            "attempts": "failed 4 of 4",
            "cause": None,
        }
    ]
    assert data["tests"]["failed"] == 1 and data["tests"]["passed"] == 1
    assert data["duration_s"] == {"run": 1.23, "reruns": 2.5}


def test_regression_and_flaky_together(repo: Path) -> None:
    v = build(repo, run(repo, failed(A), failed(B)), reruns(consistent(A), flaky(B)))
    assert v.verdict is VerdictKind.REGRESSION
    assert "1 flaky" in v.summary
    data = as_json(v)
    assert [f["node_id"] for f in data["failures"]] == [A]
    assert data["flaky"] == [
        {
            "node_id": B,
            "attempts": ["failed", "passed"],
            "notes": ["passed when run alone; may depend on other tests or order"],
        }
    ]


def test_flaky(repo: Path) -> None:
    v = build(repo, run(repo, passed(A), failed(B)), reruns(flaky(B)))
    assert v.verdict is VerdictKind.FLAKY
    assert v.summary == "flaky: 1 test failed, then passed on a re-run; no consistent failures"
    assert as_json(v)["tests"]["flaky"] == 1


def test_undecided_only_is_unknown(repo: Path) -> None:
    v = build(repo, run(repo, failed(A)), reruns(undecided(A)))
    assert v.verdict is VerdictKind.UNKNOWN
    assert v.reason == f"1 test undecided by the re-runs ({A}: time budget reached)"
    assert as_json(v)["undecided"] == [{"node_id": A, "note": "time budget reached"}]


def test_undecided_with_a_flaky_test_is_unknown(repo: Path) -> None:
    v = build(repo, run(repo, failed(A), failed(B)), reruns(undecided(A), flaky(B)))
    assert v.verdict is VerdictKind.UNKNOWN
    assert v.summary == "unknown: 1 test undecided (time budget reached); 1 flaky"
    assert v.tests.flaky == 1 and v.tests.undecided == 1


def test_undecided_with_a_consistent_failure_is_a_regression(repo: Path) -> None:
    v = build(repo, run(repo, failed(A), failed(B)), reruns(consistent(A), undecided(B)))
    assert v.verdict is VerdictKind.REGRESSION
    assert "1 undecided" in v.summary


def test_collection_error_is_a_regression(repo: Path) -> None:
    broken = failed(
        "tests/test_x.py", "collection failure", outcome=Outcome.ERROR, collection_error=True
    )
    retry = reruns(
        retried(
            "tests/test_x.py",
            Classification.CONSISTENT,
            [AttemptOutcome.ERROR] * 2,
            collection_error=True,
        )
    )
    v = build(repo, run(repo, passed(A), broken), retry)
    assert v.verdict is VerdictKind.REGRESSION
    assert "1 file fails to import" in v.summary
    (f,) = as_json(v)["failures"]
    assert f["kind"] == "collection_error" and f["attempts"] == "failed 2 of 2"


def test_flaky_collection_error_is_never_a_pass(repo: Path) -> None:
    broken = failed(
        "tests/test_x.py", "collection failure", outcome=Outcome.ERROR, collection_error=True
    )
    retry = reruns(
        retried(
            "tests/test_x.py",
            Classification.FLAKY,
            [AttemptOutcome.ERROR, P],
            "imported on re-run 1",
            collection_error=True,
        )
    )
    v = build(repo, run(repo, passed(A), broken), retry)
    assert v.verdict is VerdictKind.FLAKY


def test_error_kind(repo: Path) -> None:
    v = build(
        repo, run(repo, failed(A, "fixture exploded", outcome=Outcome.ERROR)), reruns(consistent(A))
    )
    assert as_json(v)["failures"][0]["kind"] == "error"


def test_too_many_failures_not_rerun_are_regressions_with_the_note(repo: Path) -> None:
    note = "too many failures to re-run (51)"
    v = build(repo, run(repo, failed(A)), reruns(retried(A, Classification.CONSISTENT, [F], note)))
    assert v.verdict is VerdictKind.REGRESSION
    assert as_json(v)["failures"][0]["attempts"] == f"failed 1 of 1 (not re-run: {note})"


# ---- base branch ---------------------------------------------------------------------------


def test_all_failures_pre_existing_is_a_pass(repo: Path) -> None:
    first = run(repo, passed(C), failed(A), failed(B))
    v = build(
        repo, first, reruns(consistent(A), consistent(B)), base_check=checked(answer(A), answer(B))
    )
    assert v.verdict is VerdictKind.PASS
    assert v.summary == "pass: 1 of 3 tests passed; 2 failures also fail on main"
    assert v.reason == "every consistent failure already fails on main"
    data = as_json(v)
    assert data["failures"] == []
    assert data["pre_existing"] == [
        {
            "node_id": A,
            "note": PRE_NOTE,
        },
        {
            "node_id": B,
            "note": PRE_NOTE,
        },
    ]
    assert data["tests"]["pre_existing"] == 2 and data["tests"]["failed"] == 0


def test_some_pre_existing_is_a_regression_for_the_rest(repo: Path) -> None:
    base = checked(answer(A), answer(B, links=1, confidence="medium"))
    v = build(
        repo, run(repo, failed(A), failed(B)), reruns(consistent(A), consistent(B)), base_check=base
    )
    assert v.verdict is VerdictKind.REGRESSION
    data = as_json(v)
    assert [f["node_id"] for f in data["failures"]] == [B]
    assert [p["node_id"] for p in data["pre_existing"]] == [A]
    assert any(
        n.startswith(f"{B}: siftwise: pre_existing, confidence medium") for n in data["notes"]
    )


def test_pre_existing_collection_error_is_unknown(repo: Path) -> None:
    broken = failed(
        "tests/test_x.py", "collection failure", outcome=Outcome.ERROR, collection_error=True
    )
    retry = reruns(
        retried(
            "tests/test_x.py",
            Classification.CONSISTENT,
            [AttemptOutcome.ERROR] * 2,
            collection_error=True,
        )
    )
    v = build(
        repo, run(repo, passed(A), broken), retry, base_check=checked(answer("tests/test_x.py"))
    )
    assert v.verdict is VerdictKind.UNKNOWN
    assert v.reason == "tests/test_x.py fails to import, also on main; its tests did not run"


def test_base_check_not_reachable_says_not_checked(repo: Path) -> None:
    base = not_checked("siftwise unreachable: timeout")
    v = build(repo, run(repo, failed(A)), reruns(consistent(A)), base_check=base)
    assert v.verdict is VerdictKind.REGRESSION
    assert as_json(v)["base_check"] == f"{NOT_CHECKED} (siftwise unreachable: timeout)"


# ---- unknown -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        (
            {
                "status": RunStatus.TIMED_OUT,
                "reason": "pytest did not finish within 600s; its whole process tree was killed",
            },
            "did not finish",
        ),
        (
            {
                "status": RunStatus.UNKNOWN,
                "reason": "pytest was interrupted (exit 2), results are partial: stop",
            },
            "interrupted",
        ),
        (
            {
                "status": RunStatus.UNKNOWN,
                "reason": "pytest stopped with an usage error (exit 4): x",
            },
            "exit 4",
        ),
        (
            {
                "status": RunStatus.UNKNOWN,
                "reason": "pytest stopped with an internal error (exit 3): x",
            },
            "exit 3",
        ),
        ({"status": RunStatus.NO_TESTS, "full_suite": True}, "no tests in the full suite (exit 5)"),
        (
            {"status": RunStatus.NO_TESTS, "full_suite": False},
            "none of the selected tests (exit 5)",
        ),
    ],
)
def test_run_problems_are_unknown(repo: Path, first: dict[str, Any], reason: str) -> None:
    v = build(repo, run(repo, **first), None)
    assert v.verdict is VerdictKind.UNKNOWN
    assert reason in v.reason and reason in v.summary


def test_retry_unknown_or_missing_or_mismatched_is_unknown(repo: Path) -> None:
    first = run(repo, failed(A))
    assert build(repo, first, None).reason == "1 test failed and were not re-run"
    bad = RetryResult(RetryStatus.UNKNOWN, reason="first run timed_out")
    assert build(repo, first, bad).reason == "re-runs gave no result: first run timed_out"
    other = reruns(consistent(B))
    assert build(repo, first, other).reason == "the re-run results do not match the run's failures"


def test_completed_run_with_no_results_is_unknown(repo: Path) -> None:
    v = build(repo, run(repo), None)
    assert v.verdict is VerdictKind.UNKNOWN


# ---- size cap ------------------------------------------------------------------------------


def _many(repo: Path, n: int) -> Verdict:
    ids = [f"tests/test_m.py::test_case_{i:03d}" for i in range(n)]
    long_tb = "\n".join(
        f"  frame {j}: some/long/path/module.py:{j} in function_{j}" for j in range(40)
    )
    first = run(
        repo, *(failed(i, f"AssertionError: case {i} " + "x" * 200, traceback=long_tb) for i in ids)
    )
    return build(repo, first, reruns(*(consistent(i) for i in ids)))


def test_size_cap_with_200_failures(repo: Path) -> None:
    v = _many(repo, 200)
    out = v.to_json()
    assert len(out.encode()) <= 8192
    data = json.loads(out)
    assert list(data) == KEYS
    assert data["verdict"] == "regression"
    assert data["tests"]["failed"] == 200  # counts are never cut
    shown = len(data["failures"])
    assert 0 < shown < 200
    assert data["omitted"] == {"failures": 200 - shown}
    assert f"and {200 - shown} more failures not shown" in data["notes"]
    assert all(f["traceback"] == "" for f in data["failures"])  # tracebacks went first


@pytest.mark.parametrize("cap", [1024, 2048, 4096, 20_000])
def test_size_cap_holds_for_other_limits(repo: Path, cap: int) -> None:
    out = _many(repo, 200).to_json(cap)
    assert len(out.encode()) <= cap
    json.loads(out)


def test_tracebacks_are_shortened_before_anything_else(repo: Path) -> None:
    v = _many(repo, 6)
    full = as_json(v, 100_000)
    assert full["failures"][0]["traceback"].count("\n") == 14  # the last 15 lines, plus a marker
    capped = as_json(v, 6000)
    assert len(capped["failures"]) == 6  # every failure still listed
    assert capped["failures"][0]["traceback"].count("\n") < 14
    assert capped["omitted"] == {}


def test_too_small_cap_is_an_error(repo: Path) -> None:
    with pytest.raises(ValueError, match="at least 1024"):
        _many(repo, 1).to_json(1000)


def test_to_json_is_deterministic(repo: Path) -> None:
    def make() -> str:
        return _many(repo, 30).to_json()

    first = make()
    assert first == make()
    assert first.encode() == make().encode()


# ---- safety of every string ---------------------------------------------------------------


def test_ansi_and_control_characters_are_stripped(repo: Path) -> None:
    message = "\x1b[31mAssertionError\x1b[0m: bad\x00\x07 value \u202eevil\u202c"
    v = build(repo, run(repo, failed(A, message)), reruns(consistent(A)))
    data = as_json(v)
    texts = [data["summary"], data["failures"][0]["message"], data["failures"][0]["traceback"]]
    for text in texts:
        assert (
            "\x1b" not in text
            and "\x00" not in text
            and "\x07" not in text
            and "\u202e" not in text
        )
    assert data["failures"][0]["message"] == "AssertionError: bad value evil"


def test_secret_in_traceback_and_notes_is_redacted(repo: Path) -> None:
    secret = "s3cr3t-value-123456"  # noqa: S105 - a test value
    tb = f"def test():\n    login(token='{secret}')\nE   AuthError: rejected {secret}"
    first = run(repo, failed(A, f"AuthError: rejected {secret}", traceback=tb))
    base = checked(
        answer(A, verdict="new_regression", reasons=(f"echo {secret}",), message_matches=None)
    )
    v = build(repo, first, reruns(consistent(A)), base_check=base, env={"MY_SERVICE_TOKEN": secret})
    out = v.to_json()
    assert secret not in out
    assert "[redacted]" in out
    assert_no_secrets(out, known_values=[secret])


# "<abs>/<name>" is what the scrubber leaves; on Linux "/tmp" becomes "<abs>/tmp", which still
# contains "/tmp" as text. Drop those tokens first, then look for the real path.
_ABS_TOKEN = re.compile(r"<abs>/[^\s\"\\:]+")


def assert_paths_absent(out: str, *paths: str | Path) -> None:
    rest = _ABS_TOKEN.sub("<abs>", out).lower()
    for path in map(str, paths):
        for form in (path, path.replace("\\", "/"), json.dumps(path)[1:-1]):
            assert form.lower() not in rest, form


def test_real_run_secret_and_paths_never_reach_the_verdict(
    make_repo: MakeRepo, tmp_path: Path
) -> None:
    secret = "sk-ant-" + "Z" * 30  # also matches leakcheck's key pattern
    repo = make_repo(
        {
            "tests/test_leak.py": """
                import os, tempfile

                def test_leak():
                    token = os.environ["ANTHROPIC_API_KEY"]
                    print("\\x1b[31mloud\\x1b[0m", __file__, tempfile.gettempdir())
                    assert False, f"token {token} at {__file__} in {tempfile.gettempdir()}"
            """,
        }
    )
    env = {**os.environ, "ANTHROPIC_API_KEY": secret}
    first = run_tests(repo, None, python=PY, timeout_s=120, env=env, check_pytest=False)
    retry = rerun_failures(repo, first, budget_s=60, max_reruns=1, env=env)
    v = build_verdict(changes(repo), selected("tests/test_leak.py"), first, retry, env=env)
    out = v.to_json()
    assert v.verdict is VerdictKind.REGRESSION
    assert_no_secrets(out, known_values=[secret])
    assert_paths_absent(out, tmp_path, tempfile.gettempdir(), PY, Path(PY).parent)
    data = json.loads(out)
    assert data["failures"][0]["node_id"] == "tests/test_leak.py::test_leak"
    assert "tests/test_leak.py" in data["failures"][0]["message"]
    # The temp dir and the interpreter are outside the repo: file name only.
    assert f"in <abs>/{Path(tempfile.gettempdir()).name}" in data["failures"][0]["message"]
    assert data["python"]["path"] == f"<abs>/{Path(PY).name}"
    for f in data["failures"]:  # no folder names from this machine, not even under home
        for text in (f["message"], f["traceback"]):
            assert "~/" not in text and "<tmp>" not in text and "Users" not in text
