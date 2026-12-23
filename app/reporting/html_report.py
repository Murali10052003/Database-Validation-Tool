"""HTML report renderer: a single self-contained page (inline CSS and SVG, no JavaScript).

The page is laid out by the Jinja2 template ``templates/report.html.j2`` (autoescape on); every
word it shows comes from :mod:`app.reporting.report_view`, so this module only renders. Open it in
a browser, e-mail it, or print it (print styles are included).
"""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.reporting.report_builder import ValidationReport
from app.reporting.report_view import (
    LEGEND,
    TEXT,
    ReportView,
    build_report_view,
    technical_check_headers,
    technical_check_rows,
    technical_rows,
)

TEMPLATE_DIR = Path(__file__).with_name("templates")
# The page lists this many problem rows per table; the Excel and CSV files list every one.
HTML_ROWS_PER_TABLE = 50

_ENVIRONMENT = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True, undefined=StrictUndefined,
    trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True)


def render_html_view(view: ReportView) -> str:
    """Render an already built view (the HTML of ``view`` and nothing else)."""
    return _ENVIRONMENT.get_template("report.html.j2").render(
        v=view, t=TEXT, legend=LEGEND, row_limit=HTML_ROWS_PER_TABLE,
        technical=technical_rows(view), technical_headers=technical_check_headers(),
        technical_checks=technical_check_rows(view))


def render_html(report: ValidationReport) -> str:
    """Render a report as a standalone HTML document."""
    return render_html_view(build_report_view(report))


def write_html_report(report: ValidationReport, path: str | Path) -> Path:
    """Write a report as HTML to ``path`` (creating parent dirs) and return the path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_html(report), encoding="utf-8")
    return p
