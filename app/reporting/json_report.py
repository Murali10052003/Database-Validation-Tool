"""JSON exports.

* ``report.json`` (:func:`render_report_json`): the friendly :class:`ReportView`, with a
  ``schema_version`` and a published JSON Schema (``app/reporting/report.schema.json``).
* ``report-technical.json`` (:func:`render_json`): today's raw dump of the
  :class:`ValidationReport`. This is also the form that is stored on disk and that
  ``Catalog.import_report`` and ``ReportService.load`` read, so old runs and imports keep working.
"""

from __future__ import annotations

from pathlib import Path

from app.reporting.report_builder import ValidationReport
from app.reporting.report_view import build_report_view


def render_json(report: ValidationReport, *, indent: int = 2) -> str:
    """The technical report: the raw dump (the stored form), as a JSON string."""
    return report.model_dump_json(indent=indent)


def render_technical_json(report: ValidationReport, *, indent: int = 2) -> str:
    """``report-technical.json``: the same raw dump, under the name the exports use."""
    return render_json(report, indent=indent)


def render_report_json(report: ValidationReport, *, indent: int = 2) -> str:
    """``report.json``: the friendly report view as a JSON string."""
    return build_report_view(report).model_dump_json(indent=indent)


def write_json_report(report: ValidationReport, path: str | Path) -> Path:
    """Write the technical (raw) report to ``path`` (creating parent dirs) and return the path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_json(report), encoding="utf-8")
    return p
