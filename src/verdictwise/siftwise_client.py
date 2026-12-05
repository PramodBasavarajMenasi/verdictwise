"""Talking to a siftwise server: configuration from the environment, and one JSON POST.

Used for ``/select`` (choosing tests) and ``/triage`` (is a failure already failing on main).

Security: the token is read from the environment only, sent only in the Authorization header
over HTTPS (or plain HTTP to loopback, never through a proxy), and never logged, printed or
put in an error. Redirects are not followed, the response is size-capped, and must be JSON.
Every problem raises ``SiftwiseUnavailable`` with a reason that contains neither the token
nor the server URL.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from verdictwise import __version__
from verdictwise.changes import origin_repo_name

ENV_SERVER = "SIFTWISE_SERVER"
ENV_TOKEN = "SIFTWISE_API_TOKEN"  # noqa: S105 - the variable's name, not a secret
ENV_REPO = "SIFTWISE_REPO"
ENV_VARIANT = "SIFTWISE_VARIANT"  # siftwise's own name for the CI matrix leg

DEFAULT_TIMEOUT_S = 30.0
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_LOOPBACK_NAMES = frozenset({"localhost"})


class SiftwiseUnavailable(Exception):
    """siftwise can't be used; ``str(exc)`` says why (never the token or the URL)."""


def _unavailable(reason: str) -> NoReturn:
    raise SiftwiseUnavailable(reason)


@dataclass(frozen=True)
class SiftwiseConfig:
    server: str
    repo: str
    token: str = field(repr=False)


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_server_url(url: str) -> str:
    """The base URL, or raise ValueError (the message never contains the URL)."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = parts.hostname or ""
        _ = parts.port  # raises for a bad port
    except ValueError as exc:
        raise ValueError(f"{ENV_SERVER} is not a valid URL") from exc
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"{ENV_SERVER} must not contain a user name or password")
    if parts.query or parts.fragment:
        raise ValueError(f"{ENV_SERVER} must not have a query or fragment")
    if not host:
        raise ValueError(f"{ENV_SERVER} has no host")
    if parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(host)):
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    raise ValueError(f"{ENV_SERVER} must use https (plain http only to localhost)")


def load_config(repo: Path, environ: Mapping[str, str], git_timeout_s: float) -> SiftwiseConfig:
    """siftwise's settings from the environment; the repo name falls back to ``origin``."""
    server = environ.get(ENV_SERVER, "").strip()
    if not server:
        _unavailable(f"siftwise not configured ({ENV_SERVER} not set)")
    try:
        base_url = check_server_url(server)
    except ValueError as exc:
        _unavailable(f"siftwise not configured ({exc})")
    token = environ.get(ENV_TOKEN, "").strip()
    if not token:
        _unavailable(f"siftwise not configured ({ENV_TOKEN} not set)")
    if any(ch in token for ch in "\r\n\x00"):
        _unavailable(f"siftwise not configured ({ENV_TOKEN} contains a line break)")
    name = environ.get(ENV_REPO, "").strip()
    if not name:
        name = origin_repo_name(repo, env=environ, timeout_s=git_timeout_s) or ""
    if not name:
        _unavailable(f"siftwise not configured (repo name unknown; set {ENV_REPO})")
    return SiftwiseConfig(server=base_url, repo=name, token=token)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises HTTPError with the 3xx status


def post_json(
    config: SiftwiseConfig, path: str, body: dict[str, Any], timeout_s: float, max_bytes: int
) -> object:
    """POST ``body`` as JSON to ``{server}{path}`` and return the decoded JSON answer."""
    url = f"{config.server}{path}"
    host = urllib.parse.urlsplit(url).hostname or ""
    handlers: list[urllib.request.BaseHandler] = [
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    ]
    if _is_loopback(host):
        handlers.append(urllib.request.ProxyHandler({}))  # never send loopback via a proxy
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(  # noqa: S310 - scheme checked in check_server_url
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"verdictwise/{__version__}",
            "Authorization": f"Bearer {config.token}",
        },
    )
    try:
        with opener.open(request, timeout=timeout_s) as response:
            raw = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if 300 <= code < 400:
            _unavailable(
                f"siftwise answered with a redirect (HTTP {code}); redirects are not followed"
            )
        if code == 404:
            _unavailable(f"no history for this repo (siftwise doesn't know {config.repo!r})")
        if code in (401, 403):
            _unavailable(f"siftwise refused the token (HTTP {code})")
        _unavailable(f"siftwise error (HTTP {code})")
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            _unavailable("siftwise unreachable: timeout")
        _unavailable(f"siftwise unreachable: {type(reason).__name__}")
    except TimeoutError:
        _unavailable("siftwise unreachable: timeout")
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _unavailable(f"siftwise unreachable: {type(exc).__name__}")
    if len(raw) > max_bytes:
        _unavailable(f"siftwise's response is over {max_bytes} bytes")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        _unavailable("siftwise sent a response that is not JSON")


def get_field(obj: Mapping[str, Any], key: str, kind: type | tuple[type, ...], what: str) -> Any:
    """``obj[key]`` if present with type ``kind`` (a bool is never an int here), else raise."""
    if key not in obj:
        _unavailable(f"siftwise sent an unexpected {what} (missing {key!r})")
    value = obj[key]
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if (isinstance(value, bool) and bool not in kinds) or not isinstance(value, kinds):
        _unavailable(f"siftwise sent an unexpected {what} ({key!r} has the wrong type)")
    return value
