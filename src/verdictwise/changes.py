"""Read the change: what differs from the base branch (committed + uncommitted + untracked).

Git is run only through :mod:`verdictwise.procs` (argument lists, timeouts, capped output,
whole-tree kill) and hardened so a repo's own config can't make us run its commands:
fsmonitor, external diff, textconv, pager and the repo's own clean filters are all turned off.
Nothing is written into the user's repo (no optional locks, so no index refresh).
"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal

from verdictwise.procs import run_bounded_bytes
from verdictwise.safety import UnsafeInputError, find_executable, is_inside, resolve_repo

AUTO_BASES = ("main", "master", "origin/main", "origin/master")
MIN_GIT = (2, 30)  # rev-parse --end-of-options

DEFAULT_CALL_TIMEOUT_S = 60.0
DEFAULT_TOTAL_TIMEOUT_S = 180.0
DEFAULT_OUTPUT_CAP = 32 * 1024 * 1024
MAX_UNTRACKED_FILES = 2000
UNTRACKED_READ_CAP = 2 * 1024 * 1024
_BINARY_SNIFF = 8000  # same window git uses
_MAX_REF_LEN = 256

# Always passed, before the subcommand.
GIT_HARDENING = (
    "--no-pager",
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.quotepath=off",
    "-c",
    "diff.external=",
    "-c",
    "diff.submodule=short",
)
# Always passed to `git diff`.
DIFF_FLAGS = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--ignore-submodules=dirty",
    "-M",
)
# Removed from git's environment: they would point git at another repo, index or diff tool.
_ENV_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
    "GIT_PAGER",
)

LineRange = tuple[int, int]


class ChangeStatus(StrEnum):
    OK = "ok"
    UNKNOWN = "unknown"


class FileStatus(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"
    UNTRACKED = "untracked"


@dataclass(frozen=True)
class ChangedFile:
    path: str  # relative to repo_path, forward slashes
    status: FileStatus
    old_path: str | None = None  # renames only
    binary: bool = False
    # Inclusive, 1-based ranges. On the new side, except for deleted files (lines_side="old").
    changed_lines: tuple[LineRange, ...] = ()
    lines_side: Literal["new", "old"] = "new"
    # New-side line after which lines were deleted (0 = at the top of the file).
    deleted_after: tuple[int, ...] = ()
    # False when the lines could not be read (binary, too large, symlink, submodule, ...).
    lines_known: bool = True


@dataclass(frozen=True)
class ChangeSet:
    status: ChangeStatus
    reason: str = ""
    base_ref: str = ""
    base_source: Literal["given", "auto", ""] = ""
    merge_base: str = ""
    head: str = ""
    repo_root: str = ""  # the git top-level directory
    prefix: str = ""  # repo_path relative to repo_root, forward slashes ("" at the root)
    files: tuple[ChangedFile, ...] = ()
    notes: tuple[str, ...] = field(default=())


class _Unknown(Exception):
    """Stop and return an ``unknown`` ChangeSet with this reason."""


def validate_ref(ref: str) -> str:
    """Refuse refs that could be read as options or break line-based output."""
    if not isinstance(ref, str) or not ref:
        raise UnsafeInputError("ref must be a non-empty string")
    if ref.startswith("-"):
        raise UnsafeInputError(f"ref must not start with '-': {ref!r}")
    if any(ch in ref for ch in ("\x00", "\n", "\r")):
        raise UnsafeInputError(f"ref contains a forbidden character: {ref!r}")
    if len(ref) > _MAX_REF_LEN:
        raise UnsafeInputError(f"ref is longer than {_MAX_REF_LEN} characters")
    return ref


def _decode(raw: bytes) -> str:
    return os.fsdecode(raw)


def _last_line(raw: bytes, limit: int = 300) -> str:
    lines = [ln.strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return lines[-1][:limit] if lines else ""


class _Git:
    def __init__(
        self,
        git: Path,
        cwd: Path,
        env: Mapping[str, str],
        call_timeout_s: float,
        deadline: float,
        output_cap: int,
    ) -> None:
        self._git = git
        self._cwd = cwd
        self._env = {k: v for k, v in env.items() if k.upper() not in _ENV_DROP}
        self._env["GIT_OPTIONAL_LOCKS"] = "0"
        self._env["GIT_TERMINAL_PROMPT"] = "0"
        self._env["LC_ALL"] = "C"
        self._env["LANGUAGE"] = "C"
        self._call_timeout_s = call_timeout_s
        self._deadline = deadline
        self._cap = output_cap
        self.extra_config: list[str] = []

    def run(self, *args: str, ok_codes: Sequence[int] = (0,)) -> tuple[int, bytes, bytes]:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise _Unknown("reading the change took longer than the total time budget")
        timeout = min(self._call_timeout_s, remaining)
        argv = [str(self._git), *GIT_HARDENING, *self.extra_config, *args]
        r = run_bounded_bytes(
            argv, cwd=self._cwd, timeout_s=timeout, output_cap=self._cap, env=self._env
        )
        sub = args[0] if args else "git"
        if r.timed_out:
            raise _Unknown(f"git {sub} timed out after {timeout:.3g}s")
        if r.stdout_truncated:
            raise _Unknown(f"git {sub} output is over the {self._cap}-byte cap")
        if r.exit_code is None or r.exit_code not in ok_codes:
            detail = _last_line(r.stderr) or f"exit {r.exit_code}"
            if "not a git repository" in detail.lower():
                raise _Unknown("not a git repository")
            raise _Unknown(f"git {sub} failed: {detail}")
        return r.exit_code, r.stdout, r.stderr


def _check_version(git: _Git) -> None:
    _, out, _ = git.run("version")
    m = re.search(rb"(\d+)\.(\d+)", out)
    if not m:
        raise _Unknown(f"could not read the git version from {_last_line(out)!r}")
    version = (int(m.group(1)), int(m.group(2)))
    if version < MIN_GIT:
        need = ".".join(map(str, MIN_GIT))
        raise _Unknown(f"git {version[0]}.{version[1]} is too old; verdictwise needs {need}+")


def _rev(git: _Git, ref: str) -> str | None:
    code, out, _ = git.run(
        "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", ok_codes=(0, 1)
    )
    if code != 0:
        return None
    sha = out.decode("ascii", errors="replace").strip()
    return sha if re.fullmatch(r"[0-9a-f]{40,64}", sha) else None


def _local_filters(git: _Git) -> list[str]:
    """Names of filter drivers defined in the repo's own config (local and worktree)."""
    names: set[str] = set()
    for scope in ("--local", "--worktree"):
        code, out, _ = git.run(
            "config", scope, "--includes", "-z", "--get-regexp", r"^filter\.", ok_codes=(0, 1, 128)
        )
        if code != 0:
            continue
        for entry in out.split(b"\0"):
            if not entry:
                continue
            key = _decode(entry.split(b"\n", 1)[0])
            body = key[len("filter.") :]
            name = body.rsplit(".", 1)[0] if "." in body else ""
            if name:
                names.add(name)
    return sorted(names)


