"""Excel export: ``validation-<run>.xlsx`` with Summary, Problem rows, Not checked and Run info.

Built with XlsxWriter from the same tables as the CSV files (:mod:`app.reporting.report_view`).
Status cells are coloured, the header row is frozen and has an autofilter, and column widths fit
their content. Every text cell is written as a string, so a key such as ``=1+1`` is never a formula.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import xlsxwriter

from app.reporting.report_builder import ValidationReport
from app.reporting.report_view import (
    TEXT,
    ReportView,
    build_report_view,
    not_checked_headers,
    not_checked_rows,
    problem_headers,
    problem_rows,
    run_info_rows,
    summary_headers,
    summary_rows,
    summary_tones,
)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TONES = {  # background, text
    "ok": ("#DCFCE7", "#166534"), "bad": ("#FEE2E2", "#991B1B"),
    "warn": ("#FEF3C7", "#92400E"), "muted": ("#E2E8F0", "#475569"),
}
_MAX_WIDTH = 60
_WRAPPED = {TEXT.col_result, TEXT.col_found, TEXT.col_omitted, TEXT.col_notes, TEXT.col_next,
            TEXT.col_why, TEXT.col_what_it_checks}


def sheet_tables(view: ReportView) -> dict[str, dict[str, Any]]:
    """The content of every sheet (headers and rows), before it is laid out."""
    return {
        TEXT.sheet_summary: {"headers": summary_headers(), "rows": summary_rows(view)},
        TEXT.sheet_problem_rows: {"headers": problem_headers(), "rows": problem_rows(view)},
        TEXT.sheet_not_checked: {"headers": not_checked_headers(),
                                 "rows": not_checked_rows(view)},
        TEXT.sheet_run_info: {"headers": [TEXT.col_setting, TEXT.col_value],
                              "rows": [list(row) for row in run_info_rows(view)]},
    }


def _widths(headers: list[str], rows: list[list[Any]]) -> list[int]:
    widths = [len(header) + 3 for header in headers]
    for row in rows[:500]:
        for index, value in enumerate(row):
            longest = max((len(part) for part in str(value).splitlines()), default=0)
            widths[index] = max(widths[index], longest + 2)
    return [min(width, _MAX_WIDTH) for width in widths]


def _write_cell(sheet, row: int, column: int, value: Any, cell_format) -> None:
    if isinstance(value, bool) or value == "" or value is None:
        sheet.write_string(row, column, "" if value in ("", None) else str(value), cell_format)
    elif isinstance(value, (int, float)):
        sheet.write_number(row, column, value, cell_format)
    else:
        sheet.write_string(row, column, str(value), cell_format)  # never a formula


def render_xlsx(report: ValidationReport) -> bytes:
    """The workbook as bytes."""
    view = build_report_view(report)
    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, {"in_memory": True, "strings_to_formulas": False})
    book.set_properties({"title": f"{TEXT.title} - {view.run.name}",
                         "created": report.generated_at})
    header = book.add_format({"bold": True, "bg_color": "#1E293B", "font_color": "#FFFFFF",
                              "border": 1, "valign": "vcenter"})
    plain = book.add_format({"valign": "top"})
    wrapped = book.add_format({"valign": "top", "text_wrap": True})
    number = book.add_format({"valign": "top", "num_format": "#,##0"})
    percent = book.add_format({"valign": "top", "num_format": "0.00"})
    bold = book.add_format({"bold": True, "valign": "top"})
    title = book.add_format({"bold": True, "font_size": 16})
    headline = book.add_format({"italic": True})
    tones = {tone: book.add_format({"bold": True, "valign": "top", "bg_color": bg,
                                    "font_color": fg}) for tone, (bg, fg) in _TONES.items()}
    tables = sheet_tables(view)

    # Summary: a title and the headline above the table; the frozen header is the table's.
    name = TEXT.sheet_summary
    headers, rows = tables[name]["headers"], tables[name]["rows"]
    sheet = book.add_worksheet(name)
    sheet.write_string(0, 0, f"{view.title}: {view.run.name}", title)
    sheet.write_string(1, 0, view.headline, headline)
    top = 3
    for column, text in enumerate(headers):
        sheet.write_string(top, column, text, header)
    status_tones = summary_tones(view)
    numeric = {headers.index(h) for h in (
        TEXT.col_rows_source, TEXT.col_rows_target, TEXT.col_rows_match, TEXT.col_different,
        TEXT.col_missing, TEXT.col_only_target, TEXT.col_duplicates)}
    percent_column = headers.index(TEXT.col_percent)
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            if column == 0:
                cell_format = tones[status_tones[index]]
            elif column in numeric:
                cell_format = number
            elif column == percent_column:
                cell_format = percent
            else:
                cell_format = wrapped if headers[column] in _WRAPPED else plain
            _write_cell(sheet, top + 1 + index, column, value, cell_format)
    for column, width in enumerate(_widths(headers, rows)):
        sheet.set_column(column, column, width)
    sheet.freeze_panes(top + 1, 0)
    sheet.autofilter(top, 0, top + max(len(rows), 1), len(headers) - 1)

    for name in (TEXT.sheet_problem_rows, TEXT.sheet_not_checked):
        headers, rows = tables[name]["headers"], tables[name]["rows"]
        sheet = book.add_worksheet(name)
        for column, text in enumerate(headers):
            sheet.write_string(0, column, text, header)
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                _write_cell(sheet, 1 + index, column, value,
                            wrapped if headers[column] in _WRAPPED else plain)
        for column, width in enumerate(_widths(headers, rows)):
            sheet.set_column(column, column, width)
        sheet.freeze_panes(1, 0)
        sheet.autofilter(0, 0, max(len(rows), 1), len(headers) - 1)

    name = TEXT.sheet_run_info
    headers, rows = tables[name]["headers"], tables[name]["rows"]
    sheet = book.add_worksheet(name)
    for column, text in enumerate(headers):
        sheet.write_string(0, column, text, header)
    for index, (label, value) in enumerate(rows):
        sheet.write_string(1 + index, 0, label, bold)
        _write_cell(sheet, 1 + index, 1, value, wrapped)
    sheet.set_column(0, 0, 28)
    sheet.set_column(1, 1, _MAX_WIDTH + 20)
    sheet.freeze_panes(1, 0)
    sheet.autofilter(0, 0, max(len(rows), 1), 1)
    book.close()
    return buffer.getvalue()


def write_xlsx_report(report: ValidationReport, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(render_xlsx(report))
    return p
