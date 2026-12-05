"""Run pytest node IDs in the user's environment and read the results from JUnit XML."""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

from verdictwise.junit import NODEID_PROPERTY, JUnitError, Outcome, TestResult, read_junit_file
from verdictwise.procs import run_bounded
from verdictwise.pyenv import PythonChoice, PythonUnavailable, resolve_python
from verdictwise.safety import resolve_repo, validate_node_ids

PLUGIN_MODULE = "verdictwise_nodeid_plugin"

# Loaded into the user's pytest (from our private temp dir) to record each test's exact node ID
# in the JUnit XML, so re-runs use the real ID rather than one rebuilt from classname.
_PLUGIN_SOURCE = f"""\
def pytest_collection_modifyitems(items):
    for item in items:
        item.user_properties.append(({NODEID_PROPERTY!r}, item.nodeid))
"""

_PROBE = "import sys, pytest; sys.stdout.write(pytest.__version__)"

# pytest exit codes: 0 ok, 1 tests failed (with --continue-on-collection-errors this includes
# files that failed to import), 2 interrupted, 3 internal error, 4 usage error, 5 no tests.
_EXIT_INTERRUPTED = 2
_EXIT_INTERNAL_ERROR = 3
_EXIT_USAGE_ERROR = 4
_EXIT_NO_TESTS = 5


class RunStatus(StrEnum):
    COMPLETED = "completed"  # pytest ran and its results were read
    TIMED_OUT = "timed_out"
    NO_TESTS = "no_tests"
    UNKNOWN = "unknown"  # see ``reason``; never a regression


@dataclass(frozen=True)
class Limits:
    output_bytes: int = 1024 * 1024  # per stream, last N bytes kept
    xml_bytes: int = 50 * 1024 * 1024
    message_chars: int = 2_000
    traceback_chars: int = 20_000
    probe_timeout_s: float = 60.0


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    reason: str = ""
    tests: tuple[TestResult, ...] = ()
    python: PythonChoice | None = None
    pytest_version: str = ""
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output_truncated: bool = False
    selected: tuple[str, ...] = field(default=())  # the node IDs run; () for the full suite
    full_suite: bool = False  # pytest ran with no node IDs (its own config decides)
    duration_s: float = 0.0  # wall time of the pytest process (not the import check)

    @property
    def collection_errors(self) -> tuple[str, ...]:
        """Files that could not be imported; such a run is never a clean pass."""
        return tuple(t.node_id for t in self.tests if t.collection_error)

    def count(self, outcome: Outcome) -> int:
        return sum(1 for t in self.tests if t.outcome is outcome)


