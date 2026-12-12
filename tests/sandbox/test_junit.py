from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.process import CappedBytes, ProcessResult
from app.sandbox.controller import clean_details, parse_junit, read_junit
from app.sandbox.model import ReportState, TestOutcome

NORMAL = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4">
    <testcase classname="tests.test_a" name="test_ok" time="0.010"/>
    <testcase classname="tests.test_a" name="test_bad" time="0.5">
      <failure message="assert 1 == 2">long traceback</failure>
    </testcase>
    <testcase classname="tests.test_a" name="test_err" time="nan"><error message="fixture broke"/></testcase>
    <testcase classname="tests.test_a" name="test_skip" time="-1"><skipped message="not on linux"/></testcase>
  </testsuite>
</testsuites>"""

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<testsuites><testsuite><testcase classname="a" name="&lol3;"/></testsuite></testsuites>"""

EXTERNAL_ENTITY = b"""<?xml version="1.0"?>
<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<testsuites><testsuite><testcase classname="a" name="&xxe;"/></testsuite></testsuites>"""

PLAIN_DTD = b"""<?xml version="1.0"?>
<!DOCTYPE testsuites SYSTEM "http://attacker.example/junit.dtd">
<testsuites><testsuite><testcase classname="a" name="b"/></testsuite></testsuites>"""


def finished(data: bytes, exit_code: int = 0, total: int | None = None, timed_out: bool = False) -> ProcessResult:
    output = CappedBytes(head=data, total_bytes=len(data) if total is None else total)
    return ProcessResult(exit_code=exit_code, stdout=output, stderr=CappedBytes(), timed_out=timed_out, duration_s=0.1)


def test_normal_report(settings: Settings) -> None:
    report = parse_junit(NORMAL, settings)

    assert (report.total, report.passed, report.failed, report.errors, report.skipped) == (4, 1, 1, 1, 1)
    assert [case.outcome for case in report.tests] == [
        TestOutcome.PASSED,
        TestOutcome.FAILED,
        TestOutcome.ERROR,
        TestOutcome.SKIPPED,
    ]
    assert report.tests[0].nodeid == "tests.test_a::test_ok"
    assert report.tests[0].duration_ms == 10
    assert report.tests[1].message == "assert 1 == 2"
    assert report.tests[2].duration_ms == 0
    assert report.tests[3].duration_ms == 0


def test_single_testsuite_root(settings: Settings) -> None:
    data = b'<testsuite><testcase classname="a" name="b"/></testsuite>'

    assert parse_junit(data, settings).passed == 1


@pytest.mark.parametrize("data", [BILLION_LAUGHS, EXTERNAL_ENTITY, PLAIN_DTD], ids=["laughs", "xxe", "dtd"])
def test_xml_attacks_are_refused(settings: Settings, data: bytes) -> None:
    with pytest.raises(ValueError):
        parse_junit(data, settings)
    assert read_junit(finished(data), settings).state == ReportState.INVALID


@pytest.mark.parametrize("data", [b"", b"<testsuites>", b"not xml", b"<html><body/></html>", b"\xff\xfe\x00"])
def test_malformed_or_foreign_xml_is_invalid(settings: Settings, data: bytes) -> None:
    assert read_junit(finished(data), settings).state == ReportState.INVALID


def test_too_large_report(settings: Settings) -> None:
    result = finished(b"<testsuites/>", total=settings.sandbox_max_junit_bytes + 1)

    assert read_junit(result, settings).state == ReportState.TOO_LARGE


@pytest.mark.parametrize(
    "result",
    [None, finished(b"", exit_code=1), finished(b"<testsuites/>", timed_out=True)],
    ids=["no_result", "head_failed", "timed_out"],
)
def test_missing_report(settings: Settings, result: ProcessResult | None) -> None:
    assert read_junit(result, settings).state == ReportState.MISSING


def test_test_case_count_is_capped_but_all_are_counted(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_max_testcases=3)
    cases = b"".join(b'<testcase classname="a" name="t%d"/>' % i for i in range(10))

    report = parse_junit(b"<testsuites><testsuite>" + cases + b"</testsuite></testsuites>", settings)

    assert report.total == 10
    assert len(report.tests) == 3
    assert report.truncated


def test_messages_are_cleaned_and_capped(settings: Settings) -> None:
    message = "evil\x7f[31m" + "x" * 10_000
    data = f'<testsuites><testcase classname="a" name="b"><failure message="{message}"/></testcase></testsuites>'

    report = parse_junit(data.encode(), settings)

    assert "\x7f" not in (report.tests[0].message or "")
    assert (report.tests[0].message or "").startswith("evil[31m")
    assert len(report.tests[0].message or "") == settings.sandbox_max_message_chars


def test_huge_node_id_is_capped(settings: Settings) -> None:
    data = b'<testsuites><testcase classname="' + b"a" * 5000 + b'" name="b"/></testsuites>'

    assert len(parse_junit(data, settings).tests[0].nodeid) == 500


FAILURE_WITH_TRACE = b"""<?xml version="1.0"?>
<testsuites><testsuite name="pytest">
<testcase classname="test_bugproof_repro" name="test_x" time="0.01">
<failure message="AssertionError: BUGPROOF_ACTUAL=3">def test_x():
&gt;       assert f() == 4
E       AssertionError: BUGPROOF_ACTUAL=3</failure>
</testcase></testsuite></testsuites>"""


def test_details_are_kept_only_when_asked(settings: Settings) -> None:
    plain = parse_junit(FAILURE_WITH_TRACE, settings)
    detailed = parse_junit(FAILURE_WITH_TRACE, settings, keep_details=True)

    assert plain.tests[0].details is None
    assert detailed.tests[0].message == "AssertionError: BUGPROOF_ACTUAL=3"
    assert detailed.tests[0].details is not None
    assert "E       AssertionError: BUGPROOF_ACTUAL=3" in detailed.tests[0].details


def test_details_keep_the_end_of_a_long_traceback() -> None:
    text = "start " + "x" * 10_000 + " end"

    assert clean_details(text, 600) == text[-600:]
    assert clean_details("a\x07b\nc", 600) == "ab\nc"
    assert clean_details("", 600) is None
