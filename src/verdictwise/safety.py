"""Input validation for anything that reaches a subprocess or the file system."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

# Characters that can never appear in a node ID we pass on. There is no shell, so shell
# metacharacters (| $ ; & spaces, brackets) are fine and do occur in parametrized IDs.
_FORBIDDEN_CHARS = ("\x00", "\n", "\r")


class UnsafeInputError(ValueError):
    """Raised when an input could escape the repo or be read as an option."""


def resolve_repo(repo_path: str | os.PathLike[str]) -> Path:
    """Resolve ``repo_path`` to an absolute, existing directory."""
    try:
        repo = Path(repo_path).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise UnsafeInputError(f"repo path does not exist: {os.fspath(repo_path)!r}") from exc
    if not repo.is_dir():
        raise UnsafeInputError(f"repo path is not a directory: {str(repo)!r}")
    return repo


def is_inside(path: Path, root: Path) -> bool:
    """True if ``path`` (after resolving symlinks) is ``root`` or below it.

    ``root`` must already be resolved.
    """
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == root or resolved.is_relative_to(root)


def check_inside(path: Path, root: Path, what: str) -> Path:
    """Return ``path`` resolved, or raise if it resolves outside ``root``."""
    if not is_inside(path, root):
        raise UnsafeInputError(f"{what} resolves outside the repo: {str(path)!r}")
    return path.resolve()


def validate_node_id(repo: Path, node_id: str) -> str:
    """Validate one pytest node ID against the resolved ``repo``; return it unchanged."""
    if not isinstance(node_id, str) or not node_id:
        raise UnsafeInputError("node ID must be a non-empty string")
    if node_id.startswith("-"):
        raise UnsafeInputError(f"node ID must not start with '-': {node_id!r}")
    for ch in _FORBIDDEN_CHARS:
        if ch in node_id:
            raise UnsafeInputError(f"node ID contains a forbidden character {ch!r}: {node_id!r}")
    file_part = node_id.split("::", 1)[0]
    if not file_part:
        raise UnsafeInputError(f"node ID has no file part: {node_id!r}")
    check_inside(repo / file_part, repo, f"node ID {node_id!r}")
    return node_id


def validate_node_ids(repo: Path, node_ids: Iterable[str]) -> list[str]:
    """Validate every node ID; raise on the first bad one."""
    return [validate_node_id(repo, n) for n in node_ids]