def _child_env(base: Mapping[str, str], plugin_dir: Path) -> dict[str, str]:
    env = dict(base)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(plugin_dir) + (os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # no __pycache__ written into the user's repo
    return env


def _last_line(text: str) -> str:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    return lines[-1].strip() if lines else ""


def run_tests(
    repo_path: str | os.PathLike[str],
    node_ids: Sequence[str] | None = None,
    *,
    timeout_s: float = 600.0,
    python: str | None = None,
    env: Mapping[str, str] | None = None,
    limits: Limits = Limits(),
    check_pytest: bool = True,
) -> RunResult:
    """Run ``node_ids`` with pytest in the repo's environment; ``None`` runs the full suite
    (pytest with no node IDs: its own testpaths and config decide). An empty list is an error,
    so an empty selection can never silently become a full run.

    Raises UnsafeInputError for a bad repo path or node ID. Every other problem is returned
    as a RunResult with status UNKNOWN or TIMED_OUT and a reason.

    ``check_pytest=False`` skips the check that pytest imports (``pytest_version`` is then "");
    re-runs use it because the first run with the same Python already did the check.
    """
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    repo = resolve_repo(repo_path)
    if node_ids is not None and isinstance(node_ids, str):
        raise TypeError("node_ids must be a sequence of node IDs, not a string")
    if node_ids is not None and len(node_ids) == 0:
        raise ValueError("node_ids is empty: pass None to run the full suite")
    full = node_ids is None
    ids = () if node_ids is None else tuple(validate_node_ids(repo, node_ids))
    base_env = os.environ if env is None else env

    try:
        choice = resolve_python(repo, python, base_env)
    except PythonUnavailable as exc:
        return RunResult(RunStatus.UNKNOWN, reason=str(exc), selected=ids, full_suite=full)

    with tempfile.TemporaryDirectory(prefix="verdictwise-", ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        tmp_dir.chmod(0o700)  # mkdtemp already does this on POSIX; keep it explicit
        plugin_dir = tmp_dir / "plugin"
        plugin_dir.mkdir(mode=0o700)
        (plugin_dir / f"{PLUGIN_MODULE}.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
        child_env = _child_env(base_env, plugin_dir)

        pytest_version = ""
        if check_pytest:
            probe = run_bounded(
                [str(choice.path), "-c", _PROBE],
                cwd=repo,
                timeout_s=limits.probe_timeout_s,
                output_cap=64 * 1024,
                env=child_env,
            )
            if probe.timed_out or probe.exit_code != 0:
                detail = "timed out" if probe.timed_out else _last_line(probe.stderr) or "no output"
                return RunResult(
                    RunStatus.UNKNOWN,
                    reason=(
                        f"pytest cannot be imported by {choice.path} ({choice.why}): {detail}; "
                        "install pytest in that environment or pass --python"
                    ),
                    python=choice,
                    selected=ids,
                    full_suite=full,
                )
            pytest_version = probe.stdout.strip()

        xml_path = tmp_dir / "junit.xml"
        argv = [
            str(choice.path),
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",  # don't write .pytest_cache into the user's repo
            "-p",
            PLUGIN_MODULE,
            f"--rootdir={repo}",
            f"--junitxml={xml_path}",
            "-o",
            "junit_family=xunit1",
            # One file that fails to import must not hide the other files' results.
            "--continue-on-collection-errors",
            "-q",
            "--",
            *ids,
        ]
        started = time.monotonic()
        proc = run_bounded(
            argv,
            cwd=repo,
            timeout_s=timeout_s,
            output_cap=limits.output_bytes,
            env=child_env,
        )
        base = RunResult(
            RunStatus.COMPLETED,
            python=choice,
            pytest_version=pytest_version,
            exit_code=proc.exit_code,
            stdout=proc.stdout,
            stderr=proc.stderr,
            output_truncated=proc.stdout_truncated or proc.stderr_truncated,
            selected=ids,
            full_suite=full,
            duration_s=time.monotonic() - started,
        )
        if proc.timed_out:
            return replace(
                base,
                status=RunStatus.TIMED_OUT,
                reason=(
                    f"pytest did not finish within {timeout_s:g}s; "
                    "its whole process tree was killed"
                ),
            )
        if proc.exit_code in (_EXIT_INTERNAL_ERROR, _EXIT_USAGE_ERROR):
            kind = "internal error" if proc.exit_code == _EXIT_INTERNAL_ERROR else "usage error"
            detail = _last_line(proc.stderr) or _last_line(proc.stdout) or "no output"
            return replace(
                base,
                status=RunStatus.UNKNOWN,
                reason=f"pytest stopped with an {kind} (exit {proc.exit_code}): {detail}",
            )
        if proc.exit_code == _EXIT_INTERRUPTED:
            # pytest.exit(), KeyboardInterrupt and the like: the results are partial, so the
            # tests that never ran must not look like a pass.
            detail = _last_line(proc.stdout) or _last_line(proc.stderr) or "no output"
            return replace(
                base,
                status=RunStatus.UNKNOWN,
                reason=f"pytest was interrupted (exit 2), results are partial: {detail}",
            )
        if proc.exit_code == _EXIT_NO_TESTS:
            return replace(base, status=RunStatus.NO_TESTS, reason="pytest collected no tests")
        try:
            tests = read_junit_file(
                xml_path,
                max_bytes=limits.xml_bytes,
                message_chars=limits.message_chars,
                traceback_chars=limits.traceback_chars,
            )
        except JUnitError as exc:
            return replace(base, status=RunStatus.UNKNOWN, reason=str(exc))
        return replace(base, tests=tuple(tests))
