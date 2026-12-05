"""Pick the tests to run for a change: siftwise's selection when it can be trusted, otherwise
the full suite. Never fewer tests when unsure.

siftwise's API (siftwise 0.4): ``POST {SIFTWISE_SERVER}/select`` with
``Authorization: Bearer {SIFTWISE_API_TOKEN}``. Its ``test_id`` is JUnit ``classname::name``,
not a pytest node ID, so verdictwise runs whole files: each selected pytest test's
``file_path`` plus ``python_files_run_whole``. That is more tests than siftwise picked, never
fewer.

The request carries what siftwise's own CLI sends for a laptop change: the changed and deleted
files (repo-root paths), the Python import graph (``affected_files``, built with siftwise's
own ``build_py_graph``, which only parses files with ``ast``) and ``.siftwise.toml``'s rules.

Security: the token is read from the environment only, sent only in the Authorization header
over HTTPS (or plain HTTP to loopback), and never logged, printed, put in an error or in the
Selection. Redirects are not followed, the response is size-capped, and its JSON is checked.
"""

from __future__ import annotations

import fnmatch
import http.client
import ipaddress
import json
import os
import posixpath
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NoReturn

from siftwise.cli import pygraph, repoconfig

from verdictwise import __version__
from verdictwise.changes import ChangeSet, ChangeStatus, FileStatus, origin_repo_name
from verdictwise.safety import UnsafeInputError, is_inside, resolve_repo, validate_node_id

# A change to any of these can change what any test does: run the full suite.
# Matched by file name, in any directory.
CONFIG_FILES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "uv.lock",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        ".python-version",
        ".siftwise.toml",
    }
)
CONFIG_FILE_GLOBS = ("requirements*.txt",)

ENV_SERVER = "SIFTWISE_SERVER"
ENV_TOKEN = "SIFTWISE_API_TOKEN"  # noqa: S105 - the variable's name, not a secret
ENV_REPO = "SIFTWISE_REPO"

DEFAULT_TIMEOUT_S = 30.0
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_PY_FILE_BYTES = 10 * 1024 * 1024  # a larger .py file: no import graph, full suite
MAX_CONFIG_BYTES = 1024 * 1024
_LOOPBACK_NAMES = frozenset({"localhost"})


@dataclass(frozen=True)
class SiftwiseInfo:
    """What siftwise said about its selection (it has no confidence field)."""

    mode: str
    reason: str
    selected_count: int
    total_known: int
    estimated_ms_total: float
    estimated_ms_would_run: float


@dataclass(frozen=True)
class Selection:
    mode: Literal["selected", "full"]
    reason: str
    node_ids: tuple[str, ...] = ()  # from siftwise, relative to repo_path; () for "full"
    also_added: tuple[str, ...] = ()  # test files the change added or modified
    siftwise_info: SiftwiseInfo | None = None
    notes: tuple[str, ...] = field(default=())

    def to_run(self) -> list[str] | None:
        """Node IDs for ``run_tests``: None runs the full suite."""
        if self.mode == "full":
            return None
        return list(dict.fromkeys([*self.node_ids, *self.also_added]))


@dataclass(frozen=True)
class _Config:
    server: str
    repo: str
    token: str = field(repr=False)


class _Full(Exception):
    """Fall back to the full suite with this reason."""


def _full(reason: str) -> NoReturn:
    raise _Full(reason)


def is_config_file(path: str) -> bool:
    name = posixpath.basename(path)
    return name in CONFIG_FILES or any(fnmatch.fnmatchcase(name, g) for g in CONFIG_FILE_GLOBS)


def is_test_file(path: str) -> bool:
    """pytest's default ``python_files``: ``test_*.py`` or ``*_test.py``."""
    name = posixpath.basename(path)
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


# ---- configuration ------------------------------------------------------------------------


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


