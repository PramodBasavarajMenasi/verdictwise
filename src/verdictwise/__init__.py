"""verdictwise: the verification step coding agents call instead of running pytest themselves."""

from verdictwise.junit import Outcome, TestResult
from verdictwise.pyenv import PythonChoice
from verdictwise.runner import Limits, RunResult, RunStatus, run_tests
from verdictwise.safety import UnsafeInputError

__all__ = [
    "Limits",
    "Outcome",
    "PythonChoice",
    "RunResult",
    "RunStatus",
    "TestResult",
    "UnsafeInputError",
    "run_tests",
]
__version__ = "0.0.1"
