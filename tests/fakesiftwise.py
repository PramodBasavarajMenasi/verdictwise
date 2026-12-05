"""A fake siftwise API on 127.0.0.1 for tests: no network."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Reply:
    status: int = 200
    body: bytes = b"{}"
    headers: dict[str, str] = field(default_factory=dict)
    delay_s: float = 0.0


@dataclass
class Seen:
    path: str
    headers: dict[str, str]
    body: Any


def selective(
    files: list[str],
    *,
    runner: str | None = "pytest",
    whole: list[str] | None = None,
    reason: str = "selected from history",
    **extra: Any,
) -> dict[str, Any]:
    """A siftwise 0.4 /select response selecting one test per file."""
    tests = [
        {
            "test_id": f"{f.removesuffix('.py').replace('/', '.')}::test_x",
            "reasons": ["path mapping"],
            "reason": "path mapping",
            "runner": runner,
            "file_path": f,
            "score": None,
            "rank": None,
            "rank_reason": "",
        }
        for f in files
    ]
    out = {
        "repo": "acme/shop",
        "mode": "selective",
        "reason": reason,
        "selected_count": len(tests),
        "total_known": 100,
        "command": "pytest ...",
        "commands": ["pytest ..."],
        "go_packages_run_whole": [],
        "python_files_run_whole": whole or [],
        "estimated_ms": {"total": 1000.0, "would_run": 100.0, "variant": None},
        "tests": tests,
        "order": "default",
        "budget_limited": False,
        "budget": None,
        "shadow_stored": None,
        "shadow_reason": None,
        "recorded": None,
        "record_reason": None,
    }
    out.update(extra)
    return out


def full(reason: str) -> dict[str, Any]:
    return selective([], mode="full", reason=reason)


def triage_result(
    test_id: str,
    verdict: str = "pre_existing",
    *,
    confidence: str = "high",
    links: int = 0,
    message_matches: bool | None = True,
    since_sha: str = "abc1234" + "0" * 33,
    main_runs_failing: int = 3,
    reasons: list[str] | None = None,
) -> dict[str, Any]:
    """One siftwise 0.4 /triage result (TriageResultOut), with the evidence verdictwise reads."""
    pre = None
    if verdict == "pre_existing":
        pre = {
            "variant": None,
            "since_sha": since_sha,
            "since_run": {"run_id": 7, "commit_sha": since_sha, "branch": "main",
                          "variant": None, "occurred_at": "2026-12-01T00:00:00Z",
                          "ci_run_id": None},
            "main_runs_failing": main_runs_failing,
            "last_main_pass_sha": None,
            "message_matches": message_matches,
        }  # fmt: skip
    return {
        "test_id": test_id,
        "verdict": verdict,
        "confidence": confidence,
        "reasons": reasons if reasons is not None else [f"siftwise says {verdict}"],
        "known_flaky": None,
        "evidence": {
            "links": [
                {"signal": "path", "changed": "src/app.py", "reason": "import", "strength": "high"}
            ]
            * links,
            "pre_existing": pre,
            "other_variants": [],
            "flaky": [],
            "history": {
                "seen_before": True,
                "failures_in_window": 3,
                "last_failed_at": None,
                "last_main_pass": None,
                "flaky_counts": {},
            },
        },
    }


def triage(results: list[dict[str, Any]]) -> dict[str, Any]:
    """A siftwise 0.4 /triage response (TriageResponse)."""
    counts = dict.fromkeys(("new_regression", "pre_existing", "flaky", "unknown"), 0)
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {
        "repo": "acme/shop",
        "commit_sha": None,
        "variant": None,
        "as_of": "2026-12-05T00:00:00Z",
        "run_id": None,
        "window_days": 30,
        "counts": counts,
        "results": results,
    }


class FakeSiftwise:
    def __init__(self) -> None:
        self.reply = Reply()
        self.replies: dict[str, Reply] = {}  # by request path; else ``reply``
        self.seen: list[Seen] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = raw
                fake.seen.append(Seen(self.path, dict(self.headers.items()), body))
                reply = fake.replies.get(self.path, fake.reply)
                if reply.delay_s:
                    time.sleep(reply.delay_s)
                self.send_response(reply.status)
                for k, v in reply.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                with contextlib.suppress(OSError):  # the client may have given up (timeout)
                    self.wfile.write(reply.body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def answer(self, data: Any = None, *, status: int = 200, raw: bytes | None = None,
               headers: dict[str, str] | None = None, delay_s: float = 0.0) -> None:  # fmt: skip
        body = raw if raw is not None else json.dumps(data).encode()
        self.reply = Reply(status, body, headers or {}, delay_s)

    def answer_path(self, path: str, data: Any = None, *, status: int = 200,
                    raw: bytes | None = None) -> None:  # fmt: skip
        body = raw if raw is not None else json.dumps(data).encode()
        self.replies[path] = Reply(status, body)


@contextmanager
def running() -> Iterator[FakeSiftwise]:
    fake = FakeSiftwise()
    thread = threading.Thread(target=fake.server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()
