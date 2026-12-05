"""Safe JUnit XML parsing into typed per-test results."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

# Name of the <property> our pytest plugin adds with the exact node ID.
NODEID_PROPERTY = "verdictwise.nodeid"


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest test class

    node_id: str
    outcome: Outcome
    message: str = ""
    traceback: str = ""
    duration_s: float = 0.0
    # The module could not be imported, so pytest never collected its tests; node_id is the file.
    collection_error: bool = False
    # siftwise's name for the test: JUnit ``classname::name``, whitespace collapsed.
    junit_id: str = ""


class JUnitError(Exception):
    """The JUnit XML is missing, too large, unsafe or malformed."""


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"


def _recorded_node_id(case: Element) -> str:
    for prop in case.iterfind("properties/property"):
        if prop.get("name") == NODEID_PROPERTY and prop.get("value"):
            return prop.get("value", "")
    return ""


def make_junit_id(classname: str, name: str) -> str:
    """siftwise's test identity (``siftwise.core.junit.make_test_id``)."""
    return f"{' '.join(classname.split())}::{' '.join(name.split())}"


def _module(file: str) -> str:
    return file.removesuffix(".py").replace("/", ".").replace("\\", ".")


def _collection_error_file(case: Element) -> str:
    """The file of a module collection error (pytest reports it with an empty classname and
    the dotted module as name), or "" if ``case`` is not one."""
    file = case.get("file", "")
    if (
        file.endswith(".py")
        and not case.get("classname")
        and case.get("name") == _module(file)
        and case.find("error") is not None
        and not _recorded_node_id(case)
    ):
        return file.replace("\\", "/")
    return ""


def _node_id(case: Element) -> str:
    recorded = _recorded_node_id(case)
    if recorded:
        return recorded
    # Fallback (no test item, or our plugin wasn't loaded): rebuild from xunit1 attrs.
    classname = case.get("classname", "")
    name = case.get("name", "")
    file = case.get("file", "")
    if file:
        module = _module(file)
        if classname == module:
            return f"{file}::{name}"
        if classname.startswith(module + "."):
            classes = classname[len(module) + 1 :].split(".")
            return "::".join([file, *classes, name])
    return "::".join(p for p in (classname, name) if p)


_RANK = {Outcome.PASSED: 0, Outcome.SKIPPED: 1, Outcome.ERROR: 2, Outcome.FAILED: 3}


def _case_result(case: Element, message_chars: int, traceback_chars: int) -> TestResult:
    outcome = Outcome.PASSED
    messages: list[str] = []
    tracebacks: list[str] = []
    for child in case:
        tag = child.tag
        kind = {
            "failure": Outcome.FAILED,
            "error": Outcome.ERROR,
            "skipped": Outcome.SKIPPED,
        }.get(tag)
        if kind is None:
            continue
        if _RANK[kind] > _RANK[outcome]:
            outcome = kind
        if child.get("message"):
            messages.append(child.get("message", ""))
        if child.text and child.text.strip():
            tracebacks.append(child.text.strip())
    try:
        duration = float(case.get("time", "0") or 0)
    except ValueError:
        duration = 0.0
    error_file = _collection_error_file(case)
    return TestResult(
        node_id=error_file or _node_id(case),
        outcome=outcome,
        message=_cap("\n".join(messages), message_chars),
        traceback=_cap("\n\n".join(tracebacks), traceback_chars),
        duration_s=duration,
        collection_error=bool(error_file),
        junit_id=make_junit_id(case.get("classname", ""), case.get("name", "")),
    )


def parse_junit_bytes(
    data: bytes, *, message_chars: int = 2_000, traceback_chars: int = 20_000
) -> list[TestResult]:
    """Parse JUnit XML (no DTDs, no entities) into one result per node ID, in file order."""
    try:
        root = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise JUnitError(f"unsafe JUnit XML refused: {type(exc).__name__}") from exc
    except ParseError as exc:
        raise JUnitError(f"malformed JUnit XML: {exc}") from exc
    if root.tag not in ("testsuites", "testsuite"):
        raise JUnitError(f"unexpected JUnit XML root element <{root.tag}>")

    merged: dict[str, TestResult] = {}
    for case in root.iter("testcase"):
        if not case.get("name"):
            continue  # pytest writes a nameless <testcase/> when a run is interrupted
        result = _case_result(case, message_chars, traceback_chars)
        prior = merged.get(result.node_id)
        if prior is None:
            merged[result.node_id] = result
            continue
        # The same test reported twice (e.g. a teardown error): keep the worst outcome.
        worst = result if _RANK[result.outcome] > _RANK[prior.outcome] else prior
        merged[result.node_id] = TestResult(
            node_id=result.node_id,
            outcome=worst.outcome,
            message=_cap("\n".join(m for m in (prior.message, result.message) if m), message_chars),
            traceback=_cap(
                "\n\n".join(t for t in (prior.traceback, result.traceback) if t), traceback_chars
            ),
            duration_s=prior.duration_s + result.duration_s,
            collection_error=prior.collection_error or result.collection_error,
            junit_id=prior.junit_id,
        )
    return list(merged.values())


def read_junit_file(
    path: Path,
    *,
    max_bytes: int,
    message_chars: int = 2_000,
    traceback_chars: int = 20_000,
) -> list[TestResult]:
    """Read and parse a JUnit XML file, refusing symlinks, non-files and oversize files."""
    try:
        st = path.lstat()
    except FileNotFoundError as exc:
        raise JUnitError("pytest wrote no JUnit XML") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise JUnitError("JUnit XML path is not a regular file; refused")
    if st.st_size > max_bytes:
        raise JUnitError(f"JUnit XML is {st.st_size} bytes, over the {max_bytes}-byte limit")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise JUnitError(f"JUnit XML is over the {max_bytes}-byte limit")
    return parse_junit_bytes(data, message_chars=message_chars, traceback_chars=traceback_chars)
