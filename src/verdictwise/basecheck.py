"""Ask siftwise whether the consistent failures already fail on the base branch (main).

siftwise 0.4: ``POST {SIFTWISE_SERVER}/triage`` (READ scope, the same Bearer token as
``/select``). Its rule 2 says "pre_existing" when the test's own variant is failing on main at
the latest main run before now. verdictwise sends ``commit_sha: null`` (it tests the working
tree), so siftwise's same-commit flaky rule never applies; only main's history counts.

A failure counts as pre-existing only when all of these hold: siftwise's verdict is
``pre_existing``, the change does not reach the test (``evidence.links`` is empty), main does
not fail with a different message (``message_matches`` is not false), and the confidence is
high or medium. Anything else stays a failure of this change, with siftwise's answer as a note.

No network call is made unless siftwise is configured; failure messages are cleaned and
redacted before they are sent.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from verdictwise.changes import ChangeSet, ChangeStatus
from verdictwise.junit import TestResult
from verdictwise.retry import Classification, RetryResult
from verdictwise.runner import RunResult
from verdictwise.safety import resolve_repo
from verdictwise.scrub import Scrubber
from verdictwise.select import change_fields
from verdictwise.siftwise_client import (
    DEFAULT_TIMEOUT_S,
    ENV_VARIANT,
    MAX_RESPONSE_BYTES,
    SiftwiseUnavailable,
    get_field,
    load_config,
    post_json,
)

NOT_CHECKED = "not checked against the base branch"
MAX_FAILURES = 5000  # siftwise's limit per request
MESSAGE_CHARS = 2000  # siftwise keeps 4096 bytes
SUBDIR_NOTE = "subdirectory repo_path: base check may not match siftwise's test IDs"

_VERDICTS = frozenset({"new_regression", "pre_existing", "flaky", "unknown"})
_CONFIDENCES = frozenset({"high", "medium", "low"})
_ACCEPTED = frozenset({"high", "medium"})


@dataclass(frozen=True)
class SiftwiseAnswer:
    """siftwise's triage of one failing test."""

    node_id: str
    verdict: str
    confidence: str
    reasons: tuple[str, ...]
    links: int  # how many ways the change reaches the test
    message_matches: bool | None
    since_sha: str = ""
    main_runs_failing: int = 0

    @property
    def pre_existing(self) -> bool:
        return (
            self.verdict == "pre_existing"
            and self.links == 0
            and self.message_matches is not False
            and self.confidence in _ACCEPTED
        )

    def note(self) -> str:
        if self.pre_existing:
            runs = "main run" if self.main_runs_failing == 1 else "main runs"
            return (
                f"failing on main since {self.since_sha[:7]} ({self.main_runs_failing} {runs}); "
                f"siftwise: pre_existing, confidence {self.confidence}"
            )
        reasons = "; ".join(self.reasons)
        return f"siftwise: {self.verdict}, confidence {self.confidence}" + (
            f": {reasons}" if reasons else ""
        )


@dataclass(frozen=True)
class BaseCheck:
    checked: bool
    reason: str  # the verdict's base_check text
    answers: tuple[SiftwiseAnswer, ...] = ()
    notes: tuple[str, ...] = ()

    def answer(self, node_id: str) -> SiftwiseAnswer | None:
        return next((a for a in self.answers if a.node_id == node_id), None)

    def is_pre_existing(self, node_id: str) -> bool:
        found = self.answer(node_id)
        return found is not None and found.pre_existing


def not_checked(why: str) -> BaseCheck:
    return BaseCheck(False, f"{NOT_CHECKED} ({why})" if why else NOT_CHECKED)


def _file_path(node_id: str, prefix: str) -> str:
    path = node_id.split("::", 1)[0]
    return f"{prefix}/{path}" if prefix else path


