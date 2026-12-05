"""Choose the Python interpreter that runs the user's tests.

verdictwise is usually installed with ``uv tool`` or ``pipx``, so its own interpreter lacks the
project's dependencies. Order:

1. ``--python`` / config (explicit),
2. ``$VIRTUAL_ENV``,
3. ``.venv/`` then ``venv/`` inside the repo (the venv directory must resolve inside the repo),
4. otherwise unknown, with how to pass ``--python``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from verdictwise.safety import UnsafeInputError, find_executable, is_inside

PythonSource = Literal["option", "VIRTUAL_ENV", ".venv", "venv"]

HOW_TO_FIX = (
    "pass --python /path/to/python (the interpreter of the project's environment, "
    "with pytest installed)"
)


@dataclass(frozen=True)
class PythonChoice:
    path: Path
    source: PythonSource
    why: str


class PythonUnavailable(Exception):
    """No usable interpreter; ``str(exc)`` is the reason, for an ``unknown`` verdict."""


def venv_interpreter(venv_dir: Path) -> Path:
    """Path of the interpreter inside a virtual environment (not resolved: venv
    interpreters are often symlinks to the base Python, and resolving them loses the venv)."""
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _explicit(python: str, repo: Path) -> PythonChoice:
    candidate = Path(python)
    if candidate.parent == Path():
        # A bare name: search PATH only (never the current directory), refuse the repo.
        try:
            found = find_executable(python, repo)
        except UnsafeInputError as exc:
            raise PythonUnavailable(f"--python {python!r}: {exc}; {HOW_TO_FIX}") from exc
        if found is None:
            raise PythonUnavailable(f"--python {python!r} was not found on PATH; {HOW_TO_FIX}")
        candidate = found
    candidate = candidate.absolute()
    if not candidate.is_file():
        raise PythonUnavailable(f"--python {str(candidate)!r} is not a file; {HOW_TO_FIX}")
    return PythonChoice(candidate, "option", "given with --python")


def resolve_python(
    repo: Path,
    python: str | None = None,
    env: Mapping[str, str] | None = None,
) -> PythonChoice:
    """Pick the interpreter; ``repo`` must already be resolved. Raises PythonUnavailable."""
    if python:
        return _explicit(python, repo)

    environ = os.environ if env is None else env
    notes: list[str] = []

    venv_env = environ.get("VIRTUAL_ENV")
    if venv_env:
        interp = venv_interpreter(Path(venv_env))
        if interp.is_file():
            return PythonChoice(interp.absolute(), "VIRTUAL_ENV", f"$VIRTUAL_ENV is {venv_env}")
        raise PythonUnavailable(
            f"$VIRTUAL_ENV is {venv_env!r} but it has no interpreter at {str(interp)!r}; "
            f"{HOW_TO_FIX}"
        )

    names: tuple[Literal[".venv", "venv"], ...] = (".venv", "venv")
    for name in names:
        venv_dir = repo / name
        if not venv_dir.exists():
            continue
        venv_resolved = venv_dir.resolve()
        if not is_inside(venv_dir, repo):
            notes.append(f"{name}/ was ignored: it resolves outside the repo")
            continue
        interp = venv_interpreter(venv_dir)
        if not interp.is_file():
            notes.append(f"{name}/ was ignored: no interpreter at {str(interp)!r}")
            continue
        # The interpreter's folder (bin/ or Scripts/) must stay inside the venv too.
        if not is_inside(interp.parent, venv_resolved):
            notes.append(f"{name}/ was ignored: its {interp.parent.name}/ resolves outside it")
            continue
        return PythonChoice(interp, name, f"found {name}/ in the repo")

    detail = "; ".join(notes) if notes else "no $VIRTUAL_ENV and no .venv/ or venv/ in the repo"
    raise PythonUnavailable(f"no project Python found ({detail}); {HOW_TO_FIX}")
