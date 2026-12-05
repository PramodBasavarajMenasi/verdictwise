"""Run a subprocess with a time limit, capped output, and a whole-tree kill.

POSIX: the child starts in a new session; its process group is killed with SIGKILL.
Windows: the child is put in a Job Object with KILL_ON_JOB_CLOSE; the job is terminated.
In both cases the tree is killed when the run ends, so stray grandchildren don't outlive it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

_CHUNK = 64 * 1024


@dataclass(frozen=True)
class ProcResult:
    exit_code: int | None  # None when it was killed after the time limit
    timed_out: bool
    stdout: str  # last ``output_cap`` bytes, decoded
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


@dataclass(frozen=True)
class ProcBytesResult:
    exit_code: int | None  # None when it was killed after the time limit
    timed_out: bool
    stdout: bytes  # last ``output_cap`` bytes, raw
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


class _TailReader(threading.Thread):
    """Drain a pipe, keeping only the last ``cap`` bytes in memory."""

    def __init__(self, pipe: IO[bytes], cap: int) -> None:
        super().__init__(daemon=True)
        self._pipe = pipe
        self._cap = cap
        self.buf = bytearray()
        self.truncated = False

    def run(self) -> None:
        try:
            fd = self._pipe.fileno()
            while chunk := os.read(fd, _CHUNK):
                self.buf += chunk
                if len(self.buf) > self._cap:
                    del self.buf[: len(self.buf) - self._cap]
                    self.truncated = True
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError):
                self._pipe.close()


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    class _Tree:
        """A Job Object holding the child and everything it starts."""

        def __init__(self, proc: subprocess.Popen[bytes]) -> None:
            self._job = _k32.CreateJobObjectW(None, None)
            if not self._job:
                raise ctypes.WinError(ctypes.get_last_error())
            info = _ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _k32.SetInformationJobObject(
                self._job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                _k32.CloseHandle(self._job)
                raise ctypes.WinError(err)
            handle = _k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, proc.pid)
            if not handle:
                err = ctypes.get_last_error()
                _k32.CloseHandle(self._job)
                raise ctypes.WinError(err)
            try:
                if not _k32.AssignProcessToJobObject(self._job, handle):
                    err = ctypes.get_last_error()
                    _k32.CloseHandle(self._job)
                    raise ctypes.WinError(err)
            finally:
                _k32.CloseHandle(handle)

        def kill(self) -> None:
            if self._job:
                _k32.TerminateJobObject(self._job, 1)
                _k32.CloseHandle(self._job)  # KILL_ON_JOB_CLOSE: a second guarantee
                self._job = None

    def _popen_kwargs() -> dict[str, object]:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}

else:

    class _Tree:
        """The child's own process group (it is started in a new session)."""

        def __init__(self, proc: subprocess.Popen[bytes]) -> None:
            self._pgid: int | None = proc.pid  # session leader: pgid == pid

        def kill(self) -> None:
            if self._pgid is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self._pgid, signal.SIGKILL)
                self._pgid = None

    def _popen_kwargs() -> dict[str, object]:
        return {"start_new_session": True}


def run_bounded_bytes(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    output_cap: int,
    env: Mapping[str, str] | None = None,
) -> ProcBytesResult:
    """Run ``argv`` (never through a shell); kill the whole tree on timeout and at the end.

    Output is returned as raw bytes (last ``output_cap`` bytes of each stream).
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of strings")
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        **_popen_kwargs(),  # type: ignore[call-overload]
    )
    try:
        tree = _Tree(proc)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    if proc.stdout is None or proc.stderr is None:  # pragma: no cover - set by PIPE above
        raise RuntimeError("subprocess pipes were not created")
    out = _TailReader(proc.stdout, output_cap)
    err = _TailReader(proc.stderr, output_cap)
    out.start()
    err.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        tree.kill()  # also removes stragglers after a normal exit
        proc.wait()
        out.join(timeout=10)
        err.join(timeout=10)
    return ProcBytesResult(
        exit_code=None if timed_out else proc.returncode,
        timed_out=timed_out,
        stdout=bytes(out.buf),
        stderr=bytes(err.buf),
        stdout_truncated=out.truncated,
        stderr_truncated=err.truncated,
    )


def run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    output_cap: int,
    env: Mapping[str, str] | None = None,
) -> ProcResult:
    """Like :func:`run_bounded_bytes`, with output decoded as UTF-8 (errors replaced)."""
    r = run_bounded_bytes(argv, cwd=cwd, timeout_s=timeout_s, output_cap=output_cap, env=env)
    return ProcResult(
        exit_code=r.exit_code,
        timed_out=r.timed_out,
        stdout=r.stdout.decode("utf-8", errors="replace"),
        stderr=r.stderr.decode("utf-8", errors="replace"),
        stdout_truncated=r.stdout_truncated,
        stderr_truncated=r.stderr_truncated,
    )
