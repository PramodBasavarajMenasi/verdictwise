"""Re-run failed tests to tell consistent failures from flaky ones.

This collects facts only (what each re-run did); the verdict is made elsewhere.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from verdictwise.junit import Outcome, TestResult
from verdictwise.runner import Limits, RunResult, RunStatus, run_tests
from verdictwise.safety import UnsafeInputError, resolve_repo, validate_node_ids

MIN_BUDGET_S = 60.0
MAX_BUDGET_S = 600.0
_MESSAGE_CHARS = 200
_IDS_IN_NOTE = 20
_DEFAULT_LIMITS = Limits()
_now = time.monotonic  # module-level so a test can move the clock

BUDGET_NOTE = "time budget reached"
ALONE_NOTE = "passed when run alone; may depend on other tests or order"
GROUP_NOTE = (
    "passed when re-run without the tests that passed in the first run; "
    "may be random or depend on other tests"
)


class RetryStatus(StrEnum):
    OK = "ok"
    UNKNOWN = "unknown"  # nothing was re-run; see ``reason``


class Classification(StrEnum):
    CONSISTENT = "consistent"  # failed on every run
    FLAKY = "flaky"  # failed, then passed on a re-run
    UNDECIDED = "undecided"  # the re-runs could not tell; see the notes


class AttemptOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"
    NOT_REPORTED = "not_reported"  # the run finished but has no result for this test
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"  # the run gave no usable results (see the notes)


_FROM_OUTCOME = {
    Outcome.PASSED: AttemptOutcome.PASSED,
    Outcome.FAILED: AttemptOutcome.FAILED,
    Outcome.ERROR: AttemptOutcome.ERROR,
    Outcome.SKIPPED: AttemptOutcome.SKIPPED,
}
_FAILING = (AttemptOutcome.FAILED, AttemptOutcome.ERROR)


@dataclass(frozen=True)
class Attempt:
    run: int  # 0 is the first run, 1.. are re-runs
    outcome: AttemptOutcome
    duration_s: float = 0.0
    message: str = ""  # first line of the failure message
    tests_in_process: int = 0  # how many tests the pytest process ran (1 means alone)


@dataclass(frozen=True)
class TestRetry:
    __test__ = False  # not a pytest test class

    node_id: str
    classification: Classification
    attempts: tuple[Attempt, ...]
    notes: tuple[str, ...] = ()
    collection_error: bool = False  # node_id is a file that failed to import

    @property
    def reruns(self) -> tuple[Attempt, ...]:
        return tuple(a for a in self.attempts if a.run > 0)


@dataclass(frozen=True)
class RetryResult:
    status: RetryStatus
    reason: str = ""
    tests: tuple[TestRetry, ...] = ()
    rerun_time_s: float = 0.0
    processes: int = 0  # pytest processes started for re-runs
    budget_s: float = 0.0

    def by_class(self, classification: Classification) -> tuple[TestRetry, ...]:
        return tuple(t for t in self.tests if t.classification is classification)


@dataclass
class _State:
    node_id: str
    collection_error: bool
    needed: int  # re-runs that must all fail for "consistent"
    attempts: list[Attempt]
    notes: list[str] = field(default_factory=list)
    result: Classification | None = None  # set once decided

    def decide(self, classification: Classification, note: str = "") -> None:
        self.result = classification
        if note:
            self.notes.append(note)

    def freeze(self) -> TestRetry:
        if self.result is None:
            raise RuntimeError(f"{self.node_id} was never classified")
        return TestRetry(
            self.node_id,
            self.result,
            tuple(self.attempts),
            tuple(self.notes),
            self.collection_error,
        )


def default_budget(first_run: RunResult) -> float:
    """Twice the first run's time, at least 60 s and at most 10 minutes."""
    return min(MAX_BUDGET_S, max(MIN_BUDGET_S, 2 * first_run.duration_s))


def _first_line(test: TestResult) -> str:
    lines = [ln.strip() for ln in test.message.splitlines() if ln.strip()]
    if not lines:
        lines = [ln.strip() for ln in test.traceback.splitlines() if ln.strip()][-1:]
    text = lines[0] if lines else ""
    return text if len(text) <= _MESSAGE_CHARS else text[: _MESSAGE_CHARS - 3] + "..."


