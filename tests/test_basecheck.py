"""The base-branch check against a fake siftwise /triage on 127.0.0.1 (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import MakeRepo
from fakesiftwise import running, triage, triage_result

from verdictwise import basecheck
from verdictwise.basecheck import NOT_CHECKED, SUBDIR_NOTE, BaseCheck, check_base
from verdictwise.changes import ChangedFile, ChangeSet, ChangeStatus, FileStatus
from verdictwise.junit import Outcome, TestResult
from verdictwise.leakcheck import assert_no_secrets
from verdictwise.retry import (
    Attempt,
    AttemptOutcome,
    Classification,
    RetryResult,
    RetryStatus,
    TestRetry,
)
from verdictwise.runner import RunResult, RunStatus

TOKEN = "fake-token-0123456789abcdef"  # noqa: S105 - a test token
A = "tests/test_a.py::test_x"
A_JUNIT = "tests.test_a::test_x"
B = "tests/test_b.py::TestC::test_y[1]"
B_JUNIT = "tests.test_b.TestC::test_y[1]"


def env_for(url: str, **extra: str) -> dict[str, str]:
    return {
        "SIFTWISE_SERVER": url,
        "SIFTWISE_API_TOKEN": TOKEN,
        "SIFTWISE_REPO": "acme/shop",
        **extra,
    }


def change(prefix: str = "", status: ChangeStatus = ChangeStatus.OK) -> ChangeSet:
    return ChangeSet(
        status,
        reason="" if status is ChangeStatus.OK else "git failed",
        prefix=prefix,
        files=(ChangedFile("src/app.txt", FileStatus.MODIFIED),),
    )


def failed(node_id: str, junit_id: str, message: str = "assert 1 == 2") -> TestResult:
    return TestResult(node_id, Outcome.FAILED, message=message, junit_id=junit_id)


def first_run(*tests: TestResult) -> RunResult:
    return RunResult(RunStatus.COMPLETED, tests=tests)


def consistent(*node_ids: str) -> RetryResult:
    attempt = Attempt(0, AttemptOutcome.FAILED)
    return RetryResult(
        RetryStatus.OK,
        tests=tuple(TestRetry(n, Classification.CONSISTENT, (attempt,) * 4) for n in node_ids),
    )


@pytest.fixture
def repo(make_repo: MakeRepo) -> Path:
    return make_repo({"src/app.txt": "x\n", "tests/test_a.py": "def test_x():\n    pass\n"})


def ask(repo: Path, url: str, *tests: TestResult, **kw: object) -> BaseCheck:
    env = kw.pop("env", None) or env_for(url)
    return check_base(
        repo,
        kw.pop("changes", None) or change(),  # type: ignore[arg-type]
        first_run(*tests),
        consistent(*(t.node_id for t in tests)),
        env=env,  # type: ignore[arg-type]
        timeout_s=5,
    )


def test_pre_existing_and_the_exact_request(repo: Path) -> None:
    with running() as fake:
        fake.answer_path(
            "/triage", triage([triage_result(A_JUNIT), triage_result(B_JUNIT, "new_regression")])
        )
        result = ask(repo, fake.url, failed(A, A_JUNIT), failed(B, B_JUNIT, "boom"))
    assert result.checked
    assert result.is_pre_existing(A)
    assert not result.is_pre_existing(B)
    assert result.reason == (
        "checked against the base branch with siftwise: "
        "1 of 2 consistent failures already fail on main"
    )
    note = result.answer(A).note()  # type: ignore[union-attr]
    assert (
        note
        == "failing on main since abc1234 (3 main runs); siftwise: pre_existing, confidence high"
    )

    (seen,) = fake.seen
    assert seen.path == "/triage"
    assert seen.headers["Authorization"] == f"Bearer {TOKEN}"
    body = seen.body
    assert set(body) == {
        "repo",
        "changed_files",
        "changed_files_known",
        "deleted_files",
        "affected_files",
        "depends",
        "generated",
        "commit_sha",
        "variant",
        "known_flaky",
        "failures",
    }  # no /select-only fields (always_run, order): siftwise forbids extra fields
    assert body["repo"] == "acme/shop"
    assert body["commit_sha"] is None and body["variant"] is None and body["known_flaky"] == []
    assert body["changed_files"] == ["src/app.txt"]
    assert body["failures"] == [
        {"test_id": A_JUNIT, "message": "assert 1 == 2", "file_path": "tests/test_a.py"},
        {"test_id": B_JUNIT, "message": "boom", "file_path": "tests/test_b.py"},
    ]


def test_variant_from_the_environment(repo: Path) -> None:
    with running() as fake:
        fake.answer_path("/triage", triage([triage_result(A_JUNIT)]))
        ask(repo, fake.url, failed(A, A_JUNIT), env=env_for(fake.url, SIFTWISE_VARIANT=" py3.12 "))
    assert fake.seen[0].body["variant"] == "py3.12"


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (triage_result(A_JUNIT, links=1, confidence="medium"), "the change reaches the test"),
        (triage_result(A_JUNIT, message_matches=False), "main fails with a different message"),
        (triage_result(A_JUNIT, confidence="low"), "low confidence"),
        (triage_result(A_JUNIT, "new_regression"), "not pre_existing"),
        (triage_result(A_JUNIT, "flaky"), "not pre_existing"),
    ],
)
def test_stays_a_failure_unless_every_condition_holds(
    repo: Path, answer: dict[str, object], why: str
) -> None:
    with running() as fake:
        fake.answer_path("/triage", triage([answer]))
        result = ask(repo, fake.url, failed(A, A_JUNIT))
    assert result.checked
    assert not result.is_pre_existing(A), why
    found = result.answer(A)
    assert found is not None
    assert found.note().startswith(
        f"siftwise: {answer['verdict']}, confidence {answer['confidence']}"
    )


def test_medium_confidence_without_links_is_pre_existing(repo: Path) -> None:
    with running() as fake:
        fake.answer_path(
            "/triage", triage([triage_result(A_JUNIT, confidence="medium", message_matches=None)])
        )
        result = ask(repo, fake.url, failed(A, A_JUNIT))
    assert result.is_pre_existing(A)


def test_collection_error_is_asked_with_its_junit_name(repo: Path) -> None:
    broken = TestResult(
        "tests/test_broken.py", Outcome.ERROR, message="collection failure",
        collection_error=True, junit_id="::tests.test_broken",
    )  # fmt: skip
    with running() as fake:
        fake.answer_path("/triage", triage([triage_result("::tests.test_broken")]))
        result = ask(repo, fake.url, broken)
    assert fake.seen[0].body["failures"][0]["test_id"] == "::tests.test_broken"
    assert result.is_pre_existing("tests/test_broken.py")


def test_not_configured_makes_no_request(repo: Path) -> None:
    result = ask(repo, "unused", failed(A, A_JUNIT), env={"PATH": "x"})
    assert not result.checked
    assert result.reason == f"{NOT_CHECKED} (siftwise not configured (SIFTWISE_SERVER not set))"


def test_unreachable(repo: Path) -> None:
    with running() as fake:
        url = fake.url
    result = ask(repo, url, failed(A, A_JUNIT))  # the server is closed now
    assert not result.checked
    assert result.reason.startswith(f"{NOT_CHECKED} (siftwise unreachable")


@pytest.mark.parametrize(
    ("status", "raw", "expected"),
    [
        (404, b"{}", "no history for this repo"),
        (302, b"", "redirect"),
        (500, b"{}", "siftwise error (HTTP 500)"),
        (200, b"not json", "not JSON"),
        (200, b'{"results": "x"}', "'results' has the wrong type"),
        (200, json.dumps(triage([triage_result(A_JUNIT, confidence=3)])).encode(), "'confidence'"),  # type: ignore[arg-type]
        (200, json.dumps(triage([{**triage_result(A_JUNIT), "evidence": {"links": []}}])).encode(),
         "missing 'pre_existing'"),
        (200, json.dumps(triage([triage_result(A_JUNIT, "maybe")])).encode(), "(verdict)"),
    ],
)  # fmt: skip
def test_bad_answers_mean_not_checked(repo: Path, status: int, raw: bytes, expected: str) -> None:
    with running() as fake:
        fake.answer_path("/triage", status=status, raw=raw)
        result = ask(repo, fake.url, failed(A, A_JUNIT))
    assert not result.checked
    assert expected in result.reason
    assert result.answers == ()
    assert_no_secrets(repr(result), known_values=[TOKEN])


def test_secret_in_a_failure_message_never_reaches_siftwise(repo: Path) -> None:
    secret = "super-secret-value-42"  # noqa: S105 - a test value
    message = f"\x1b[31mlogin failed\x1b[0m for {secret} at {repo / 'tests' / 'test_a.py'}"
    with running() as fake:
        fake.answer_path("/triage", triage([triage_result(A_JUNIT)]))
        ask(
            repo,
            fake.url,
            failed(A, A_JUNIT, message),
            env=env_for(fake.url, MY_DB_PASSWORD=secret),
        )
    sent = json.dumps(fake.seen[0].body)
    assert secret not in sent
    assert "[redacted]" in sent
    assert "\\u001b" not in sent  # ANSI stripped before sending
    assert str(repo) not in sent and str(repo).replace("\\", "/") not in sent
    assert TOKEN not in sent  # the token only travels in the header


def test_token_never_in_the_result(repo: Path) -> None:
    with running() as fake:
        fake.answer_path(
            "/triage", triage([triage_result(A_JUNIT, "new_regression", reasons=[f"echo {TOKEN}"])])
        )
        result = ask(repo, fake.url, failed(A, A_JUNIT))
    # The note repeats siftwise's reasons; the verdict redacts them (tested in test_verdict.py).
    assert result.checked
    assert TOKEN not in result.reason


def test_nothing_to_check_makes_no_request(repo: Path) -> None:
    with running() as fake:
        result = check_base(
            repo, change(), first_run(), RetryResult(RetryStatus.OK), env=env_for(fake.url)
        )
    assert not result.checked
    assert result.reason == f"{NOT_CHECKED} (no consistent failures)"
    assert fake.seen == []


def test_unknown_change_is_not_checked(repo: Path) -> None:
    with running() as fake:
        result = ask(
            repo, fake.url, failed(A, A_JUNIT), changes=change(status=ChangeStatus.UNKNOWN)
        )
    assert result.reason == f"{NOT_CHECKED} (the change is unknown: git failed)"
    assert fake.seen == []


def test_subdirectory_prefix_and_note(repo: Path) -> None:
    with running() as fake:
        fake.answer_path("/triage", triage([triage_result(A_JUNIT)]))
        result = ask(repo, fake.url, failed(A, A_JUNIT), changes=change(prefix="svc"))
    assert fake.seen[0].body["failures"][0]["file_path"] == "svc/tests/test_a.py"
    assert SUBDIR_NOTE in result.notes


def test_missing_result_is_noted(repo: Path) -> None:
    with running() as fake:
        fake.answer_path("/triage", triage([triage_result(A_JUNIT)]))
        result = ask(repo, fake.url, failed(A, A_JUNIT), failed(B, B_JUNIT))
    assert result.is_pre_existing(A) and not result.is_pre_existing(B)
    assert f"siftwise returned no result for {B}" in result.notes


def test_too_many_failures(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(basecheck, "MAX_FAILURES", 1)
    with running() as fake:
        result = ask(repo, fake.url, failed(A, A_JUNIT), failed(B, B_JUNIT))
    assert result.reason == f"{NOT_CHECKED} (2 failures, over siftwise's 1)"
    assert fake.seen == []
