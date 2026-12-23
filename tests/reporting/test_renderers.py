"""The HTML and CSV exports of a small standard report (the full sample is in test_report_exports)."""

from __future__ import annotations

import csv
import io

from app.core.enums import Severity, ValidationCategory, ValidationProfile, ValidationStatus
from app.models.result import ValidationResult
from app.reporting.csv_report import render_summary_csv
from app.reporting.html_report import render_html
from app.reporting.report_builder import ReportBuilder


def _report():
    results = [
        ValidationResult(
            check_id="schema:HR",
            category=ValidationCategory.SCHEMA,
            source_object="HR",
            status=ValidationStatus.PASS,
            severity=Severity.INFO,
        ),
        ValidationResult(
            check_id="row_count:HR.EMP",
            category=ValidationCategory.ROW_COUNT,
            source_object="HR.EMP",
            target_object="hr.emp",
            status=ValidationStatus.FAIL,
            severity=Severity.HIGH,
            source_value=100,
            target_value=90,
            differences=["row count mismatch: 100 vs 90"],
        ),
    ]
    return ReportBuilder().build("abc123", "HR migration", ValidationProfile.FULL, results)


def test_html_contains_the_headline_the_status_and_the_finding() -> None:
    html = render_html(_report())
    assert "<html" in html.lower() and "HR migration" in html
    assert "Differences found" in html
    assert "1 of 2 checks has differences." in html
    assert "Row count mismatch: 100 vs 90" in html
    assert "In the source: 100" in html and "In the target: 90" in html


def test_html_escapes_content() -> None:
    results = [
        ValidationResult(
            check_id="x",
            category=ValidationCategory.SCHEMA,
            source_object="<script>alert(1)</script>",
            status=ValidationStatus.FAIL,
        )
    ]
    report = ReportBuilder().build("id", "m", ValidationProfile.QUICK, results)
    html = render_html(report)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_the_summary_csv_has_plain_headers_a_bom_and_one_row_per_check() -> None:
    raw = render_summary_csv(_report())
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0][:5] == ["Status", "Item", "Target name", "Area", "Result"]
    assert len(rows) == 3  # header + 2 checks
    failing = next(row for row in rows[1:] if row[0] == "Differences found")
    assert failing[1:4] == ["HR.EMP", "", "Row counts"]  # the target differs only by case
    assert "Row count mismatch: 100 vs 90" in failing[4]