def _attempt(run: int, test: TestResult, tests_in_process: int) -> Attempt:
    return Attempt(
        run, _FROM_OUTCOME[test.outcome], test.duration_s, _first_line(test), tests_in_process
    )


def _id_list(ids: Sequence[str]) -> str:
    shown = ", ".join(ids[:_IDS_IN_NOTE])
    return shown + (f" and {len(ids) - _IDS_IN_NOTE} more" if len(ids) > _IDS_IN_NOTE else "")


def _pass_note(run: int, tests_in_process: int, first_run: RunResult) -> str:
    first_had_passes = any(t.outcome is Outcome.PASSED for t in first_run.tests)
    if tests_in_process == 1 and len(first_run.tests) > 1:
        return ALONE_NOTE
    if tests_in_process > 1 and first_had_passes:
        return GROUP_NOTE
    return f"passed on re-run {run}"


def _apply_test(
    state: _State, run: int, test: TestResult | None, size: int, first: RunResult
) -> None:
    if test is None:
        state.attempts.append(Attempt(run, AttemptOutcome.NOT_REPORTED, tests_in_process=size))
        state.decide(Classification.UNDECIDED, f"not reported by pytest in re-run {run}")
        return
    attempt = _attempt(run, test, size)
    state.attempts.append(attempt)
    if attempt.outcome is AttemptOutcome.PASSED:
        state.decide(Classification.FLAKY, _pass_note(run, size, first))
    elif attempt.outcome is AttemptOutcome.SKIPPED:
        state.decide(Classification.UNDECIDED, f"skipped in re-run {run}; a skip is not a pass")
    elif run >= state.needed:
        state.decide(Classification.CONSISTENT)


def _apply_file(state: _State, run: int, result: RunResult, size: int) -> None:
    """A file that failed to import: it errors again, or it imports and its tests ran."""
    by_id = {t.node_id: t for t in result.tests}
    again = by_id.get(state.node_id)
    if again is not None and again.collection_error:
        state.attempts.append(_attempt(run, again, size))
        state.decide(Classification.CONSISTENT)
        return
    prefix = state.node_id + "::"
    inside = [t for t in result.tests if t.node_id.startswith(prefix)]
    if not inside:
        state.attempts.append(Attempt(run, AttemptOutcome.NOT_REPORTED, tests_in_process=size))
        state.decide(
            Classification.UNDECIDED, f"imported on re-run {run} but no tests in it were reported"
        )
        return
    failed = [t.node_id for t in inside if t.outcome in (Outcome.FAILED, Outcome.ERROR)]
    skipped = [t.node_id for t in inside if t.outcome is Outcome.SKIPPED]
    worst = (
        AttemptOutcome.FAILED
        if failed
        else AttemptOutcome.SKIPPED
        if skipped
        else AttemptOutcome.PASSED
    )
    state.attempts.append(
        Attempt(
            run,
            worst,
            sum(t.duration_s for t in inside),
            f"imported; {len(inside)} tests ran",
            size,
        )
    )
    if failed:
        state.decide(
            Classification.UNDECIDED,
            f"imported on re-run but {len(failed)} tests failed: {_id_list(failed)}",
        )
    elif skipped:
        state.decide(
            Classification.UNDECIDED,
            f"imported on re-run but {len(skipped)} tests were skipped: {_id_list(skipped)}",
        )
    else:
        passed = [t.node_id for t in inside]
        state.decide(
            Classification.FLAKY,
            f"imported on re-run {run}; all {len(passed)} tests in it passed: {_id_list(passed)}",
        )


def _apply_run(group: list[_State], run: int, result: RunResult, first: RunResult) -> None:
    size = len(group)
    if result.status is RunStatus.TIMED_OUT:
        for state in group:
            state.attempts.append(Attempt(run, AttemptOutcome.TIMED_OUT, tests_in_process=size))
            state.decide(Classification.UNDECIDED, BUDGET_NOTE)
        return
    if result.status is not RunStatus.COMPLETED:
        for state in group:
            state.attempts.append(Attempt(run, AttemptOutcome.UNKNOWN, tests_in_process=size))
            state.decide(Classification.UNDECIDED, f"re-run {run} gave no results: {result.reason}")
        return
    by_id = {t.node_id: t for t in result.tests}
    for state in group:
        if state.collection_error:
            _apply_file(state, run, result, size)
        else:
            _apply_test(state, run, by_id.get(state.node_id), size, first)


