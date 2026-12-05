"""The test helpers that decide whether a process is still running."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import pid_alive, proc_stat_says_dead, wait_dead

SLEEPER = [sys.executable, "-c", "import time; time.sleep(600)"]


def test_running_process_is_alive_and_killed_one_is_dead() -> None:
    proc = subprocess.Popen(SLEEPER)
    try:
        assert pid_alive(proc.pid)
        assert not wait_dead(proc.pid, timeout_s=0.3)
    finally:
        proc.kill()
        proc.wait()
    assert not pid_alive(proc.pid)
    assert wait_dead(proc.pid, timeout_s=1)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="zombies and /proc/<pid>/stat are Linux-only (Windows has neither; macOS has no /proc)",
)
def test_zombie_counts_as_dead_on_linux() -> None:
    # The child exits at once and its parent (this test) does not wait for it: a zombie.
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        stat = Path(f"/proc/{proc.pid}/stat")

        def state() -> str:
            return stat.read_text().rpartition(")")[2].split()[0]

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and state() != "Z":
            time.sleep(0.02)
        assert state() == "Z", "child never became a zombie"
        os.kill(proc.pid, 0)  # kill(0) still succeeds: the old check called this "alive"
        assert not pid_alive(proc.pid)
        assert wait_dead(proc.pid, timeout_s=0.5)
    finally:
        proc.wait()  # reap it
    assert not pid_alive(proc.pid)


@pytest.mark.parametrize(
    ("stat", "dead"),
    [
        ("1234 (python3) S 1 1234 1234 0 -1", False),
        ("1234 (python3) R 1 1234 1234 0 -1", False),
        ("1234 (python3) D 1 1234 1234 0 -1", False),
        ("1234 (python3) Z 1 1234 1234 0 -1", True),
        ("1234 (python3) X 1 1234 1234 0 -1", True),
        ("1234 (python3) x 1 1234 1234 0 -1", True),
        # The command name may contain ")" and spaces: the state follows the last ")".
        ("1234 (a) S (b) Z 1 1234 1234 0 -1", True),
        ("1234 (a) Z (b) S 1 1234 1234 0 -1", False),
        ("", True),  # the process went away while the file was being read
    ],
)
def test_proc_stat_state_parsing(stat: str, dead: bool) -> None:
    assert proc_stat_says_dead(stat) is dead