def _parse(data: object, by_junit_id: Mapping[str, list[str]]) -> list[SiftwiseAnswer]:
    what = "triage response"
    if not isinstance(data, dict):
        raise SiftwiseUnavailable(f"siftwise sent an unexpected {what} (not a JSON object)")
    answers: list[SiftwiseAnswer] = []
    for item in get_field(data, "results", list, what):
        if not isinstance(item, dict):
            raise SiftwiseUnavailable(f"siftwise sent an unexpected {what} (a result)")
        test_id = get_field(item, "test_id", str, what)
        verdict = get_field(item, "verdict", str, what)
        confidence = get_field(item, "confidence", str, what)
        reasons = get_field(item, "reasons", list, what)
        evidence = get_field(item, "evidence", dict, what)
        links = get_field(evidence, "links", list, what)
        pre = get_field(evidence, "pre_existing", (dict, type(None)), what)
        if verdict not in _VERDICTS or confidence not in _CONFIDENCES:
            raise SiftwiseUnavailable(f"siftwise sent an unexpected {what} (verdict)")
        if not all(isinstance(r, str) for r in reasons):
            raise SiftwiseUnavailable(f"siftwise sent an unexpected {what} ('reasons')")
        matches: bool | None = None
        since, failing = "", 0
        if pre is not None:
            since = get_field(pre, "since_sha", str, what)
            failing = get_field(pre, "main_runs_failing", int, what)
            matches = get_field(pre, "message_matches", (bool, type(None)), what)
        elif verdict == "pre_existing":
            raise SiftwiseUnavailable(f"siftwise sent an unexpected {what} (no evidence)")
        for node_id in by_junit_id.get(test_id, ()):
            answers.append(
                SiftwiseAnswer(
                    node_id,
                    verdict,
                    confidence,
                    tuple(r[:300] for r in reasons[:10]),
                    len(links),
                    matches,
                    since[:40],
                    failing,
                )
            )
    return answers


def check_base(
    repo_path: str | os.PathLike[str],
    changes: ChangeSet,
    first_run: RunResult | None,
    retry: RetryResult | None,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> BaseCheck:
    """Ask siftwise about every consistent failure. Never raises for a siftwise problem: the
    result is then "not checked" with the reason. Raises UnsafeInputError for a bad repo path.
    """
    repo = resolve_repo(repo_path)
    environ = os.environ if env is None else env
    consistent = [
        t.node_id
        for t in (retry.tests if retry else ())
        if t.classification is Classification.CONSISTENT
    ]
    if not consistent:
        return not_checked("no consistent failures")
    if first_run is None:
        return not_checked("no test results")
    if changes.status is not ChangeStatus.OK:
        return not_checked(f"the change is unknown: {changes.reason}")
    if len(consistent) > MAX_FAILURES:
        return not_checked(f"{len(consistent)} failures, over siftwise's {MAX_FAILURES}")

    results: dict[str, TestResult] = {t.node_id: t for t in first_run.tests}
    scrub = Scrubber(repo, environ)
    failures: list[dict[str, Any]] = []
    by_junit_id: dict[str, list[str]] = {}
    notes: list[str] = []
    for node_id in consistent:
        result = results.get(node_id)
        if result is None or not result.junit_id:
            notes.append(f"not asked: no JUnit name for {node_id}")
            continue
        if result.junit_id not in by_junit_id:
            failures.append(
                {
                    "test_id": result.junit_id,
                    "message": scrub.text(result.message, MESSAGE_CHARS) or None,
                    "file_path": _file_path(node_id, changes.prefix),
                }
            )
        by_junit_id.setdefault(result.junit_id, []).append(node_id)
    if changes.prefix:
        notes.append(SUBDIR_NOTE)
    if not failures:
        return BaseCheck(
            False, f"{NOT_CHECKED} (no failure could be named for siftwise)", (), tuple(notes)
        )

    try:
        config = load_config(repo, environ, timeout_s)
        variant = environ.get(ENV_VARIANT, "").strip() or None
        body = {
            **change_fields(config.repo, repo, changes),
            "commit_sha": None,
            "variant": variant,
            "known_flaky": [],
            "failures": failures,
        }
        answers = _parse(
            post_json(config, "/triage", body, timeout_s, max_response_bytes), by_junit_id
        )
    except SiftwiseUnavailable as exc:
        return BaseCheck(False, f"{NOT_CHECKED} ({exc})", (), tuple(notes))

    asked = {n for ids in by_junit_id.values() for n in ids}
    answered = {a.node_id for a in answers}
    notes.extend(
        f"siftwise returned no result for {n}"
        for n in consistent
        if n in asked and n not in answered
    )
    pre = sum(1 for a in answers if a.pre_existing)
    reason = (
        f"checked against the base branch with siftwise: {pre} of {len(consistent)} "
        "consistent failures already fail on main"
    )
    return BaseCheck(True, reason, tuple(answers), tuple(notes))
