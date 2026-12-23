"""CSV exports: ``summary.csv`` and ``problem-rows.csv``, plain headers, UTF-8 with a BOM.

The BOM (``utf-8-sig``) makes Excel show Japanese and other non-ASCII text correctly. The two files
are offered together as a zip. Headers and cells come from :mod:`app.reporting.report_view`; text
cells that a spreadsheet could read as a formula are prefixed with an apostrophe.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path
from typing import Any

from app.reporting.report_builder import ValidationReport
from app.reporting.report_view import (
    TEXT,
    ReportView,
    build_report_view,
    problem_headers,
    problem_rows,
    summary_headers,
    summary_rows,
)

BOM = "\ufeff"
_FORMULA = re.compile(r"^(?:[=+@\t\r]|-(?![\d.]))")
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # fixed, so the same report always gives the same zip


def _cell(value: Any) -> Any:
    if isinstance(value, str) and _FORMULA.match(value):
        return "'" + value
    return value


def _csv(headers: list[str], rows: list[list[Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_cell(value) for value in row])
    return buffer.getvalue()


def summary_csv_text(view: ReportView) -> str:
    return _csv(summary_headers(), summary_rows(view))


def problem_rows_csv_text(view: ReportView) -> str:
    return _csv(problem_headers(), problem_rows(view))


def csv_files_of(view: ReportView) -> dict[str, bytes]:
    """Both files by name, UTF-8 with a BOM."""
    return {
        TEXT.file_summary_csv: (BOM + summary_csv_text(view)).encode("utf-8"),
        TEXT.file_problem_rows_csv: (BOM + problem_rows_csv_text(view)).encode("utf-8"),
    }


def render_summary_csv(report: ValidationReport) -> bytes:
    """``summary.csv`` as bytes: one row per table or check."""
    return csv_files_of(build_report_view(report))[TEXT.file_summary_csv]


def render_problem_rows_csv(report: ValidationReport) -> bytes:
    """``problem-rows.csv`` as bytes: one row per listed problem row."""
    return csv_files_of(build_report_view(report))[TEXT.file_problem_rows_csv]


def render_csv_zip(report: ValidationReport) -> bytes:
    """Both CSV files in one zip (what the CSV button downloads)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in csv_files_of(build_report_view(report)).items():
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return buffer.getvalue()


def write_csv_report(report: ValidationReport, directory: str | Path) -> list[Path]:
    """Write ``summary.csv`` and ``problem-rows.csv`` into ``directory`` and return the paths."""
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, content in csv_files_of(build_report_view(report)).items():
        path = folder / name
        path.write_bytes(content)
        paths.append(path)
    return paths
