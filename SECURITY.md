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

## Talking to siftwise

- Configured only from the environment: `SIFTWISE_SERVER`, `SIFTWISE_API_TOKEN`, `SIFTWISE_REPO`
  (else `owner/name` from the `origin` remote; credentials in that URL are never kept).
- HTTPS only, except plain HTTP to `localhost`, `127.0.0.1` or `::1` (never through a proxy).
  No user name or password in the URL. Redirects are not followed.
- The token is sent only in the `Authorization` header. It is never logged, printed, put in an
  error or in a selection; tests check this with a leak detector.
- Timeout, a 5 MB response cap, and a strict check of every response field used. Anything
  unexpected runs the full suite.
- Two endpoints are used: `POST /select` (which tests to run) and `POST /triage` (whether a
  consistent failure already fails on main). `/triage` receives each consistent failure's test
  name, file and failure message; messages are cleaned first (escape codes and control
  characters removed, secrets redacted, absolute paths removed) and capped at 2000 characters.
- The Python import graph is built with siftwise's `build_py_graph`, which only parses files
  with `ast` (it never imports or runs them). verdictwise first refuses a `.py` symlink that
  points outside the repo, a non-regular `.py` file (a FIFO), or one over 10 MB.

## What goes into a verdict

The verdict is read straight into a coding agent's context, so every string in it is treated as
untrusted text: ANSI escape codes, control characters and Unicode bidi overrides are removed;
the value of every environment variable whose name contains TOKEN, KEY, SECRET, PASSWORD or
CREDENTIAL (8+ characters), and key-like strings, become `[redacted]`; paths inside the repo
become repo-relative, and every other path (absolute, or climbing out of the repo with `..`)
becomes `<abs>/<file name>`, so no folder name from your machine is shown (under
`site-packages` or `dist-packages`, the part from there on is kept, e.g.
`<abs>/site-packages/requests/api.py`, which names the library but no folder of yours); each
string is capped, and the whole JSON is capped (8 KB by default). A secret printed only in part is not
recognised.
