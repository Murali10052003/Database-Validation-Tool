"""The friendly exports (HTML, CSV, Excel, JSON) of one fixed sample report.

The sample holds every status: PASS, FAIL with problems, WARNING with omitted columns,
NOT_SUPPORTED, an incomplete table and a cancelled one, plus standard checks. Each format has a
golden file (``tests/reporting/golden``); regenerate them with ``UPDATE_GOLDEN=1`` and review the
diff. Other tests pin the rules the exports promise: no row values, a BOM in the CSV files, escaped
keys, no technical words outside "Technical details", and a current JSON Schema.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import routes
from app.core.config import Settings
from app.core.enums import ValidationCategory, ValidationStatus
from app.reporting import report_view
from app.reporting.csv_report import (
    csv_files_of,
    render_csv_zip,
    render_problem_rows_csv,
    render_summary_csv,
    write_csv_report,
)
from app.reporting.html_report import HTML_ROWS_PER_TABLE, render_html
from app.reporting.json_report import render_json, render_report_json, render_technical_json
from app.reporting.report_builder import ValidationReport
from app.reporting.report_view import (
    SCHEMA_PATH,
    SCHEMA_VERSION,
    TEXT,
    ReportView,
    build_report_view,
)
from app.reporting.xlsx_report import render_xlsx, sheet_tables
from app.services.report_service import ReportService
from tests.reporting.sample_report import (
    NASTY_KEY,
    RUN,
    SECRET,
    detail,
    sample_report,
    table_result,
)

GOLDEN = Path(__file__).with_name("golden")
JARGON = re.compile(r"check_id|partition|encoding|drill-?down|jsonl|normali[sz]ation", re.I)


def check_golden(name: str, content: str) -> None:
    path = GOLDEN / name
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))  # bytes: line endings and the BOM stay exact
    assert path.read_bytes().decode("utf-8") == content, f"{name} differs: UPDATE_GOLDEN=1"


@pytest.fixture(scope="module")
def report() -> ValidationReport:
    return sample_report()


@pytest.fixture(scope="module")
def view(report) -> ReportView:
    return build_report_view(report)


# -- golden files, one per format -------------------------------------------------------------


def test_html_golden(report):
    check_golden("report.html", render_html(report))


def test_csv_golden(report):
    files = csv_files_of(build_report_view(report))
    assert list(files) == ["summary.csv", "problem-rows.csv"]
    for name, content in files.items():
        check_golden(name, content.decode("utf-8"))


def test_json_golden(report):
    check_golden("report.json", render_report_json(report) + "\n")


def test_excel_golden_and_layout(report, view):
    check_golden("report-sheets.json",
                 json.dumps(sheet_tables(view), indent=2, ensure_ascii=False) + "\n")
    book = zipfile.ZipFile(io.BytesIO(render_xlsx(report)))
    workbook = book.read("xl/workbook.xml").decode()
    assert [m for m in re.findall(r'<sheet name="([^"]+)"', workbook)] == [
        "Summary", "Problem rows", "Not checked", "Run info"]
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    for number in range(1, 5):
        sheet = ElementTree.fromstring(book.read(f"xl/worksheets/sheet{number}.xml"))
        assert sheet.find("m:autoFilter", ns) is not None, number  # an autofilter on every sheet
        pane = sheet.find("m:sheetViews/m:sheetView/m:pane", ns)
        assert pane is not None and pane.get("state") == "frozen", number  # frozen header
        assert sheet.findall("m:cols/m:col", ns), number  # widths are set
        assert sheet.find(".//m:f", ns) is None  # nothing is a formula
    styles = book.read("xl/styles.xml").decode().upper()
    for colour in ("FFDCFCE7", "FFFEE2E2", "FFFEF3C7", "FFE2E8F0"):  # the status colours
        assert colour in styles


# -- no row values, in any format -------------------------------------------------------------


def all_outputs(report, view) -> dict[str, str]:
    book = zipfile.ZipFile(io.BytesIO(render_xlsx(report)))
    xlsx = " ".join(book.read(n).decode("utf-8", "replace") for n in book.namelist())
    archive = zipfile.ZipFile(io.BytesIO(render_csv_zip(report)))
    return {
        "html": render_html(report),
        "summary.csv": render_summary_csv(report).decode("utf-8-sig"),
        "problem-rows.csv": render_problem_rows_csv(report).decode("utf-8-sig"),
        "zip": " ".join(archive.read(n).decode("utf-8-sig") for n in archive.namelist()),
        "report.json": render_report_json(report),
        "xlsx": xlsx,
    }


def test_no_row_value_appears_in_any_format(report, view):
    for name, text in all_outputs(report, view).items():
        assert SECRET not in text, name
        assert "other-secret" not in text, name


def test_values_of_checks_that_may_hold_data_are_never_shown(view):
    custom = next(i for i in view.items if i.name == "q1")
    assert (custom.found_in_source, custom.found_in_target, custom.details) == (None, None, [])
    assert TEXT.no_value_shown in custom.result
    checksum = next(i for i in view.items if i.name == "HR.T")
    assert checksum.found_in_source is None


def test_counts_and_values_of_ordinary_checks_are_shown(view):
    rows = next(i for i in view.items if i.name == "HR.EMP")
    assert (rows.found_in_source, rows.found_in_target) == ("100", "90")


# -- the rules of the exports -----------------------------------------------------------------


def test_the_csv_files_start_with_a_bom_and_read_back_as_utf8(report):
    raw = render_summary_csv(report), render_problem_rows_csv(report)
    assert all(content.startswith(b"\xef\xbb\xbf") for content in raw)
    problems = list(csv.reader(io.StringIO(raw[1].decode("utf-8-sig"))))
    assert problems[0] == ["Table", "Problem", "Key columns", "Key", "Columns that differ"]
    assert ["HR.ORDERS", "Duplicate key", "ORDER_ID", "テスト-1", ""] in problems  # Japanese intact
    archive = zipfile.ZipFile(io.BytesIO(render_csv_zip(report)))
    assert archive.namelist() == ["summary.csv", "problem-rows.csv"]
    assert all(archive.read(n).startswith(b"\xef\xbb\xbf") for n in archive.namelist())


def test_the_csv_files_can_be_written_to_a_folder(report, tmp_path):
    paths = write_csv_report(report, tmp_path / "out")
    assert [p.name for p in paths] == ["summary.csv", "problem-rows.csv"]
    assert all(p.read_bytes().startswith(b"\xef\xbb\xbf") for p in paths)


def test_a_key_that_looks_like_a_formula_is_not_one_in_csv_or_excel():
    evil = table_result("HR.EVIL", ValidationStatus.FAIL, detail(
        changed=1, matched=999, problem_rows=[
            {"key": ["=cmd|' /C calc'!A0"], "problem": "changed", "columns": ["NAME"]},
            {"key": ["-5"], "problem": "extra_in_target", "columns": []}], problem_rows_total=2))
    from app.reporting.report_builder import ReportBuilder

    report = ReportBuilder().build("e" * 12, "evil", "full", [evil])
    rows = list(csv.reader(io.StringIO(render_problem_rows_csv(report).decode("utf-8-sig"))))
    assert rows[1][3] == "'=cmd|' /C calc'!A0" and rows[2][3] == "-5"  # a plain -5 stays a number
    sheet = zipfile.ZipFile(io.BytesIO(render_xlsx(report))).read(
        "xl/worksheets/sheet2.xml").decode()
    assert "<f>" not in sheet


def test_a_column_that_became_null_names_the_side_in_the_exports():
    table = table_result("HR.NULLS", ValidationStatus.FAIL, detail(
        changed=2, matched=8, changed_column_counts={"NAME": 1, "AMT": 1},
        null_differences={"NAME": {"null_in_target": 1}, "AMT": {"null_in_source": 1}},
        problem_rows=[
            {"key": [2], "problem": "changed", "columns": ["NAME"],
             "null_changes": {"NAME": "null_in_target"}},
            {"key": [3], "problem": "changed", "columns": ["AMT", "NAME"],
             "null_changes": {"AMT": "null_in_source"}}], problem_rows_total=2))
    from app.reporting.report_builder import ReportBuilder

    report = ReportBuilder().build("a" * 12, "nulls", "full", [table])
    rows = list(csv.reader(io.StringIO(render_problem_rows_csv(report).decode("utf-8-sig"))))
    assert rows[1][4] == "NAME (NULL in target)"
    assert rows[2][4] == "AMT (NULL in source), NAME"
    columns = {c.name: c for c in build_report_view(report).tables[0].table.differing_columns}
    assert (columns["NAME"].null_in_target, columns["AMT"].null_in_source) == (1, 1)
    assert "null_in_target" not in render_report_json(
        ReportBuilder().build("b" * 12, "plain", "full", [table_result(
            "HR.PLAIN", ValidationStatus.FAIL, detail(
                changed=1, matched=9, problem_rows=[
                    {"key": [1], "problem": "changed", "columns": ["NAME"]}],
                problem_rows_total=1))]))


def test_html_escapes_keys_with_markup(report):
    html = render_html(report)
    assert NASTY_KEY not in html
    assert "&lt;b&gt;&amp;&#34;x&#34;" in html


def test_html_is_one_self_contained_file_without_scripts(report):
    html = render_html(report)
    assert "<script" not in html.lower() and "<link" not in html.lower()
    assert "src=" not in html and "http://" not in html and "https://" not in html
    assert "@media print" in html and "<svg" in html and "<style>" in html


def test_html_lists_at_most_the_limit_of_problem_rows_per_table():
    rows = [{"key": [i], "problem": "changed", "columns": ["NAME"]} for i in range(1, 121)]
    big = table_result("HR.MANY", ValidationStatus.FAIL, detail(
        changed=120, matched=880, problem_rows=rows, problem_rows_total=120))
    from app.reporting.report_builder import ReportBuilder

    report = ReportBuilder().build("f" * 12, "many", "full", [big])
    html = render_html(report)
    assert html.count("Different values</td>") == HTML_ROWS_PER_TABLE
    assert f"Showing the first {HTML_ROWS_PER_TABLE} of 120 listed rows" in html
    assert len(build_report_view(report).tables[0].table.rows_with_problems) == 120
    problems = list(csv.reader(io.StringIO(render_problem_rows_csv(report).decode("utf-8-sig"))))
    assert len(problems) == 121  # the CSV lists every one


def test_no_technical_word_appears_outside_the_technical_details(report, view):
    html = render_html(report)
    assert "<details>" in html
    plain_html = html.split("<details>")[0]
    assert not JARGON.search(re.sub(r"<style>.*?</style>", "", plain_html, flags=re.S))
    for name in ("summary.csv", "problem-rows.csv", "zip"):
        assert not JARGON.search(all_outputs(report, view)[name]), name
    friendly = json.loads(render_report_json(report))
    friendly.pop("technical")
    assert not JARGON.search(json.dumps(friendly, ensure_ascii=False))
    sheets = sheet_tables(view)
    for name in ("Summary", "Problem rows", "Not checked"):
        assert not JARGON.search(json.dumps(sheets[name], ensure_ascii=False)), name
    run_info = sheets["Run info"]["rows"]
    heading = next(i for i, row in enumerate(run_info) if row[0] == TEXT.section_technical)
    assert not JARGON.search(json.dumps(run_info[:heading], ensure_ascii=False))
    technical = " ".join(" ".join(row) for row in run_info[heading:])
    assert "full_data_compare" in render_technical_json(report) and "Run id" in technical


def test_the_technical_words_are_in_the_technical_details(report, view):
    html = render_html(report)
    technical = html.split("<details>")[1]
    assert "full_data_compare:HR.ORDERS" in technical and "FDV-ENC v3" in technical
    friendly = json.loads(render_report_json(report))
    assert friendly["technical"]["checks"][0]["check_id"]


# -- the content of the view ------------------------------------------------------------------


def test_every_status_and_category_has_wording():
    for status in ValidationStatus:
        assert report_view.status_view(status).label
    for category in ValidationCategory:
        assert report_view._AREAS[category][0]


def test_the_view_describes_each_table_in_plain_words(view):
    by_name = {item.name: item for item in view.items}
    assert by_name["HR.CUSTOMERS"].result == "All 1,000 rows match."
    assert by_name["HR.ORDERS"].result == (
        "1,204 different · 3 missing in target · 1 only in target of 48.2M rows")
    docs = by_name["HR.DOCS"]
    assert docs.status.label == "Matches, with notes" and docs.result.endswith(
        "2 columns were not compared.")
    assert by_name["HR.NO_KEY"].status.label == "Cannot be checked"
    assert by_name["HR.NO_KEY"].result.startswith("No primary key")
    big = by_name["HR.BIG"]
    assert big.table.stopped_early == "Part 2 of 2 failed to compare."
    assert "Stopped early" in big.result
    assert by_name["HR.CANCELLED"].table.stopped_early.startswith("The run was cancelled")


def test_problem_rows_are_ordered_and_named_like_the_screen(view):
    table = next(i for i in view.items if i.name == "HR.ORDERS").table
    assert [r.label for r in table.rows_with_problems] == [
        "Different values", "Different values", "Missing in target", "Only in target",
        "Duplicate key"]
    assert table.rows_with_problems[1].columns == ["AMOUNT", "STATUS"]
    assert table.problems_total == 1208
    assert table.list_note == "The list shows the first 5 of 1,208 problems."
    assert table.differing_columns[0].name == "STATUS"
    assert "drill" not in " ".join(table.notes)


def test_the_bar_covers_the_whole_width_and_never_hides_a_problem(view):
    table = next(i for i in view.items if i.name == "HR.ORDERS").table
    assert sum(s.width for s in table.bar) == pytest.approx(100, abs=0.05)
    assert all(s.width >= 1.4 for s in table.bar)  # one row in 48 million is still visible
    assert table.percent_matching == 99.99  # a table with problems is never shown as 100%


def test_an_incomplete_table_shows_what_was_not_compared_in_its_bar(view):
    big = next(i for i in view.items if i.name == "HR.BIG").table
    assert [s.kind for s in big.bar] == ["match", "different", "not_compared"]
    assert big.bar[-1].percent == pytest.approx(40.0, abs=0.01)
    done = next(i for i in view.items if i.name == "HR.CUSTOMERS").table
    assert [s.kind for s in done.bar] == ["match"]  # a finished table has no such part


def test_what_was_not_checked_lists_every_gap_with_its_reason(view):
    gaps = {(e.item, e.what): e.why for e in view.not_checked}
    assert gaps[("HR.DOCS", "Column DOC")] == "LOB column excluded (CLOB)"
    assert gaps[("HR.BIG", "Part of the rows")].startswith("Part 2 of 2 failed to compare.")
    assert gaps[("HR.T", "Everything in this item")] == "Cap exceeded"
    assert gaps[("Row-level data comparison", "Whole step")] == "The run stopped before this step."
    assert gaps[("Row counts", "Whole step")] == "Not selected for this run."


def test_the_headline_and_run_facts(view):
    assert view.headline == "5 of 12 items have differences and 1 could not be finished."
    assert view.overall.label == "Differences found"
    assert view.run.source_database == "Oracle 23.26.3.0.0"
    assert view.run.target_database == "Azure PostgreSQL 18.6"
    assert view.run.took == "10 min 33 s" and view.run.what_was_checked.endswith("only: HR.A, HR.B")


def test_an_empty_report_says_so():
    from app.reporting.report_builder import ReportBuilder

    empty = build_report_view(ReportBuilder().build("a" * 12, "none", "quick", []))
    assert empty.headline == TEXT.no_results and empty.summary.total == 0
    assert "No checks were run" in render_html(ReportBuilder().build("a" * 12, "none", "quick", []))


# -- JSON ---------------------------------------------------------------------------------------


def test_the_json_schema_is_published_and_current(report):
    published = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert published == ReportView.model_json_schema(), "run: python -m app.reporting.report_view"
    friendly = json.loads(render_report_json(report))
    assert friendly["schema_version"] == SCHEMA_VERSION == "1.0"
    assert set(friendly) <= set(published["properties"])
    assert ReportView.model_validate_json(render_report_json(report)) == build_report_view(report)


def test_the_technical_json_is_the_raw_dump_and_still_loads(report, tmp_path):
    raw = render_technical_json(report)
    assert raw == render_json(report)
    assert ValidationReport.model_validate_json(raw) == report
    assert "check_id" in raw and "coverage" in raw  # everything today's dump had
    service = ReportService(Settings(report_dir=tmp_path))
    service.save_json(report)
    assert service.report_path(report.migration_id).read_text(encoding="utf-8") == raw
    assert service.load(report.migration_id) == report  # stored and loaded in the technical form


# -- the API ------------------------------------------------------------------------------------


@pytest.fixture
async def client(report, tmp_path, monkeypatch):
    service = ReportService(Settings(report_dir=tmp_path))
    service.save_json(report)
    monkeypatch.setattr(routes, "_report_service", service)
    app = FastAPI()
    app.include_router(routes.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def test_every_export_has_a_route_and_a_sensible_file_name(client, report):
    mid = report.migration_id
    html = await client.get(f"/api/reports/{mid}.html")
    assert html.status_code == 200 and "Migration validation report" in html.text
    summary = await client.get(f"/api/reports/{mid}.csv")
    assert summary.content.startswith(b"\xef\xbb\xbf")
    assert 'filename="summary.csv"' in summary.headers["content-disposition"]
    package = await client.get(f"/api/reports/{mid}.csv.zip")
    assert zipfile.ZipFile(io.BytesIO(package.content)).namelist() == [
        "summary.csv", "problem-rows.csv"]
    assert f'filename="validation-{RUN}-csv.zip"' in package.headers["content-disposition"]
    excel = await client.get(f"/api/reports/{mid}.xlsx")
    assert excel.content[:2] == b"PK"
    assert f'filename="validation-{RUN}.xlsx"' in excel.headers["content-disposition"]
    friendly = await client.get(f"/api/reports/{mid}.json")
    assert friendly.json()["schema_version"] == "1.0"
    assert 'filename="report.json"' in friendly.headers["content-disposition"]
    technical = await client.get(f"/api/reports/{mid}.technical.json")
    assert ValidationReport.model_validate_json(technical.content) == report
    assert 'filename="report-technical.json"' in technical.headers["content-disposition"]
    stored = await client.get(f"/api/reports/{mid}")  # the screen's own endpoint is unchanged
    assert stored.json()["migration_id"] == mid and "results" in stored.json()
    schema = await client.get("/api/report-schema.json")
    assert schema.json() == ReportView.model_json_schema()


async def test_exports_of_an_unknown_report_are_404(client):
    for suffix in ("html", "csv", "csv.zip", "xlsx", "json", "technical.json"):
        assert (await client.get(f"/api/reports/nope.{suffix}")).status_code == 404, suffix
