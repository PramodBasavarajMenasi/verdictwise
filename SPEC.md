# verdictwise: MVP spec (v0.1)

**verdictwise is the verification step coding agents call instead of running pytest themselves.**

A coding agent (Claude Code, Codex, Cursor) changes code, calls `verify_change`, and gets back one short,
evidence-backed verdict: **pass**, **regression** (with the changed line that most likely caused it),
**flaky** (with the re-run evidence), or **unknown** (with why). It runs only the tests the change can
affect, using [siftwise](https://github.com/PramodBasavarajMenasi/siftwise).

## The problem

Coding agents write code faster than they can check it. To verify a change they either run the whole
suite (slow, and the output floods their context) or skip tests and guess. When a test fails, they
can't tell a real regression from a flaky test, so they sometimes "fix" the wrong thing.

## The real competitor: "the agent just runs pytest"

Agents can already run tests and read failures. verdictwise has to be better than that, on three points
we will measure:

1. **Less context.** The agent gets a short verdict, not hundreds of lines of pytest output.
2. **No chasing flaky tests.** A failure is called flaky only with evidence (it passed on a re-run,
   and, when available, siftwise's history), and a real regression is called real only when it fails
   every time.
3. **Fewer tests run.** Only the affected ones, via siftwise.

## verdictwise and siftwise

siftwise is a deterministic tool that answers questions. verdictwise is an agent that does the job.

| | siftwise (done) | verdictwise (new) |
|---|---|---|
| Picks the affected tests | Yes | Asks siftwise |
| Runs the tests | Never (CI runs them) | Yes, itself |
| Failure verdicts | From history: `triage_failure` (new regression, already broken on main, flaky, unknown) | Confirms by re-running, and adds history when available |
| Points to the cause | No | Maps the failure to the changed lines |
| Untested changes | `untested_changes` lists changed files with no linked test | Later (v0.2): writes the missing test |
| Uses an LLM | Never | Only to explain a cause the stack trace doesn't show |
| Where it runs | The team's CI, after the push | The developer's machine or agent session, before the push |

**Why a separate project, not a siftwise feature:** verdictwise runs code and calls an LLM. siftwise
deliberately does neither. They need different trust and security models, so they stay separate.
verdictwise depends on siftwise; siftwise doesn't know verdictwise exists.

## How people use it

1. **Inside a coding agent (main use).** The agent calls the MCP tool `verify_change` after a change
   and acts on the verdict.
2. **A developer before pushing.** `verdictwise verify` prints the same verdict in the terminal.
3. **On a pull request (v0.2).** The same verdict as a PR comment.

## The verify loop

1. Get the change: the diff against a base (default: the merge base with the main branch), plus
   uncommitted changes.
2. Pick tests: ask siftwise. **Without a siftwise server or history, run the full suite and say so**,
   so anyone can try verdictwise in 5 minutes.
3. Run them in the user's environment, with a time limit; read JUnit XML.
4. For each failing test, re-run it up to 3 times.
   - Passes on any re-run: **flaky** (evidence: the re-run results, plus siftwise history if any).
   - Fails every time: **regression** candidate.
5. Find the cause without an LLM: match the stack-trace frames against the changed lines in the diff.
   A match gives the file and line.
6. Only if there is no match (and an LLM key is set): ask the LLM to explain the likely cause, with
   structured JSON output validated against a schema; retry on bad output, never guess.
7. Return the verdict.

## The verdict (for agents, so it is short and structured)

```json
{
  "verdict": "regression",
  "summary": "tests/test_cart.py::test_bulk_discount fails on every run; the traceback goes through your change at shop/cart.py:42",
  "tests": {"selected": 12, "full_suite": 340, "failed": 1, "flaky": 0},
  "failures": [
    {
      "test": "tests/test_cart.py::test_bulk_discount",
      "status": "regression",
      "reruns": "0 of 3 passed",
      "cause": {"file": "shop/cart.py", "line": 42, "how": "traceback"},
      "error": "AssertionError: expected 90.0, got 100.0"
    }
  ],
  "notes": ["selected by siftwise from history"]
}
```

Verdicts: `pass`, `regression`, `flaky`, `unknown` (with the reason: timeout, no tests found, siftwise
unreachable and full suite too slow, and so on).

## MVP scope (v0.1)

**In**
- Python and pytest only.
- Runs in the user's existing environment (their venv), with a time limit per run.
- CLI `verdictwise verify` and an MCP server with one tool, `verify_change`.
- siftwise for test selection, with a no-history fallback (full suite).
- Flaky check by re-runs, plus siftwise history when available.
- Cause mapping from the traceback; LLM explanation only as a fallback, bring your own key
  (Anthropic or OpenAI-compatible).
- Never edits, commits or pushes code.

**Out (later)**
- GitHub Action that posts the verdict on PRs (v0.2).
- Missing-test writer (v0.2). Rule: a generated test is kept only if it fails on the old code with an
  **assertion failure** (not an import or name error) and passes on the new code.
- Docker sandbox with no network (v0.2).
- Go, Jest, Java and Kotlin via siftwise (v0.2+).
- Auto-fix, auto-merge, a hosted service.

## How we prove it

**Benchmark.** Real fix commits from 5 or more open-source Python repos (reuse siftwise's eval repos
where possible). For each, revert **only the source change** and keep the test the fix added, so there
is a known regression with a failing test. Add known flaky tests from CI history. Label every case:
regression, flaky, pass.

**Metrics** (published with counts, like siftwise):

| Metric | Why |
|---|---|
| Missed regressions (called pass or flaky) | Safety: must stay near zero |
| Verdict accuracy (regression / flaky / pass) | Can the agent trust it |
| Cause in the right changed lines (%) | Does it point to the right place |
| Tests run vs the full suite (%) | Time saved |
| Size of what the agent reads: verdict vs raw pytest output | Context and tokens saved |
| Time and LLM cost per `verify_change` | Cost of one check |

**A/B check.** The same coding-agent task with and without verdictwise, repeated several times:
total tokens, time, and whether the final tests pass.

## Stack

| Part | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | Same as siftwise; pytest-native |
| Test results | JUnit XML | What siftwise already reads |
| MCP | Official MCP Python SDK | Works with Claude Code, Codex, Cursor |
| LLM | Structured JSON output, schema-validated, any provider behind one interface | Verdicts stay machine-readable |
| Packaging | PyPI, Apache-2.0 | Same as siftwise |

## Plan

| Phase | What | Done when |
|---|---|---|
| 1. Core loop, no LLM | runner, siftwise link with fallback, flaky re-runs, verdict JSON, traceback cause mapping, CLI | `verdictwise verify` gives the right verdict on a sample repo |
| 2. Agent interface | MCP `verify_change`; tried in Claude Code | an agent fixes the right line from the verdict |
| 3. Proof | benchmark and metrics | numbers in docs/eval-results.md |
| 4. LLM fallback | cause explanation when the traceback doesn't match | measured on the benchmark |
| 5. Release v0.1 | PyPI, README with numbers, blog post | published |

## Rules (same as siftwise)

- Every claim is measured and shows its counts; no "first", "only" or "best".
- Fail safe: when unsure, say `unknown` rather than guess.
- Never change the user's code.