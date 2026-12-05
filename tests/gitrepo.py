"""Temporary git repos for tests, isolated from the user's git settings."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def isolated_git_env(home: Path) -> dict[str, str]:
    """An environment where git sees no user or system config."""
    home.mkdir(parents=True, exist_ok=True)
    global_cfg = home / "empty-gitconfig"
    global_cfg.write_text("", encoding="utf-8")
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "COMSPEC", "PATHEXT")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "GIT_CONFIG_GLOBAL": str(global_cfg),
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(home.parent),
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


class GitRepo:
    """A git repo under tmp_path; ``git()`` runs with an isolated config and a fixed identity."""

    def __init__(
        self, path: Path, env: dict[str, str], branch: str = "main", *, init: bool = True
    ) -> None:
        self.path = path
        self.env = env
        path.mkdir(parents=True, exist_ok=True)
        if init:
            self.git("-c", f"init.defaultBranch={branch}", "init", "-q")

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        exe = shutil.which("git", path=self.env["PATH"])
        assert exe is not None, "git is needed for these tests"
        return subprocess.run(
            [
                exe,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.autocrlf=false",
                *args,
            ],
            cwd=self.path,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=check,
        )

    def write(self, rel: str, text: str | bytes) -> Path:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            target.write_bytes(text)
        else:
            target.write_bytes(text.encode("utf-8"))
        return target

    def commit_all(self, message: str = "commit") -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)


def lines(n: int, prefix: str = "line") -> str:
    return "".join(f"{prefix} {i}\n" for i in range(1, n + 1))
