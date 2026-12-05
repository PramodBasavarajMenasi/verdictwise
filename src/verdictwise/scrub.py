"""Make untrusted text (test output, tracebacks, siftwise reasons) safe to hand to an agent.

Every string goes through the same steps, in this order:

1. ANSI escape sequences are removed (CSI, OSC and two-character escapes).
2. Control characters are removed (newlines kept where a block is allowed, tabs become
   spaces), and so are Unicode bidi overrides, which can make text read differently from what
   it is.
3. Secrets are redacted: the value of every environment variable whose name contains TOKEN,
   KEY, SECRET, PASSWORD or CREDENTIAL (8+ characters), plus key-like strings (leakcheck).
4. Paths from the user's machine are removed: inside the repo they become repo-relative
   (forward slashes); any other path (absolute, or relative with ``..`` leading out of the repo)
   becomes ``<abs>/<file name>``, so no folder name from the machine is shown. Under
   ``site-packages`` (or ``dist-packages``) the part from there on is kept, e.g.
   ``<abs>/site-packages/requests/api.py``, so the agent sees which library failed.
5. The length is capped.

Redaction comes before capping, so a cap can never cut a secret into a fragment that escapes it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from verdictwise.leakcheck import redact

REDACTED = "[redacted]"
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
MIN_SECRET_CHARS = 8

_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI: colours, cursor movement
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC: titles, hyperlinks
    r"|\x1b[@-Z\\-_]"  # two-character escapes
    r"|\x9b[0-?]*[ -/]*[@-~]"  # 8-bit CSI
)
# C0 and C1 controls except \t and \n (handled separately), DEL, and bidi controls.
_CONTROLS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f"  # C0/C1 controls (not \t, \n), DEL
    "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"  # bidi controls
)
_PATH_CHARS = r"[^\s'\"<>|:*?]"
_WIN_ABS = re.compile(rf"(?<![\w])[A-Za-z]:[\\/]{_PATH_CHARS}*")
_POSIX_ABS = re.compile(rf"(?<![\w.~<>/:\-])/{_PATH_CHARS}+")
_UP_AND_OUT = re.compile(rf"(?<![\w.])(?:\.\.[\\/])+{_PATH_CHARS}*")  # ../../x, ..\..\x


def secrets_from_env(env: Mapping[str, str]) -> tuple[str, ...]:
    """The values to redact, longest first (so a secret containing another goes first)."""
    values = {
        value
        for name, value in env.items()
        if SECRET_NAME.search(name) and len(value) >= MIN_SECRET_CHARS
    }
    return tuple(sorted(values, key=lambda v: (-len(v), v)))


def _prefix_pattern(path: str) -> re.Pattern[str] | None:
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    if not parts:
        return None
    lead = "/" if path.startswith(("/", "\\")) and not re.match(r"^[A-Za-z]:", path) else ""
    body = r"[\\/]+".join(re.escape(p) for p in parts)
    flags = re.IGNORECASE if os.name == "nt" else 0
    # The prefix must end at a separator or at the end of the path (``/repo`` is not ``/repo2``).
    return re.compile(
        rf"{re.escape(lead)}{body}(?:[\\/]+(?P<rest>{_PATH_CHARS}*))?(?!{_PATH_CHARS})", flags
    )


_PACKAGE_DIRS = frozenset({"site-packages", "dist-packages"})


def _outside(path: str) -> str:
    parts = [p for p in re.split(r"[\\/]+", path) if p and p != ".."]
    # Under site-packages, keep the part from there on: it names the library, not the machine.
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].lower() in _PACKAGE_DIRS:
            return "<abs>/" + "/".join(parts[i:])
    return f"<abs>/{parts[-1]}" if parts else "<abs>"


class Scrubber:
    def __init__(
        self,
        repo: str | os.PathLike[str] | None,
        env: Mapping[str, str],
        extra_secrets: Iterable[str] = (),
    ) -> None:
        self._secrets = tuple(
            sorted(
                set(secrets_from_env(env))
                | {s for s in extra_secrets if len(s) >= MIN_SECRET_CHARS},
                key=lambda v: (-len(v), v),
            )
        )
        forms = [os.fspath(repo), str(Path(repo).resolve())] if repo is not None else []
        # Longest first: one form of the repo path may contain another.
        self._repo_forms = [
            pattern
            for form in sorted(dict.fromkeys(forms), key=len, reverse=True)
            if (pattern := _prefix_pattern(form)) is not None
        ]

    # ---- steps ----

    def _paths(self, text: str) -> str:
        def relative(m: re.Match[str]) -> str:
            return (m.group("rest") or "").replace("\\", "/").strip("/") or "."

        for pattern in self._repo_forms:
            text = pattern.sub(relative, text)
        text = _WIN_ABS.sub(lambda m: _outside(m.group(0)), text)
        text = _POSIX_ABS.sub(lambda m: _outside(m.group(0)), text)
        return _UP_AND_OUT.sub(lambda m: _outside(m.group(0)), text)

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return redact(text, REDACTED)

    def _clean(self, text: str, keep_newlines: bool) -> str:
        text = _ANSI.sub("", text)
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
        text = _CONTROLS.sub("", text)
        if not keep_newlines:
            text = " ".join(text.split())
        return self._paths(self._redact(text))

    # ---- public ----

    def line(self, text: str, limit: int = 300) -> str:
        """One line: no newlines, at most ``limit`` characters."""
        return cap(self._clean(text, keep_newlines=False), limit)

    def first_line(self, text: str, limit: int = 300) -> str:
        cleaned = self._clean(text, keep_newlines=True)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        return cap(lines[0], limit) if lines else ""

    def block(self, text: str, max_lines: int = 15, line_limit: int = 300) -> str:
        """The last ``max_lines`` non-empty lines, each at most ``line_limit`` characters."""
        cleaned = self._clean(text, keep_newlines=True)
        lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
        kept = [cap(ln, line_limit) for ln in lines[-max_lines:]] if max_lines > 0 else []
        if len(lines) > len(kept) and kept:
            kept.insert(0, f"... ({len(lines) - len(kept)} earlier lines not shown)")
        return "\n".join(kept)

    def text(self, text: str, limit: int) -> str:
        """Newlines kept, at most ``limit`` characters (for text sent to siftwise)."""
        return cap(self._clean(text, keep_newlines=True).strip(), limit)


def cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."
