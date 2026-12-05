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


class FakeSiftwise:
    def __init__(self) -> None:
        self.reply = Reply()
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
                reply = fake.reply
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