@dataclass
class _Entry:
    status: FileStatus
    path: str
    old_path: str | None
    submodule: bool


def _parse_raw(out: bytes) -> list[_Entry]:
    """Parse ``git diff --raw -z``."""
    tokens = out.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    entries: list[_Entry] = []
    i = 0
    while i < len(tokens):
        meta = tokens[i]
        if not meta.startswith(b":"):
            raise _Unknown("unexpected git diff --raw output")
        fields = meta[1:].split(b" ")
        if len(fields) != 5:
            raise _Unknown("unexpected git diff --raw output")
        old_mode, new_mode, _, _, code = fields
        letter = code[:1].decode("ascii", errors="replace")
        i += 1
        if letter in ("R", "C"):
            old, new = _decode(tokens[i]), _decode(tokens[i + 1])
            i += 2
        else:
            old, new = None, _decode(tokens[i])
            i += 1
        if letter == "U":
            raise _Unknown("a merge is in progress (unmerged paths); finish or abort it first")
        status = {
            "A": FileStatus.ADDED,
            "C": FileStatus.ADDED,
            "D": FileStatus.DELETED,
            "R": FileStatus.RENAMED,
        }.get(letter, FileStatus.MODIFIED)  # M, T (type change)
        if letter == "C":
            old = None
        submodule = b"160000" in (old_mode, new_mode)
        entries.append(_Entry(status, new, old, submodule))
    return entries