def rerun_failures(
    repo_path: str | os.PathLike[str],
    first_run: RunResult,
    *,
    max_reruns: int = 3,
    budget_s: float | None = None,
    python: str | None = None,
    env: Mapping[str, str] | None = None,
    max_failures: int = 50,
    alone_limit: int = 10,
    limits: Limits = _DEFAULT_LIMITS,
) -> RetryResult:
    """Re-run the tests that failed or errored in ``first_run`` (exact node IDs only).

    Re-run 1 runs them all in one pytest process; later re-runs run only those still failing,
    each in its own process when there are at most ``alone_limit``. A test stops being re-run
    once it passes (flaky), is skipped, or is missing from the results (both undecided); a
    file that failed to import is re-run once. ``python`` defaults to the first run's
    interpreter; pass the same ``env`` as the first run.

    Raises UnsafeInputError for a bad repo path; a bad recorded node ID makes only that test
    undecided.
    """
    if max_reruns < 1:
        raise ValueError("max_reruns must be at least 1")
    if alone_limit < 0 or max_failures < 0:
        raise ValueError("alone_limit and max_failures must not be negative")
    if budget_s is not None and budget_s <= 0:
        raise ValueError("budget_s must be positive")
    repo = resolve_repo(repo_path)
    budget = default_budget(first_run) if budget_s is None else budget_s

    if first_run.status in (RunStatus.TIMED_OUT, RunStatus.UNKNOWN):
        return RetryResult(
            RetryStatus.UNKNOWN,
            reason=f"first run {first_run.status.value}, nothing re-run: {first_run.reason}",
            budget_s=budget,
        )
    failing = [t for t in first_run.tests if t.outcome in (Outcome.FAILED, Outcome.ERROR)]
    if not failing:
        return RetryResult(RetryStatus.OK, reason="no failed tests to re-run", budget_s=budget)

    first_size = len(first_run.tests)
    states = [
        _State(
            t.node_id,
            t.collection_error,
            1 if t.collection_error else max_reruns,
            [_attempt(0, t, first_size)],
        )
        for t in failing
    ]
    if len(failing) > max_failures:
        note = f"too many failures to re-run ({len(failing)})"
        for state in states:
            state.decide(Classification.CONSISTENT, note)
        return RetryResult(
            RetryStatus.OK,
            reason=note,
            tests=tuple(s.freeze() for s in states),
            budget_s=budget,
        )

    interpreter = python
    if interpreter is None:
        if first_run.python is None:
            return RetryResult(
                RetryStatus.UNKNOWN,
                reason="the first run recorded no Python interpreter; pass python",
                budget_s=budget,
            )
        interpreter = str(first_run.python.path)

    for state in states:
        try:
            validate_node_ids(repo, [state.node_id])
        except UnsafeInputError as exc:
            state.decide(
                Classification.UNDECIDED, f"node ID cannot be passed to pytest safely: {exc}"
            )

    started = _now()
    processes = 0
    for run in range(1, max_reruns + 1):
        pending = [s for s in states if s.result is None and s.needed >= run]
        if not pending:
            break
        together = run == 1 or len(pending) > alone_limit
        groups = [pending] if together else [[s] for s in pending]
        for group in groups:
            remaining = budget - (_now() - started)
            if remaining <= 0:
                break  # the undecided marking below covers this group and the rest
            result = run_tests(
                repo,
                [s.node_id for s in group],
                timeout_s=remaining,
                python=interpreter,
                env=env,
                limits=limits,
                check_pytest=False,
            )
            processes += 1
            _apply_run(group, run, result, first_run)

    for state in states:
        if state.result is None:
            state.decide(Classification.UNDECIDED, BUDGET_NOTE)
    return RetryResult(
        RetryStatus.OK,
        tests=tuple(s.freeze() for s in states),
        rerun_time_s=_now() - started,
        processes=processes,
        budget_s=budget,
    )
