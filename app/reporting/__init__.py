"""Report building and rendering.

The report builder aggregates :class:`ValidationResult` objects into a
:class:`ValidationReport` with summary counts and an overall status. ``report_view`` turns that
into one plain-language :class:`ReportView`, which the HTML, Excel, CSV and JSON exports share.
"""

from app.reporting.json_report import (
    render_json,
    render_report_json,
    render_technical_json,
    write_json_report,
)
from app.reporting.report_builder import (
    ReportBuilder,
    ValidationReport,
    ValidationSummary,
)
from app.reporting.report_view import ReportView, build_report_view

__all__ = [
    "ReportBuilder",
    "ReportView",
    "ValidationReport",
    "ValidationSummary",
    "build_report_view",
    "render_json",
    "render_report_json",
    "render_technical_json",
    "write_json_report",
]