def _config(repo: Path, environ: Mapping[str, str], git_timeout_s: float) -> _Config:
    server = environ.get(ENV_SERVER, "").strip()
    if not server:
        _full(f"siftwise not configured ({ENV_SERVER} not set)")
    try:
        base_url = check_server_url(server)
    except ValueError as exc:
        _full(f"siftwise not configured ({exc})")
    token = environ.get(ENV_TOKEN, "").strip()
    if not token:
        _full(f"siftwise not configured ({ENV_TOKEN} not set)")
    if any(ch in token for ch in "\r\n\x00"):
        _full(f"siftwise not configured ({ENV_TOKEN} contains a line break)")
    name = environ.get(ENV_REPO, "").strip()
    if not name:
        name = origin_repo_name(repo, env=environ, timeout_s=git_timeout_s) or ""
    if not name:
        _full(f"siftwise not configured (repo name unknown; set {ENV_REPO})")
    return _Config(server=base_url, repo=name, token=token)


# ---- what the request carries -------------------------------------------------------------


def _root_path(prefix: str, path: str) -> str:
    return f"{prefix}/{path}" if prefix else path


def _load_repo_config(repo: Path, changes: ChangeSet) -> repoconfig.RepoConfig:
    """``.siftwise.toml`` at the repo root, read size-capped and without leaving repo_path."""
    if changes.prefix:
        # siftwise reads it at the git top level, which is outside repo_path: not read.
        root_file = Path(changes.repo_root) / repoconfig.FILE_NAME
        if root_file.exists():
            _full(f"{repoconfig.FILE_NAME} is at the git root, outside repo_path; not read")
        return repoconfig.RepoConfig()
    path = repo / repoconfig.FILE_NAME
    if not path.exists() and not path.is_symlink():
        return repoconfig.RepoConfig()
    if not is_inside(path, repo):
        _full(f"{repoconfig.FILE_NAME} resolves outside the repo; not read")
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CONFIG_BYTES:
            _full(f"{repoconfig.FILE_NAME} is not a regular file under {MAX_CONFIG_BYTES} bytes")
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        _full(f"{repoconfig.FILE_NAME} could not be read")
    try:
        return repoconfig.loads_repo_config(content, repoconfig.FILE_NAME)
    except repoconfig.RepoConfigError as exc:
        _full(f"invalid {repoconfig.FILE_NAME} ({str(exc)[:200]})")


def _check_python_files(repo: Path) -> None:
    """``build_py_graph`` reads every ``.py`` file it walks to, following file symlinks.
    Walk the same tree first (same pruning, no directory symlinks) and refuse anything it
    must not read: a symlink resolving outside the repo, a non-regular file (a FIFO would
    block the read forever) or a huge file."""
    skipped = getattr(pygraph, "_skipped_dir", None)
    for dirpath, dirnames, filenames in os.walk(repo):
        directory = Path(dirpath)
        if skipped is not None:
            dirnames[:] = [d for d in dirnames if not skipped(directory / d)]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            full = directory / name
            rel = full.relative_to(repo).as_posix()
            if not is_inside(full, repo):
                _full(f"{rel} resolves outside the repo; the import graph was not built")
            try:
                st = full.stat()
            except OSError:
                continue  # a dangling symlink: build_py_graph skips unreadable files
            if not stat.S_ISREG(st.st_mode):
                _full(f"{rel} is not a regular file; the import graph was not built")
            if st.st_size > MAX_PY_FILE_BYTES:
                _full(f"{rel} is over {MAX_PY_FILE_BYTES} bytes; the import graph was not built")


def _affected_files(
    repo: Path, changes: ChangeSet, config: repoconfig.RepoConfig, changed: list[str]
) -> dict[str, list[str]]:
    """Test file -> changed modules it imports (repo-root paths), from siftwise's graph."""
    if not any(p.endswith(".py") for p in changed):
        return {}
    _check_python_files(repo)
    try:
        graph = pygraph.build_py_graph(repo, config.python_reexports)
        affected = graph.affected(changed)
    except (OSError, ValueError, RecursionError) as exc:
        _full(f"could not build the Python import graph ({type(exc).__name__})")
    prefix = changes.prefix
    return {
        _root_path(prefix, test): [_root_path(prefix, m) for m in modules]
        for test, modules in affected.items()
    }


