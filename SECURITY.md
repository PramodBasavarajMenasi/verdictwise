# Security policy

## Reporting a vulnerability

Please **do not** open a public issue for a security problem.

Report it privately through GitHub: go to the repository's **Security** tab and choose
**Report a vulnerability** (GitHub private vulnerability reporting). Include what you found, how to
reproduce it, and the version or commit you tested.

Once a fix is released, the report is disclosed with credit
(unless you ask to stay anonymous).

## Supported versions

verdictwise is pre-release (0.0.x). Only the latest commit on `main` gets security fixes.

## What verdictwise does that matters for security

- It **runs the user's tests**, which run the user's code. Only point it at code you trust as much
  as running `pytest` yourself.
- It runs subprocesses with argument lists only (never a shell), validates every node ID and path,
  and keeps file access inside the repo or a private temp dir.
- It parses JUnit XML with `defusedxml` (no DTDs or entities) and a size limit.
- It kills the whole process tree after a time limit.
- It makes no network calls except to a configured siftwise server and, later, the configured LLM.
  LLM keys are read only from environment variables and are never logged or put in a verdict.

Known limit: on Linux and macOS, a test process that starts its own session (`setsid`) leaves the
process group and is not killed on timeout. A no-network sandbox is planned for v0.2.

## Git hardening

verdictwise reads the change with git. Reading a repo must not run that repo's commands, so:

- git and `--python` given as a bare name are looked up on `PATH` only: never in the current
  directory or a relative `PATH` entry, and never inside the repo (a planted `git.exe` is refused).
- Every call passes `--no-pager --no-optional-locks -c core.fsmonitor=false -c core.quotepath=off
  -c diff.external= -c diff.submodule=short`; diffs add `--no-ext-diff --no-textconv --no-color
  --ignore-submodules=dirty`.
- Clean/smudge/process filters defined in the repo's own config (`.git/config`, worktree config,
  and files they include) are switched off. Filters from your global or system config (such as
  git-lfs) are your own setup and keep working.
- `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_EXTERNAL_DIFF` and similar variables are
  removed from git's environment. `GIT_OPTIONAL_LOCKS=0`, so git never writes the index.
- Refs are validated (no leading `-`, NUL or newline) and resolved with `--end-of-options`.
- Every git call has a timeout and the whole read has a time budget. Output is capped, and every
  path is checked to be inside the repo. Too much of anything gives `unknown`, never a partial
  answer.

Tests set `diff.external`, `core.fsmonitor`, a clean filter and a textconv driver to commands in
`.git/config`, check that plain git runs them, and check that verdictwise does not.
