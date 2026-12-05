"""verdictwise: the verification step coding agents call instead of running pytest themselves."""

__version__ = "0.0.1"  # first: modules imported below read it

from verdictwise.basecheck import BaseCheck, SiftwiseAnswer, check_base
from verdictwise.junit import Outcome, TestResult
from verdictwise.pyenv import PythonChoice
from verdictwise.retry import (
    Attempt,
    AttemptOutcome,
    Classification,
    RetryResult,
    RetryStatus,
    TestRetry,
    rerun_failures,
)
from verdictwise.runner import Limits, RunResult, RunStatus, run_tests
from verdictwise.safety import UnsafeInputError
from verdictwise.verdict import Verdict, VerdictKind, build_verdict

__all__ = [
    "Attempt",
    "AttemptOutcome",
    "BaseCheck",
    "Classification",
    "Limits",
    "Outcome",
    "PythonChoice",
    "RetryResult",
    "RetryStatus",
    "RunResult",
    "RunStatus",
    "SiftwiseAnswer",
    "TestResult",
    "TestRetry",
    "UnsafeInputError",
    "Verdict",
    "VerdictKind",
    "__version__",
    "build_verdict",
    "check_base",
    "rerun_failures",
    "run_tests",
]