def _request_body(
    name: str, repo: Path, changes: ChangeSet, config: repoconfig.RepoConfig
) -> dict[str, Any]:
    """The /select body, shaped as siftwise's CLI shapes a working-tree change: renames give
    both paths in ``changed_files`` and the old one in ``deleted_files``."""
    changed: list[str] = []
    deleted: list[str] = []
    for f in changes.files:
        if f.old_path:
            changed.append(f.old_path)
            deleted.append(f.old_path)
        changed.append(f.path)
        if f.status is FileStatus.DELETED:
            deleted.append(f.path)
    changed = list(dict.fromkeys(changed))
    affected = _affected_files(repo, changes, config, changed)
    prefix = changes.prefix
    return {
        "repo": name,
        "changed_files": [_root_path(prefix, p) for p in changed],
        "changed_files_known": True,
        "deleted_files": [_root_path(prefix, p) for p in dict.fromkeys(deleted)],
        "affected_files": affected,
        "depends": [{"tests": r.tests, "on": list(r.on)} for r in config.depends],
        "generated": list(config.generated),
        "always_run": list(config.always_run),
        "order": "default",
    }


# ---- HTTP ---------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises HTTPError with the 3xx status


def _post(config: _Config, body: dict[str, Any], timeout_s: float, max_bytes: int) -> object:
    url = f"{config.server}/select"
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
            _full(f"siftwise answered with a redirect (HTTP {code}); redirects are not followed")
        if code == 404:
            _full(f"no history for this repo (siftwise doesn't know {config.repo!r})")
        if code in (401, 403):
            _full(f"siftwise refused the token (HTTP {code})")
        _full(f"siftwise error (HTTP {code})")
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            _full("siftwise unreachable: timeout")
        _full(f"siftwise unreachable: {type(reason).__name__}")
    except TimeoutError:
        _full("siftwise unreachable: timeout")
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _full(f"siftwise unreachable: {type(exc).__name__}")
    if len(raw) > max_bytes:
        _full(f"siftwise's response is over {max_bytes} bytes")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        _full("siftwise sent a response that is not JSON")


# ---- response checks ----------------------------------------------------------------------


def _bad(what: str) -> NoReturn:
    _full(f"siftwise sent an unexpected response ({what})")


