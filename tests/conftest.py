from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from verdictwise.pyenv import venv_interpreter

MakeRepo = Callable[[dict[str, str]], Path]


def write_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, body in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(body), encoding="utf-8")
    return root


@pytest.fixture
def make_repo(tmp_path: Path) -> MakeRepo:
    """Create a sample project in tmp_path/repo with the given files."""

    def make(files: dict[str, str]) -> Path:
        return write_repo(tmp_path / "repo", files)

    return make


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetExitCodeProcess.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


def proc_stat_says_dead(stat: str) -> bool:
    """True if a Linux /proc/<pid>/stat line shows a process that no longer runs.

    The state is the first field after the command name, which is in parentheses and may itself
    contain ")" or spaces, so split at the last ")". Z is a zombie (exited, not yet reaped), X
    (x on old kernels) is dead and being reaped. An empty line means the process went away while
    it was being read.
    """
    fields = stat.rpartition(")")[2].split()
    return not fields or fields[0] in ("Z", "X", "x")


# The one check of "is this process really running" for all tests; wait_dead polls it.
if sys.platform == "win32":

    def pid_alive(pid: int) -> bool:
        handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            _k32.CloseHandle(handle)

elif sys.platform.startswith("linux"):

    def pid_alive(pid: int) -> bool:
        # Only /proc, never kill(pid, 0): kill(0) succeeds for a zombie, and a zombie can be
        # reaped between two separate checks.
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):  # gone, or reaped while being read
            return False
        return not proc_stat_says_dead(stat)

else:  # macOS and other POSIX: no /proc; kill(0) is the available check (a zombie counts)

    def pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists, owned by someone else
        return True


def wait_dead(pid: int, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def _make_venv(path: Path, with_pytest: bool) -> Path:
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(path)],
        check=True,
        capture_output=True,
    )
    if with_pytest:
        # Make this environment's pytest importable without installing anything.
        site_dir = Path(pytest.__file__).resolve().parent.parent
        out = subprocess.run(
            [
                str(venv_interpreter(path)),
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        Path(out.stdout.strip(), "dev-site.pth").write_text(str(site_dir) + "\n", encoding="utf-8")
    return path


@pytest.fixture(scope="session")
def repo_with_dotvenv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A sample repo with .venv/ that can import pytest."""
    root = write_repo(
        tmp_path_factory.mktemp("dotvenv") / "repo",
        {"tests/test_ok.py": "def test_ok():\n    assert True\n"},
    )
    _make_venv(root / ".venv", with_pytest=True)
    return root


@pytest.fixture(scope="session")
def repo_with_bare_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A sample repo with venv/ that has no pytest."""
    root = write_repo(
        tmp_path_factory.mktemp("barevenv") / "repo",
        {"tests/test_ok.py": "def test_ok():\n    assert True\n"},
    )
    _make_venv(root / "venv", with_pytest=False)
    return root


def try_symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        if sys.platform == "win32" and is_dir:
            # Junctions need no privilege and escape a directory the same way.
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        pytest.skip(f"cannot create symlinks here: {exc}")
