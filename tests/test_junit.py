from __future__ import annotations

from pathlib import Path

import pytest
from conftest import try_symlink

from verdictwise.junit import JUnitError, Outcome, parse_junit_bytes, read_junit_file

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
  <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
]>
<testsuites><testsuite><testcase classname="t" name="&lol4;"/></testsuite></testsuites>
"""

EXTERNAL_ENTITY = b"""<?xml version="1.0"?>
<!DOCTYPE x [<!ENTITY ext SYSTEM "file:///etc/passwd">]>
<testsuite><testcase classname="t" name="&ext;"/></testsuite>
"""


def test_xml_bomb_is_rejected() -> None:
    with pytest.raises(JUnitError, match="unsafe"):
        parse_junit_bytes(BILLION_LAUGHS)


def test_external_entity_is_rejected() -> None:
    with pytest.raises(JUnitError, match="unsafe"):
        parse_junit_bytes(EXTERNAL_ENTITY)


def test_xml_bomb_file_is_rejected(tmp_path: Path) -> None:
    p = tmp_path / "junit.xml"
    p.write_bytes(BILLION_LAUGHS)
    with pytest.raises(JUnitError, match="unsafe"):
        read_junit_file(p, max_bytes=1_000_000)


def test_oversize_file_is_rejected(tmp_path: Path) -> None:
    p = tmp_path / "junit.xml"
    p.write_bytes(b"<testsuite>" + b" " * 2000 + b"</testsuite>")
    with pytest.raises(JUnitError, match="limit"):
        read_junit_file(p, max_bytes=1000)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(JUnitError, match="no JUnit XML"):
        read_junit_file(tmp_path / "none.xml", max_bytes=1000)


def test_symlinked_file_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.xml"
    real.write_bytes(b"<testsuite/>")
    link = tmp_path / "junit.xml"
    try_symlink(link, real)
    with pytest.raises(JUnitError, match="not a regular file"):
        read_junit_file(link, max_bytes=1000)


def test_malformed_xml() -> None:
    with pytest.raises(JUnitError, match="malformed"):
        parse_junit_bytes(b"<testsuite><testcase>")


def test_unexpected_root() -> None:
    with pytest.raises(JUnitError, match="root"):
        parse_junit_bytes(b"<html/>")


def test_fallback_node_ids_and_merge() -> None:
    xml = b"""<testsuites><testsuite>
      <testcase classname="tests.test_a" name="test_x" file="tests/test_a.py" time="0.5"/>
      <testcase classname="tests.test_a.TestC" name="test_y[1]" file="tests/test_a.py">
        <failure message="boom">trace one</failure>
      </testcase>
      <testcase classname="tests.test_a.TestC" name="test_y[1]" file="tests/test_a.py">
        <error message="teardown">trace two</error>
      </testcase>
    </testsuite></testsuites>"""
    results = {r.node_id: r for r in parse_junit_bytes(xml)}
    assert set(results) == {"tests/test_a.py::test_x", "tests/test_a.py::TestC::test_y[1]"}
    merged = results["tests/test_a.py::TestC::test_y[1]"]
    assert merged.outcome is Outcome.FAILED
    assert "boom" in merged.message and "teardown" in merged.message
    assert "trace one" in merged.traceback and "trace two" in merged.traceback
    assert results["tests/test_a.py::test_x"].duration_s == 0.5
