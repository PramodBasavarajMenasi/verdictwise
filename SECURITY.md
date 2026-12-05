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
