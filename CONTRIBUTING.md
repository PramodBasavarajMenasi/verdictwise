# Contributing

Thanks for helping. Read [SPEC.md](SPEC.md) first.

## Setup

```sh
uv sync --locked
```

## Before opening a pull request

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

CI runs the same checks on Linux and Windows, Python 3.11 and 3.12.

## Rules

- Every claim is measured and shows its counts; no "first", "only" or "best".
- When unsure, the verdict is `unknown`, never a guess.
- verdictwise never changes the user's code.
- Subprocesses: argument lists only, never `shell=True`; validate node IDs, refs and paths.
- File access stays inside the repo or a private temp dir; no symlink escapes.
- No new network calls, and no secrets in logs, output or verdicts.
- Pin new GitHub Actions by full commit SHA. Add dependencies with `uv add` so `uv.lock` stays
  exact and hashed.
- Report security problems privately (see [SECURITY.md](SECURITY.md)).
