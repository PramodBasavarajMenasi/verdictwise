"""Detect key-like strings: tests prove secrets never reach output, and verdicts redact them."""

from __future__ import annotations

import re
from collections.abc import Iterable

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}")),
    ("github", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-\.=]{20,}")),
)


def find_secrets(text: str, known_values: Iterable[str] = ()) -> list[str]:
    """Return the kinds of key-like strings found in ``text`` (never the secret itself)."""
    found = [kind for kind, pattern in _PATTERNS if pattern.search(text)]
    found += ["known-secret-value" for v in known_values if len(v) >= 8 and v in text]
    return found


def assert_no_secrets(text: str, known_values: Iterable[str] = ()) -> None:
    """Fail if ``text`` contains a key-like string or one of ``known_values``."""
    found = find_secrets(text, known_values)
    if found:
        raise AssertionError(f"key-like string(s) in output: {', '.join(sorted(set(found)))}")


def redact(text: str, replacement: str = "[redacted]") -> str:
    """Replace every key-like string the patterns above recognise."""
    for _, pattern in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