def _get(obj: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    if key not in obj:
        _bad(f"missing {key!r}")
    value = obj[key]
    if isinstance(value, bool) and bool not in (kind if isinstance(kind, tuple) else (kind,)):
        _bad(f"{key!r} has the wrong type")
    if not isinstance(value, kind):
        _bad(f"{key!r} has the wrong type")
    return value


@dataclass(frozen=True)
class _Test:
    runner: str | None
    file_path: str | None


@dataclass(frozen=True)
class _Response:
    info: SiftwiseInfo
    budget_limited: bool
    tests: tuple[_Test, ...]
    files_run_whole: tuple[str, ...]


def parse_response(data: object) -> _Response:
    """Check the fields verdictwise uses (types included); extra keys are ignored."""
    if not isinstance(data, dict):
        _bad("not a JSON object")
    mode = _get(data, "mode", str)
    if mode not in ("full", "selective"):
        _bad("'mode' is not 'full' or 'selective'")
    reason = _get(data, "reason", str)
    selected_count = _get(data, "selected_count", int)
    total_known = _get(data, "total_known", int)
    estimated = _get(data, "estimated_ms", dict)
    total_ms = _get(estimated, "total", (int, float))
    would_run_ms = _get(estimated, "would_run", (int, float))
    budget_limited = _get(data, "budget_limited", bool)
    whole = _get(data, "python_files_run_whole", list)
    if not all(isinstance(p, str) for p in whole):
        _bad("'python_files_run_whole' has the wrong type")
    tests: list[_Test] = []
    for item in _get(data, "tests", list):
        if not isinstance(item, dict):
            _bad("a test is not an object")
        _get(item, "test_id", str)
        runner = _get(item, "runner", (str, type(None)))
        file_path = _get(item, "file_path", (str, type(None)))
        tests.append(_Test(runner, file_path))
    info = SiftwiseInfo(
        mode=mode,
        reason=reason[:500],
        selected_count=selected_count,
        total_known=total_known,
        estimated_ms_total=float(total_ms),
        estimated_ms_would_run=float(would_run_ms),
    )
    return _Response(info, budget_limited, tuple(tests), tuple(whole))


# ---- the decision -------------------------------------------------------------------------


def _to_repo_path(repo: Path, prefix: str, root_path: str, notes: list[str]) -> str | None:
    """A siftwise repo-root path as a repo_path-relative, validated node ID, or None."""
    path = root_path.strip().replace("\\", "/")
    if prefix:
        if not path.startswith(prefix + "/"):
            notes.append(f"dropped {path!r}: outside repo_path")
            return None
        path = path[len(prefix) + 1 :]
    try:
        validate_node_id(repo, path)
    except UnsafeInputError as exc:
        notes.append(f"dropped a test file from siftwise: {exc}")
        return None
    if not (repo / path).is_file():
        notes.append(f"dropped {path!r}: it no longer exists")
        return None
    return path


def _also_added(repo: Path, changes: ChangeSet) -> tuple[str, ...]:
    out: list[str] = []
    for f in changes.files:
        if f.status is FileStatus.DELETED or not is_test_file(f.path):
            continue
        try:
            validate_node_id(repo, f.path)
        except UnsafeInputError:
            continue
        if (repo / f.path).is_file():
            out.append(f.path)
    return tuple(dict.fromkeys(out))


def select_tests(
    repo_path: str | os.PathLike[str],
    changes: ChangeSet,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> Selection:
    """Decide which tests to run for ``changes`` (from ``get_changes`` on the same repo).

    Raises UnsafeInputError for a bad repo path. Every other problem gives the full suite,
    with the reason.
    """
    repo = resolve_repo(repo_path)
    environ = os.environ if env is None else env
    try:
        return _select(repo, changes, environ, timeout_s, max_response_bytes)
    except _Full as exc:
        return Selection("full", str(exc))


def _select(
    repo: Path,
    changes: ChangeSet,
    environ: Mapping[str, str],
    timeout_s: float,
    max_bytes: int,
) -> Selection:
    if changes.status is not ChangeStatus.OK:
        _full(f"the change is unknown ({changes.reason})")
    configs = sorted(
        {f.path for f in changes.files if is_config_file(f.path)}
        | {f.old_path for f in changes.files if f.old_path and is_config_file(f.old_path)}
    )
    if configs:
        shown = ", ".join(configs[:5]) + (
            f" and {len(configs) - 5} more" if len(configs) > 5 else ""
        )
        _full(f"change touches config/build files: {shown}")
    if not changes.files:
        return Selection("selected", "no changes against the base")

    config = _config(repo, environ, timeout_s)
    repo_config = _load_repo_config(repo, changes)
    body = _request_body(config.repo, repo, changes, repo_config)
    response = parse_response(_post(config, body, timeout_s, max_bytes))
    info = response.info

    if info.mode == "full":
        _full(f"siftwise: {info.reason}" if info.reason else "siftwise chose the full suite")
    if response.budget_limited:
        _full("siftwise's selection is budget-limited (not a complete check)")

    notes: list[str] = []
    files: list[str] = []
    other_runners: set[str] = set()
    for test in response.tests:
        if test.runner is None:
            _full("siftwise selected a test with no known runner")
        if test.runner != "pytest":
            other_runners.add(test.runner)
            continue
        if not test.file_path:
            _full("siftwise selected a pytest test with no file path")
        files.append(test.file_path)
    files.extend(response.files_run_whole)
    if other_runners:
        notes.append(f"ignored non-pytest tests ({', '.join(sorted(other_runners))})")

    node_ids: list[str] = []
    for root_path in dict.fromkeys(files):
        rel = _to_repo_path(repo, changes.prefix, root_path, notes)
        if rel is not None:
            node_ids.append(rel)
    node_ids = list(dict.fromkeys(node_ids))

    if not node_ids and any(f.path.endswith(".py") for f in changes.files):
        _full("siftwise selected 0 tests for a change to Python files")
    also = tuple(p for p in _also_added(repo, changes) if p not in node_ids)
    reason = f"siftwise selected {len(node_ids)} test file(s): {info.reason}"
    return Selection(
        "selected",
        reason[:500],
        node_ids=tuple(node_ids),
        also_added=also,
        siftwise_info=info,
        notes=tuple(notes),
    )
