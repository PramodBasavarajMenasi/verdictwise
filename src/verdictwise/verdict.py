"""One short verdict for a coding agent: pass, regression, flaky or unknown.

``build_verdict`` turns the facts from the change (#2), the selection (#3), the first run (#1)
and the re-runs (#4), plus the optional base-branch check, into a ``Verdict``. It makes no
network calls and starts no processes. Rules, in order:

1. unknown: the run or the re-runs gave no usable result (timeout, interrupted, pytest
   internal/usage error, pytest missing, no tests collected), or tests are undecided while
   no failure is consistent, or a file that fails to import also fails on main.
2. regression: at least one consistent failure (a file that fails to import counts) that is
   not known to fail on main. Flaky and undecided tests are listed too.
3. flaky: no consistent failures, at least one test failed and then passed on a re-run.
4. pass: everything that ran passed (skips allowed), or siftwise selected no tests, or every
   consistent failure already fails on main. A run with a collection error is never a pass.

Every string is untrusted text and goes through ``Scrubber`` (ANSI and control characters
stripped, secrets redacted, absolute paths removed, length capped). ``to_json`` keeps the
output under a byte limit: tracebacks are shortened first, then messages, then lists.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from verdictwise.basecheck import NOT_CHECKED, BaseCheck
from verdictwise.changes import ChangeSet, ChangeStatus
from verdictwise.junit import Outcome, TestResult
from verdictwise.retry import AttemptOutcome, Classification, RetryResult, RetryStatus, TestRetry
from verdictwise.runner import RunResult, RunStatus
from verdictwise.scrub import Scrubber, cap
from verdictwise.select import Selection

SCHEMA_VERSION = 1
DEFAULT_MAX_BYTES = 8 * 1024
MIN_MAX_BYTES = 1024
SUMMARY_CHARS = 199
TRACEBACK_LINES = 15
NO_TESTS_AFFECTED = "no tests affected by this change"

# to_json's shrinking steps, tried in order until the JSON fits: (traceback lines, message
# characters, other one-line strings). Then lists are cut.
_SHRINK = ((15, 300, 300), (5, 300, 300), (0, 300, 300), (0, 100, 300), (0, 100, 120))


class VerdictKind(StrEnum):
    PASS = "pass"  # noqa: S105 - a verdict, not a password
    REGRESSION = "regression"
    FLAKY = "flaky"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Failure:
    node_id: str
    kind: str  # failed / error / collection_error
    message: str
    traceback: str
    attempts: str  # e.g. "failed 4 of 4"
    cause: None = None  # filled by cause mapping (#6)


@dataclass(frozen=True)
class FlakyTest:
    node_id: str
    attempts: tuple[str, ...]  # outcome of each run, the first run first
    notes: tuple[str, ...]


@dataclass(frozen=True)
class NotedTest:
    node_id: str
    note: str


@dataclass(frozen=True)
class Counts:
    run: int = 0
    passed: int = 0
    failed: int = 0  # consistent failures counted against this change
    flaky: int = 0
    skipped: int = 0
    undecided: int = 0
    pre_existing: int = 0


@dataclass(frozen=True)
class SelectionInfo:
    mode: str  # "selected" or "full"
    reason: str
    files: int  # test files/IDs passed to pytest (0 for the full suite)
    siftwise: str = ""  # e.g. "12 of 340 known tests (3.5%)"


@dataclass(frozen=True)
class PythonInfo:
    path: str
    why: str
    pytest: str


@dataclass(frozen=True)
class Verdict:
    verdict: VerdictKind
    summary: str
    reason: str
    tests: Counts
    selection: SelectionInfo
    failures: tuple[Failure, ...] = ()
    flaky: tuple[FlakyTest, ...] = ()
    pre_existing: tuple[NotedTest, ...] = ()
    undecided: tuple[NotedTest, ...] = ()
    base_check: str = NOT_CHECKED
    python: PythonInfo | None = None
    duration_s: tuple[float, float] = (0.0, 0.0)  # first run, re-runs
    notes: tuple[str, ...] = field(default=())

    def as_dict(
        self,
        *,
        traceback_lines: int = TRACEBACK_LINES,
        message_chars: int = 300,
        text_chars: int = 300,
        list_limit: int | None = None,
    ) -> dict[str, Any]:
        """The JSON shape (keys in a fixed order); the arguments shorten it for the size cap."""

        def short(text: str) -> str:
            return cap(text, text_chars)

        def tail(text: str) -> str:
            if traceback_lines <= 0:
                return ""
            lines = text.splitlines()
            return "\n".join(lines[-traceback_lines:])

        omitted: dict[str, int] = {}

        def cut(name: str, items: Sequence[Any]) -> Sequence[Any]:
            if list_limit is None or len(items) <= list_limit:
                return items
            omitted[name] = len(items) - list_limit
            return items[:list_limit]

        failures = [
            {
                "node_id": short(f.node_id),
                "kind": f.kind,
                "message": cap(f.message, message_chars),
                "traceback": tail(f.traceback),
                "attempts": f.attempts,
                "cause": None,
            }
            for f in cut("failures", self.failures)
        ]
        flaky = [
            {
                "node_id": short(t.node_id),
                "attempts": list(t.attempts),
                "notes": [short(n) for n in t.notes],
            }
            for t in cut("flaky", self.flaky)
        ]
        pre = [
            {"node_id": short(t.node_id), "note": short(t.note)}
            for t in cut("pre_existing", self.pre_existing)
        ]
        undecided = [
            {"node_id": short(t.node_id), "note": short(t.note)}
            for t in cut("undecided", self.undecided)
        ]
        notes = [short(n) for n in cut("notes", self.notes)]
        notes += [f"and {n} more {name} not shown" for name, n in omitted.items()]
        selection: dict[str, Any] = {
            "mode": self.selection.mode,
            "reason": short(self.selection.reason),
            "files": self.selection.files,
        }
        if self.selection.siftwise:
            selection["siftwise"] = self.selection.siftwise
        c = self.tests
        out: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "verdict": self.verdict.value,
            "summary": self.summary,
            "reason": short(self.reason),
            "tests": {
                "run": c.run,
                "passed": c.passed,
                "failed": c.failed,
                "flaky": c.flaky,
                "skipped": c.skipped,
                "undecided": c.undecided,
                "pre_existing": c.pre_existing,
                "selection": selection,
            },
            "failures": failures,
            "flaky": flaky,
            "pre_existing": pre,
            "undecided": undecided,
            "base_check": short(self.base_check),
            "python": (
                {
                    "path": short(self.python.path),
                    "why": short(self.python.why),
                    "pytest": self.python.pytest,
                }
                if self.python
                else None
            ),
            "duration_s": {"run": self.duration_s[0], "reruns": self.duration_s[1]},
            "omitted": omitted,
            "notes": notes,
        }
        return out

    def to_json(self, max_bytes: int = DEFAULT_MAX_BYTES) -> str:
        """Compact JSON, at most ``max_bytes`` bytes, the same bytes for the same verdict."""
        if max_bytes < MIN_MAX_BYTES:
            raise ValueError(f"max_bytes must be at least {MIN_MAX_BYTES}")
        for tb, msg, text in _SHRINK:
            out = _dump(self.as_dict(traceback_lines=tb, message_chars=msg, text_chars=text))
            if len(out) <= max_bytes:
                return out
        tb, msg, text = _SHRINK[-1]
        longest = max(
            len(self.failures), len(self.flaky), len(self.pre_existing), len(self.undecided),
            len(self.notes),
        )  # fmt: skip
        low, high = 0, longest  # the largest list limit that fits, by bisection
        best: str | None = None
        while low <= high:
            mid = (low + high) // 2
            out = _dump(
                self.as_dict(traceback_lines=tb, message_chars=msg, text_chars=text, list_limit=mid)
            )
            if len(out) <= max_bytes:
                best, low = out, mid + 1
            else:
                high = mid - 1
        if best is not None:
            return best
        # Even with no list entries it doesn't fit (only possible with a tiny max_bytes).
        return _dump(
            {
                "schema_version": SCHEMA_VERSION,
                "verdict": self.verdict.value,
                "summary": cap(self.summary, 100),
                "notes": [f"verdict over {max_bytes} bytes; details not shown"],
            }
        )


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


# ---- building ----------------------------------------------------------------------------


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _attempts_text(t: TestRetry) -> str:
    bad = sum(1 for a in t.attempts if a.outcome in (AttemptOutcome.FAILED, AttemptOutcome.ERROR))
    text = f"failed {bad} of {len(t.attempts)}"
    if len(t.attempts) == 1 and t.notes:
        text += f" (not re-run: {t.notes[0]})"
    return text


def _kind(t: TestRetry, first: TestResult | None) -> str:
    if t.collection_error:
        return "collection_error"
    if first is not None and first.outcome is Outcome.ERROR:
        return "error"
    return "failed"


def _repo_path(repo_path: str | os.PathLike[str] | None, changes: ChangeSet) -> str | None:
    if repo_path is not None:
        return os.fspath(repo_path)
    if changes.repo_root:
        root = Path(changes.repo_root)
        return str(root / changes.prefix) if changes.prefix else str(root)
    return None


def _selection_info(selection: Selection, scrub: Scrubber) -> SelectionInfo:
    run = selection.to_run()
    share = ""
    info = selection.siftwise_info
    if info is not None and info.total_known > 0:
        pct = 100 * info.selected_count / info.total_known
        share = f"{info.selected_count} of {info.total_known} known tests ({pct:.1f}%)"
    return SelectionInfo(
        selection.mode, scrub.line(selection.reason), 0 if run is None else len(run), share
    )


def _unknown_run_reason(first_run: RunResult) -> str | None:
    if first_run.status is RunStatus.TIMED_OUT or first_run.status is RunStatus.UNKNOWN:
        return first_run.reason or f"the test run ended with status {first_run.status.value}"
    if first_run.status is RunStatus.NO_TESTS:
        if first_run.full_suite:
            return "pytest collected no tests in the full suite (exit 5)"
        return "pytest collected none of the selected tests (exit 5)"
    return None


def build_verdict(
    changes: ChangeSet,
    selection: Selection,
    first_run: RunResult | None,
    retry: RetryResult | None,
    *,
    base_check: BaseCheck | None = None,
    env: Mapping[str, str] | None = None,
    repo_path: str | os.PathLike[str] | None = None,
) -> Verdict:
    """The verdict for one verification. ``first_run`` and ``retry`` may be None only when
    nothing needed running (siftwise selected no tests, or there is no change); then the
    verdict is pass with 0 tests. ``env`` supplies the secrets to redact (default: os.environ);
    ``repo_path`` (default: from ``changes``) is what paths are made relative to."""
    environ = os.environ if env is None else env
    scrub = Scrubber(_repo_path(repo_path, changes), environ)
    sel_info = _selection_info(selection, scrub)
    notes: list[str] = []
    if changes.status is not ChangeStatus.OK:
        notes.append(f"the change is unknown: {changes.reason}")
    notes += list(changes.notes) + list(selection.notes)
    base_text = base_check.reason if base_check is not None else NOT_CHECKED
    if base_check is not None:
        notes += list(base_check.notes)

    def done(
        kind: VerdictKind,
        summary: str,
        reason: str,
        counts: Counts = Counts(),
        failures: Sequence[Failure] = (),
        flaky: Sequence[FlakyTest] = (),
        pre: Sequence[NotedTest] = (),
        undecided: Sequence[NotedTest] = (),
    ) -> Verdict:
        python = None
        durations = (0.0, 0.0)
        if first_run is not None:
            if first_run.python is not None:
                python = PythonInfo(
                    scrub.line(str(first_run.python.path)),
                    scrub.line(first_run.python.why),
                    scrub.line(first_run.pytest_version, 40),
                )
            durations = (
                round(first_run.duration_s, 2),
                round(retry.rerun_time_s, 2) if retry is not None else 0.0,
            )
        return Verdict(
            kind,
            scrub.line(f"{kind.value}: {summary}", SUMMARY_CHARS),
            scrub.line(reason),
            counts,
            sel_info,
            tuple(failures),
            tuple(flaky),
            tuple(pre),
            tuple(undecided),
            scrub.line(base_text),
            python,
            durations,
            tuple(scrub.line(n) for n in dict.fromkeys(notes) if n),
        )

    # ---- nothing ran ----
    if first_run is None:
        if selection.mode == "selected" and not selection.to_run():
            if not changes.files and changes.status is ChangeStatus.OK:
                reason = "no changes against the base branch"
            else:
                info = selection.siftwise_info
                reason = NO_TESTS_AFFECTED + (f" (siftwise: {info.reason})" if info else "")
            return done(VerdictKind.PASS, reason, reason)
        reason = "the selected tests were not run"
        return done(VerdictKind.UNKNOWN, reason, reason)

    # ---- the run itself ----
    run_problem = _unknown_run_reason(first_run)
    if run_problem is not None:
        return done(VerdictKind.UNKNOWN, run_problem, run_problem, Counts(run=len(first_run.tests)))

    by_id = {t.node_id: t for t in first_run.tests}
    failing = [t for t in first_run.tests if t.outcome in (Outcome.FAILED, Outcome.ERROR)]
    base_counts = Counts(
        run=len(first_run.tests),
        passed=first_run.count(Outcome.PASSED),
        skipped=first_run.count(Outcome.SKIPPED),
    )
    if failing:
        if retry is None:
            reason = f"{_plural(len(failing), 'test')} failed and were not re-run"
            return done(VerdictKind.UNKNOWN, reason, reason, base_counts)
        if retry.status is RetryStatus.UNKNOWN:
            reason = f"re-runs gave no result: {retry.reason}"
            return done(VerdictKind.UNKNOWN, reason, reason, base_counts)
        if [t.node_id for t in retry.tests] != [t.node_id for t in failing]:
            reason = "the re-run results do not match the run's failures"
            return done(VerdictKind.UNKNOWN, reason, reason, base_counts)
    retried = retry.tests if (failing and retry is not None) else ()

    # ---- classify ----
    failures: list[Failure] = []
    pre: list[NotedTest] = []
    pre_files: list[str] = []
    flaky: list[FlakyTest] = []
    undecided: list[NotedTest] = []
    for t in retried:
        first = by_id.get(t.node_id)
        node_id = scrub.line(t.node_id, 500)
        if t.classification is Classification.FLAKY:
            flaky.append(
                FlakyTest(
                    node_id,
                    tuple(a.outcome.value for a in t.attempts),
                    tuple(scrub.line(n) for n in t.notes),
                )
            )
        elif t.classification is Classification.UNDECIDED:
            note = "; ".join(t.notes) or "the re-runs could not tell"
            undecided.append(NotedTest(node_id, scrub.line(note)))
        elif base_check is not None and base_check.is_pre_existing(t.node_id):
            answer = base_check.answer(t.node_id)
            pre.append(NotedTest(node_id, scrub.line(answer.note() if answer else "")))
            if t.collection_error:
                pre_files.append(node_id)
        else:
            answer = base_check.answer(t.node_id) if base_check is not None else None
            if answer is not None:
                notes.append(f"{t.node_id}: {answer.note()}")
            failures.append(
                Failure(
                    node_id,
                    _kind(t, first),
                    scrub.first_line(first.message or first.traceback) if first else "",
                    scrub.block(first.traceback, TRACEBACK_LINES) if first else "",
                    _attempts_text(t),
                )
            )
    counts = Counts(
        run=base_counts.run,
        passed=base_counts.passed,
        failed=len(failures),
        flaky=len(flaky),
        skipped=base_counts.skipped,
        undecided=len(undecided),
        pre_existing=len(pre),
    )
    lists = (failures, flaky, pre, undecided)

    # ---- decide ----
    if failures:
        files = sum(1 for f in failures if f.kind == "collection_error")
        tests = len(failures) - files
        parts = []
        if tests:
            verb = "fails" if tests == 1 else "fail"
            parts.append(f"{_plural(tests, 'test')} {verb} on every run ({failures[0].attempts})")
        if files:
            verb = "fails" if files == 1 else "fail"
            parts.append(f"{_plural(files, 'file')} {verb} to import")
        if flaky:
            parts.append(f"{len(flaky)} flaky")
        if undecided:
            parts.append(f"{len(undecided)} undecided")
        first_failure = failures[0]
        summary = ", ".join(parts) + f"; first: {first_failure.node_id}"
        if first_failure.message:
            summary += f": {first_failure.message}"
        reason = f"{_plural(len(failures), 'consistent failure')} not known to fail on main"
        return done(VerdictKind.REGRESSION, summary, reason, counts, *lists)
    if pre_files:
        shown = pre_files[0] + (f" and {len(pre_files) - 1} more" if len(pre_files) > 1 else "")
        verb = "fails" if len(pre_files) == 1 else "fail"
        reason = f"{shown} {verb} to import, also on main; its tests did not run"
        return done(VerdictKind.UNKNOWN, reason, reason, counts, *lists)
    if undecided:
        reason = (
            f"{_plural(len(undecided), 'test')} undecided by the re-runs "
            f"({undecided[0].node_id}: {undecided[0].note})"
        )
        summary = f"{_plural(len(undecided), 'test')} undecided ({undecided[0].note})"
        if flaky:
            summary += f"; {len(flaky)} flaky"
        return done(VerdictKind.UNKNOWN, summary, reason, counts, *lists)
    if flaky:
        verb = "test failed" if len(flaky) == 1 else "tests failed"
        summary = f"{len(flaky)} {verb}, then passed on a re-run; no consistent failures"
        reason = f"{_plural(len(flaky), 'flaky test')}, no consistent failures"
        return done(VerdictKind.FLAKY, summary, reason, counts, *lists)
    if first_run.collection_errors:  # can't happen after the rules above; never a pass
        reason = "a file failed to import"
        return done(VerdictKind.UNKNOWN, reason, reason, counts, *lists)
    if counts.run == 0:  # a completed run with no results: nothing shows the change is safe
        reason = "the test run reported no tests"
        return done(VerdictKind.UNKNOWN, reason, reason, counts, *lists)

    summary = f"{counts.passed} of {counts.run} tests passed"
    if counts.skipped:
        summary += f", {counts.skipped} skipped"
    reason = "every test that ran passed"
    if pre:
        verb = "fails" if len(pre) == 1 else "fail"
        summary += f"; {_plural(len(pre), 'failure')} also {verb} on main"
        reason = "every consistent failure already fails on main"
    return done(VerdictKind.PASS, summary, reason, counts, *lists)