def _parse_numstat_binary(out: bytes) -> list[bool]:
    """Parse ``git diff --numstat -z`` into a per-file 'is binary' list, in output order."""
    tokens = out.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    flags: list[bool] = []
    i = 0
    while i < len(tokens):
        parts = tokens[i].split(b"\t", 2)
        if len(parts) != 3:
            raise _Unknown("unexpected git diff --numstat output")
        flags.append(parts[0] == b"-" and parts[1] == b"-")
        # A rename/copy has an empty path field followed by old and new paths.
        i += 3 if parts[2] == b"" else 1
    return flags


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class _Hunks:
    new: list[LineRange] = field(default_factory=list)
    old: list[LineRange] = field(default_factory=list)
    deleted_after: list[int] = field(default_factory=list)


def _parse_patch(out: bytes) -> list[_Hunks]:
    """Per-file hunk ranges from ``git diff --unified=0``, in output order.

    Only headers are read. Body lines always start with '+', '-', ' ' or '\\', so a line
    starting with ``diff --git`` or ``@@ -`` is always a header.
    """
    files: list[_Hunks] = []
    for line in out.split(b"\n"):
        if line.startswith(b"diff --git "):
            files.append(_Hunks())
            continue
        if line.startswith((b"diff --cc ", b"diff --combined ")):
            raise _Unknown("a merge is in progress (combined diff); finish or abort it first")
        m = _HUNK.match(line)
        if not m:
            continue
        if not files:
            raise _Unknown("unexpected git diff patch output")
        old_start, old_len, new_start, new_len = (
            int(m.group(1)),
            int(m.group(2) or 1),
            int(m.group(3)),
            int(m.group(4) or 1),
        )
        h = files[-1]
        if old_len > 0:
            h.old.append((old_start, old_start + old_len - 1))
        if new_len > 0:
            h.new.append((new_start, new_start + new_len - 1))
        else:
            h.deleted_after.append(new_start)
    return files


def _read_untracked(repo: Path, rel: str, notes: list[str]) -> ChangedFile | None:
    full = repo / rel
    if rel.endswith("/"):
        # A nested repository (or other directory git won't descend into).
        notes.append(f"untracked directory {rel!r} (nested repository?) listed without lines")
        return ChangedFile(rel.rstrip("/"), FileStatus.UNTRACKED, lines_known=False)
    if not is_inside(full, repo):
        notes.append(f"skipped untracked {rel!r}: it resolves outside the repo")
        return None
    try:
        st = full.lstat()
    except OSError:
        notes.append(f"skipped untracked {rel!r}: it disappeared while reading")
        return None
    if not stat.S_ISREG(st.st_mode):
        # Symlinks (not followed), FIFOs (opening one could block), devices, ...
        return ChangedFile(rel, FileStatus.UNTRACKED, lines_known=False)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(full, flags)
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(UNTRACKED_READ_CAP + 1)
    except OSError:
        notes.append(f"untracked {rel!r} could not be read; lines unknown")
        return ChangedFile(rel, FileStatus.UNTRACKED, lines_known=False)
    binary = b"\0" in data[:_BINARY_SNIFF]
    if binary:
        return ChangedFile(rel, FileStatus.UNTRACKED, binary=True, lines_known=False)
    if len(data) > UNTRACKED_READ_CAP:
        notes.append(f"untracked {rel!r} is over {UNTRACKED_READ_CAP} bytes; lines unknown")
        return ChangedFile(rel, FileStatus.UNTRACKED, lines_known=False)
    count = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    lines: tuple[LineRange, ...] = ((1, count),) if count else ()
    return ChangedFile(rel, FileStatus.UNTRACKED, changed_lines=lines)


def _open_git(
    repo: Path,
    environ: Mapping[str, str],
    call_timeout_s: float,
    total_timeout_s: float,
    output_cap: int,
) -> _Git:
    """A hardened git runner for ``repo`` (git found safely on PATH, version checked)."""
    deadline = time.monotonic() + total_timeout_s
    try:
        git_path = find_executable("git", repo, environ.get("PATH", ""))
    except UnsafeInputError as exc:
        raise _Unknown(str(exc)) from exc
    if git_path is None:
        raise _Unknown("git is not installed (not found on PATH)")
    git = _Git(git_path, repo, environ, call_timeout_s, deadline, output_cap)
    _check_version(git)
    return git


# siftwise's own rule (siftwise/cli/main.py ``_REMOTE_REPO``), so both name the repo the same.
_REMOTE_REPO = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/*$")
_REPO_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")


def origin_repo_name(
    repo_path: str | os.PathLike[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 30.0,
) -> str | None:
    """``owner/name`` from the ``origin`` remote's URL, or None.

    Read-only (``git config --get remote.origin.url``). The URL can hold credentials
    (``https://user:token@host/...``): only ``owner/name`` leaves this function, and the URL
    is never stored, logged or put in an error.
    """
    repo = resolve_repo(repo_path)
    environ = os.environ if env is None else env
    try:
        git = _open_git(repo, environ, timeout_s, timeout_s, 64 * 1024)
        code, out, _ = git.run("config", "--get", "remote.origin.url", ok_codes=(0, 1))
    except _Unknown:
        return None
    if code != 0:
        return None
    match = _REMOTE_REPO.search(out.decode("utf-8", errors="replace").strip())
    del out
    if not match:
        return None
    name = match.group(1)
    # Only a plain owner/name: never anything that could carry part of a credential.
    return name if _REPO_NAME.fullmatch(name) and "@" not in name else None


def get_changes(
    repo_path: str | os.PathLike[str],
    base: str | None = None,
    *,
    call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
    output_cap: int = DEFAULT_OUTPUT_CAP,
    max_untracked: int = MAX_UNTRACKED_FILES,
    env: Mapping[str, str] | None = None,
) -> ChangeSet:
    """What changed compared to the base: committed since the merge base, plus uncommitted
    (staged and unstaged), plus untracked files that are not ignored.

    Raises UnsafeInputError for a bad repo path or an unsafe ``base``. Every other problem
    gives a ChangeSet with status UNKNOWN and a reason; it never guesses.
    """
    repo = resolve_repo(repo_path)
    if base is not None:
        validate_ref(base)
    if call_timeout_s <= 0 or total_timeout_s <= 0:
        raise ValueError("timeouts must be positive")
    environ = os.environ if env is None else env
    try:
        return _get_changes(
            repo, base, call_timeout_s, total_timeout_s, output_cap, max_untracked, environ
        )
    except _Unknown as exc:
        return ChangeSet(ChangeStatus.UNKNOWN, reason=str(exc))


def _get_changes(
    repo: Path,
    base: str | None,
    call_timeout_s: float,
    total_timeout_s: float,
    output_cap: int,
    max_untracked: int,
    environ: Mapping[str, str],
) -> ChangeSet:
    git = _open_git(repo, environ, call_timeout_s, total_timeout_s, output_cap)
    notes: list[str] = []
    _, out, _ = git.run("rev-parse", "--show-toplevel", "--is-shallow-repository")
    lines = out.split(b"\n")
    if len(lines) < 2:
        raise _Unknown("unexpected git rev-parse output")
    root = Path(_decode(lines[0])).resolve()
    shallow = lines[1].strip() == b"true"
    if not (repo == root or repo.is_relative_to(root)):
        raise _Unknown("the git work tree is not the repo path or a parent of it")
    prefix = repo.relative_to(root).as_posix() if repo != root else ""
    if prefix:
        notes.append(
            f"repo path is the subdirectory {prefix!r} of the git repo: only changes inside it "
            "are listed, with paths relative to it"
        )

    filters = _local_filters(git)
    for name in filters:
        if "=" in name:
            raise _Unknown(f"repo config defines filter {name!r}; refusing to run it")
        for var in ("clean", "smudge", "process"):
            git.extra_config += ["-c", f"filter.{name}.{var}="]
        git.extra_config += ["-c", f"filter.{name}.required=false"]
    if filters:
        notes.append(f"repo config filters not run: {', '.join(filters)}")

    head = _rev(git, "HEAD")
    if head is None:
        raise _Unknown("HEAD has no commits yet")

    source: Literal["given", "auto"]
    if base is not None:
        base_sha = _rev(git, base)
        if base_sha is None:
            raise _Unknown(f"base {base!r} not found")
        base_ref, source = base, "given"
    else:
        for candidate in AUTO_BASES:
            base_sha = _rev(git, candidate)
            if base_sha is not None:
                base_ref, source = candidate, "auto"
                break
        else:
            raise _Unknown(
                f"no base branch found (tried {', '.join(AUTO_BASES)}); pass the base explicitly"
            )

    code, out, _ = git.run("merge-base", base_sha, head, ok_codes=(0, 1))
    merge_base = out.decode("ascii", errors="replace").strip()
    if code != 0 or not merge_base:
        if shallow:
            raise _Unknown(
                f"no merge base between {base_ref!r} and HEAD "
                "(shallow clone? run git fetch --unshallow)"
            )
        raise _Unknown(f"no merge base between {base_ref!r} and HEAD (no common history)")

    rel = ("--relative",) if prefix else ()
    _, raw_out, _ = git.run("diff", *DIFF_FLAGS, *rel, "--raw", "-z", merge_base, "--")
    _, num_out, _ = git.run("diff", *DIFF_FLAGS, *rel, "--numstat", "-z", merge_base, "--")
    _, patch_out, _ = git.run("diff", *DIFF_FLAGS, *rel, "--unified=0", merge_base, "--")
    entries = _parse_raw(raw_out)
    binary = _parse_numstat_binary(num_out)
    hunks = _parse_patch(patch_out)
    if not (len(entries) == len(binary) == len(hunks)):
        raise _Unknown(
            f"git diff outputs disagree ({len(entries)} files, {len(binary)} numstat entries, "
            f"{len(hunks)} patches)"
        )

    files: list[ChangedFile] = []
    for entry, is_binary, h in zip(entries, binary, hunks, strict=True):
        escaped = [p for p in (entry.path, entry.old_path) if p and not is_inside(repo / p, repo)]
        if escaped:
            notes.append(f"skipped {entry.path!r}: it resolves outside the repo")
            continue
        if entry.submodule:
            files.append(ChangedFile(entry.path, entry.status, entry.old_path, lines_known=False))
            continue
        if entry.status is FileStatus.DELETED:
            files.append(
                ChangedFile(
                    entry.path,
                    entry.status,
                    binary=is_binary,
                    changed_lines=tuple(h.old),
                    lines_side="old",
                    lines_known=not is_binary,
                )
            )
            continue
        files.append(
            ChangedFile(
                entry.path,
                entry.status,
                entry.old_path,
                binary=is_binary,
                changed_lines=tuple(h.new),
                deleted_after=tuple(h.deleted_after),
                lines_known=not is_binary,
            )
        )

    _, ls_out, _ = git.run("ls-files", "-z", "--others", "--exclude-standard")
    untracked = [_decode(p) for p in ls_out.split(b"\0") if p]
    if len(untracked) > max_untracked:
        raise _Unknown(
            f"too many untracked files ({len(untracked)}); add them to .gitignore (e.g. a venv)"
        )
    for path in untracked:
        changed = _read_untracked(repo, path, notes)
        if changed is not None:
            files.append(changed)

    return ChangeSet(
        ChangeStatus.OK,
        base_ref=base_ref,
        base_source=source,
        merge_base=merge_base,
        head=head,
        repo_root=str(root),
        prefix=prefix,
        files=tuple(files),
        notes=tuple(notes),
    )
