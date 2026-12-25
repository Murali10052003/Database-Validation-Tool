"""The reader-friendly view of a validation report.

``build_report_view`` turns a :class:`~app.reporting.report_builder.ValidationReport` into one
:class:`ReportView`. **All user-facing wording lives here** (status labels, problem names, "not
checked" reasons, incomplete reasons, headers and section titles in :data:`TEXT`); the HTML, Excel,
CSV and JSON renderers only lay it out. Technical facts (check ids, settings, encoding rules,
timings) are collected under ``ReportView.technical`` and are the only place the technical words
appear.

Only counts, keys, column names and the validators' own messages appear in the view. Row values
never do, and the values of checks that could carry data (custom queries, sample data) are left
out. The JSON form of this model is the published ``report.json``; its JSON Schema is
``app/reporting/report.schema.json`` (regenerate with ``python -m app.reporting.report_view``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from app.core.enums import ValidationCategory, ValidationStatus
from app.models.result import FullCompareDetail, ValidationResult
from app.reporting.full_compare_summary import (
    compact,
    incomplete_info,
    mismatch_total,
)
from app.reporting.report_builder import ValidationReport, report_mode

SCHEMA_VERSION = "1.0"
SCHEMA_PATH = Path(__file__).with_name("report.schema.json")

# -- wording ------------------------------------------------------------------------------------


class _Text:
    """Every fixed string the exports show (titles, headers, sheet names)."""

    title = "Migration validation report"
    generated = "Generated"
    source_database = "Source database"
    target_database = "Target database"
    started = "Started"
    finished = "Finished"
    took = "Took"
    what_was_checked = "What was checked"
    run_name = "Name"

    section_summary = "Summary"
    section_tables = "Tables compared row by row"
    section_areas = "What was checked"
    section_attention = "Needs attention"
    section_problem_rows = "Rows with problems"
    section_not_checked = "What was not checked and why"
    section_technical = "Technical details"
    nothing_needs_attention = "Nothing needs attention."
    nothing_not_checked = "Everything that was selected was checked."

    count_matches = "Match"
    count_differences = "Differences found"
    count_notes = "Match, with notes"
    count_not_checked = "Not checked"
    count_could_not_finish = "Could not finish"

    col_table = "Table"
    col_item = "Item"
    col_target_name = "Target name"
    col_area = "Area"
    col_result = "Result"
    col_status = "Status"
    col_found = "What was found"
    col_what_it_checks = "What it checks"
    col_checked = "Checked"
    col_rows_source = "Rows in source"
    col_rows_target = "Rows in target"
    col_rows_match = "Rows that match"
    col_different = "Different values"
    col_missing = "Missing in target"
    col_only_target = "Only in target"
    col_duplicates = "Duplicate keys"
    col_percent = "Percent matching"
    col_omitted = "Columns not compared"
    col_notes = "Notes"
    col_next = "What to do"
    col_problem = "Problem"
    col_key_columns = "Key columns"
    col_key = "Key"
    col_differing = "Columns that differ"
    col_what = "What"
    col_why = "Why"
    col_setting = "Setting"
    col_value = "Value"
    col_comparison = "Comparison"
    col_source_value = "In the source"
    col_target_value = "In the target"

    sheet_summary = "Summary"
    sheet_problem_rows = "Problem rows"
    sheet_not_checked = "Not checked"
    sheet_run_info = "Run info"

    file_summary_csv = "summary.csv"
    file_problem_rows_csv = "problem-rows.csv"
    file_json = "report.json"
    file_technical_json = "report-technical.json"

    key_note_pk = "Each row is identified by the table's primary key"
    key_note_unique = "Each row is identified by the table's unique key"
    key_note_other = "Each row is identified by the table's key"
    list_shows_first = "The list shows the first {listed} of {total} problems."
    list_truncated_html = ("Showing the first {shown} of {listed} listed rows; the Excel and CSV "
                           "files list all of them.")
    columns_basis = "Counted over the first {rows} different rows that were looked into."
    null_in_target = "NULL in target"
    null_in_source = "NULL in source"
    rows_verified = "{rows} rows were verified."
    nothing_listed = "No individual rows are listed."
    no_results = "No checks were run, so nothing can be said about this migration."
    cancelled = "CANCELLED: the run was stopped by the user before it finished."
    cancelled_short = "CANCELLED run."
    cancelled_step = "The run was cancelled before this step."
    no_value_shown = "The values are not shown in reports."
    technical_intro = ("Identifiers, settings and timings for people who need to reproduce or "
                       "debug the run.")
    print_hint = "Use your browser's Print command to save this report as a PDF."

    tech_run_id = "Run id"
    tech_migration_id = "Report id"
    tech_profile = "Profile"
    tech_mode = "Mode"
    tech_discovery = "Reading the structure"
    tech_steps_reached = "Steps that ran"
    tech_steps_not_reached = "Steps not reached"
    tech_steps_not_selected = "Steps not selected"
    tech_source_version = "Source version"
    tech_target_version = "Target version"
    tech_settings = "Settings"
    tech_checks = "Checks"
    tech_check_id = "Check id"
    tech_category = "Category"
    tech_severity = "Severity"
    tech_duration = "Took"
    tech_scope = "Scope"
    tech_encoding = "Encoding version"
    tech_rules = "Normalisation rules"
    tech_key_kind = "Key kind"
    tech_workers = "Workers"
    tech_partitions = "Partitions"
    tech_fallback = "Why not split"
    tech_rate = "Rows per second"
    tech_resumed = "Resumed"
    tech_snapshot = "Snapshot consistent"
    tech_files = "Mismatch files"
    tech_failure = "Failure code"


TEXT = _Text()

# label, icon id (drawn as inline SVG / symbol), tone (colour class)
_STATUS: dict[ValidationStatus, tuple[str, str, str]] = {
    ValidationStatus.PASS: ("Matches", "check", "ok"),
    ValidationStatus.FAIL: ("Differences found", "cross", "bad"),
    ValidationStatus.WARNING: ("Matches, with notes", "alert", "warn"),
    ValidationStatus.SKIPPED: ("Not checked", "dash", "muted"),
    ValidationStatus.NOT_SUPPORTED: ("Cannot be checked", "dash", "muted"),
    ValidationStatus.ERROR: ("Could not finish", "cross", "bad"),
}
_STATUS_RANK = {s: i for i, s in enumerate((
    ValidationStatus.ERROR, ValidationStatus.FAIL, ValidationStatus.WARNING,
    ValidationStatus.NOT_SUPPORTED, ValidationStatus.SKIPPED, ValidationStatus.PASS))}
_STATUS_SENTENCE = {
    ValidationStatus.PASS: "Matches.",
    ValidationStatus.FAIL: "Differences found.",
    ValidationStatus.WARNING: "Matches, with notes.",
    ValidationStatus.SKIPPED: "This was not checked.",
    ValidationStatus.NOT_SUPPORTED: "This cannot be checked yet.",
    ValidationStatus.ERROR: "The check could not finish.",
}

PROBLEM_LABEL = {
    "changed": "Different values",
    "missing_in_target": "Missing in target",
    "extra_in_target": "Only in target",
    "duplicate_key": "Duplicate key",
}
_PROBLEM_ORDER = ["changed", "missing_in_target", "extra_in_target", "duplicate_key"]

# category -> (area label, what it checks); also the order of the areas
_AREAS: dict[ValidationCategory, tuple[str, str]] = {
    ValidationCategory.CONNECTIVITY: ("Connection", "Both databases can be reached."),
    ValidationCategory.SCHEMA: ("Schemas", "The schemas exist on both sides."),
    ValidationCategory.TABLE: ("Tables", "Every table exists on both sides."),
    ValidationCategory.COLUMN: ("Columns", "Columns exist and keep their size and null rules."),
    ValidationCategory.CONSTRAINT: ("Keys and constraints",
                                    "Primary keys, unique keys and other rules were carried over."),
    ValidationCategory.INDEX: ("Indexes", "Indexes were carried over."),
    ValidationCategory.SEQUENCE: ("Sequences", "Sequences and identity columns were carried over."),
    ValidationCategory.VIEW: ("Views", "Views exist on both sides."),
    ValidationCategory.ROUTINE: ("Routines", "Functions and procedures exist on both sides."),
    ValidationCategory.TRIGGER: ("Triggers", "Triggers exist on both sides."),
    ValidationCategory.PARTITION: ("Table partitioning", "Partitioned tables kept their layout."),
    ValidationCategory.COMPATIBILITY: ("Compatibility", "Known differences between the engines."),
    ValidationCategory.ROW_COUNT: ("Row counts", "Both sides hold the same number of rows."),
    ValidationCategory.NULL_COUNT: ("Empty values",
                                    "Columns hold the same number of empty values."),
    ValidationCategory.AGGREGATE: ("Totals", "Sums and averages of number columns agree."),
    ValidationCategory.CHECKSUM: ("Data fingerprints",
                                  "A fingerprint of the data is the same on both sides."),
    ValidationCategory.SAMPLE_DATA: ("Sample rows", "A sample of rows is the same on both sides."),
    ValidationCategory.REFERENTIAL_INTEGRITY: ("Linked rows",
                                               "Rows that point to other rows still find them."),
    ValidationCategory.CUSTOM_QUERY: ("Custom checks", "Checks written for this migration."),
    ValidationCategory.FULL_DATA: ("Row-level data comparison",
                                   "Every row is compared with its counterpart, matched by key."),
}
_AREA_ORDER = {category: i for i, category in enumerate(_AREAS)}

# Values of these checks may be data, so they are never shown (only the outcome is).
_VALUE_HIDDEN = {ValidationCategory.CUSTOM_QUERY, ValidationCategory.SAMPLE_DATA,
                 ValidationCategory.CHECKSUM}
_STAGE_LABEL = {
    "connectivity": "Connection test", "discovery": "Reading the database structure",
    "schema": "Structure checks", "constraints": "Keys and constraints", "indexes": "Indexes",
    "sequences": "Sequences", "views": "Views", "routines": "Routines", "triggers": "Triggers",
    "partitions": "Table partitioning", "rules": "Compatibility rules",
    "row_count": "Row counts", "null_count": "Empty values", "aggregate": "Totals",
    "referential_integrity": "Linked rows", "checksum": "Data fingerprints",
    "custom_query": "Custom checks", "full_data_compare": "Row-level data comparison",
}
_PROFILE_LABEL = {"QUICK": "Quick", "STANDARD": "Standard", "FULL": "Full", "CUSTOM": "Custom"}
_ENGINE_LABEL = {"oracle": "Oracle", "azure_postgresql": "Azure PostgreSQL",
                 "postgresql": "PostgreSQL", "mysql": "MySQL", "azure_mysql": "Azure MySQL",
                 "sqlserver": "SQL Server", "azure_sql": "Azure SQL"}
_CONNECTION_NAME = {"SOURCE": "Source database", "TARGET": "Target database"}

_FAILURE_TEXT = {
    "stall_timeout": "A database stopped sending rows for too long.",
    "key_type_mismatch": "The key has a different type in the two databases.",
    "unsupported_value": "A value could not be compared.",
    "not_supported": "This table cannot be compared row by row.",
    "error": "A database error stopped the comparison.",
}
# Plain replacements for the technical words in the notes the comparison writes.
_NOTE_REWRITES = (
    ("column drill-down covers fewer", "the list of differing columns covers fewer"),
    ("column drill-down is not supported", "finding the differing columns is not supported"),
    ("column drill-down failed", "finding the differing columns failed"),
    ("drill-down", "column check"),
    ("partitions", "parts"), ("partition", "part"),
)

# -- the view model -----------------------------------------------------------------------------


class StatusView(BaseModel):
    code: str = Field(description="pass, fail, warning, skipped, not_supported or error")
    label: str = Field(description="Plain-language name of the status")
    icon: str = Field(description="check, cross, alert or dash")
    tone: str = Field(description="ok, bad, warn or muted (colour class)")


class BarSegment(BaseModel):
    kind: str = Field(description=(
        "match, different, missing, only_in_target, duplicate or not_compared"))
    label: str
    percent: float = Field(description="Share of all rows considered, 0-100")
    start: float = Field(description="Where the segment starts on a 0-100 bar")
    width: float = Field(description="Drawn width on a 0-100 bar (never invisible when nonzero)")


class ProblemRowView(BaseModel):
    problem: str = Field(description="changed, missing_in_target, extra_in_target or duplicate_key")
    label: str
    key: list[str] = Field(description="The key values as text, one per key column; NULL for null")
    columns: list[str] = Field(default_factory=list,
                               description="Names of the columns that differ")
    null_changes: dict[str, str] = Field(
        default_factory=dict,
        description="Of those columns, which became NULL on one side only: null_in_target "
                    "(the source has a value) or null_in_source (the target has a value)")

    @model_serializer(mode="wrap")
    def _omit_empty_null_changes(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        data = handler(self)
        if not data.get("null_changes"):
            data.pop("null_changes", None)
        return data


class ColumnCount(BaseModel):
    name: str
    rows: int
    null_in_target: int = Field(default=0, description="Rows where the target is NULL")
    null_in_source: int = Field(default=0, description="Rows where the source is NULL")

    @model_serializer(mode="wrap")
    def _omit_zero_null_counts(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        data = handler(self)
        for key in ("null_in_target", "null_in_source"):
            if not data.get(key):
                data.pop(key, None)
        return data


class OmittedColumnView(BaseModel):
    name: str
    reason: str


class TableDetail(BaseModel):
    """What a row-by-row comparison of one table found. Counts, keys and column names only."""

    key_columns: list[str] = Field(default_factory=list)
    key_note: str | None = None
    rows_in_source: int = 0
    rows_in_target: int = 0
    rows_verified: int = Field(default=0, description="Source rows that were actually compared")
    rows_matching: int = 0
    different_values: int = 0
    missing_in_target: int = 0
    only_in_target: int = 0
    duplicate_keys: int = 0
    percent_matching: float | None = None
    bar: list[BarSegment] = Field(default_factory=list)
    sentence: str
    rows_with_problems: list[ProblemRowView] = Field(default_factory=list)
    problems_total: int = 0
    list_note: str | None = None
    differing_columns: list[ColumnCount] = Field(default_factory=list)
    differing_columns_note: str | None = None
    omitted_columns: list[OmittedColumnView] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    stopped_early: str | None = Field(
        default=None, description="Why the comparison did not cover every row, when it did not")
    next_steps: list[str] = Field(default_factory=list)


class ItemView(BaseModel):
    """One thing that was checked: a table compared row by row, or one standard check."""

    name: str
    target_name: str | None = None
    area: str
    status: StatusView
    result: str = Field(description="One plain sentence")
    details: list[str] = Field(default_factory=list)
    found_in_source: str | None = None
    found_in_target: str | None = None
    table: TableDetail | None = None


class AreaView(BaseModel):
    area: str
    what_it_checks: str
    total: int = 0
    matches: int = 0
    differences: int = 0
    match_with_notes: int = 0
    not_checked: int = 0
    could_not_finish: int = 0


class NotCheckedView(BaseModel):
    item: str
    area: str
    what: str
    why: str


class SummaryView(BaseModel):
    total: int = 0
    matches: int = 0
    differences: int = 0
    match_with_notes: int = 0
    not_checked: int = 0
    could_not_finish: int = 0


class RunView(BaseModel):
    name: str
    generated: str
    started: str | None = None
    finished: str | None = None
    took: str | None = None
    source_database: str | None = None
    target_database: str | None = None
    what_was_checked: str
    warning: str | None = None


class TechnicalCheck(BaseModel):
    item: str
    check_id: str
    category: str
    severity: str
    duration_ms: int | None = None
    duration_scope: str | None = None
    scope: str | None = None
    encoding_version: str | None = None
    normalisation_rules: dict[str, Any] = Field(default_factory=dict)
    key_kind: str | None = None
    workers: int | None = None
    partitions: int | None = None
    fallback_reason: str | None = None
    rows_per_sec: float | None = None
    resumed: bool | None = None
    snapshot_consistent: bool | None = None
    mismatch_files: int | None = None
    failure_code: str | None = None


class TechnicalView(BaseModel):
    """The only place check ids, settings, encoding and timings appear."""

    run_id: str | None = None
    migration_id: str
    profile: str
    mode: str
    discovery_mode: str | None = None
    stages_reached: list[str] = Field(default_factory=list)
    stages_not_reached: list[str] = Field(default_factory=list)
    stages_not_selected: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
    source_version: str | None = None
    target_version: str | None = None
    checks: list[TechnicalCheck] = Field(default_factory=list)


class ReportView(BaseModel):
    """The friendly report: the content of ``report.json`` and of every other export."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = SCHEMA_VERSION
    title: str
    headline: str
    overall: StatusView
    summary: SummaryView
    run: RunView
    areas: list[AreaView] = Field(default_factory=list)
    items: list[ItemView] = Field(default_factory=list)
    not_checked: list[NotCheckedView] = Field(default_factory=list)
    technical: TechnicalView

    # -- conveniences the renderers share (no wording here) --

    @property
    def tables(self) -> list[ItemView]:
        return [item for item in self.items if item.table is not None]

    @property
    def checks(self) -> list[ItemView]:
        return [item for item in self.items if item.table is None]

    @property
    def attention(self) -> list[ItemView]:
        """Checks that are not a plain match, worst first (tables are listed separately)."""
        return [item for item in self.checks if item.status.code != "pass"]


# -- formatting helpers -------------------------------------------------------------------------


def _n(value: int) -> str:
    return f"{value:,}"


def _plural(value: int, one: str, many: str) -> str:
    return f"{_n(value)} {one if value == 1 else many}"


def status_view(status: ValidationStatus) -> StatusView:
    label, icon, tone = _STATUS[status]
    return StatusView(code=status.value.lower(), label=label, icon=icon, tone=tone)


def human_duration(milliseconds: int | None) -> str | None:
    if milliseconds is None:
        return None
    seconds = milliseconds / 1000
    if seconds < 1:
        return f"{milliseconds} ms"
    if seconds < 60:
        return f"{seconds:.1f} s".replace(".0 s", " s")
    minutes, rest = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes} min {rest} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _when(value) -> str | None:
    return None if value is None else value.strftime("%Y-%m-%d %H:%M UTC")


def _plain_note(note: str) -> str:
    text = note
    for old, new in _NOTE_REWRITES:
        text = text.replace(old, new)
    return _cap(text)


def _cap(text: str) -> str:
    """The text starting with a capital letter (the validators write lower-case fragments)."""
    return text[:1].upper() + text[1:]


def _database(info) -> str | None:
    if info is None:
        return None
    engine = _ENGINE_LABEL.get(info.database_type.value, info.database_type.value)
    match = re.search(r"\d+(?:\.\d+)+|\d+", info.version or "")
    return f"{engine} {match.group()}" if match else engine


def _safe_value(value: Any) -> str | None:
    """A count, flag or short label as text; anything that could be data is left out."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return _n(value)
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    text = str(value)
    return text if len(text) <= 80 else None


def _key_text(part: Any) -> str:
    return "NULL" if part is None else part if isinstance(part, str) else str(part)


def _unique(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    return [line for line in lines if line and not (line in seen or seen.add(line))]


# -- full-data tables ---------------------------------------------------------------------------


def incomplete_text(detail: FullCompareDetail) -> str | None:
    """Plain words for why a comparison stopped before every row was compared."""
    info = incomplete_info(detail)
    if info is None:
        return None
    if info.kind == "cancelled":
        return "The run was cancelled before every row was compared."
    if info.kind == "order_violation":
        return "The two databases sorted the key differently, so the comparison could not continue."
    if info.kind == "partition_failed":
        if info.failed_parts == 1:
            return f"Part {info.first_failed_no + 1} of {info.total_parts} failed to compare."
        return f"{info.failed_parts} of {info.total_parts} parts failed to compare."
    if info.kind == "row_cap":
        return "The comparison stopped at the row limit that was set."
    return _FAILURE_TEXT.get(info.failure, "The comparison stopped before every row was compared.")


def _table_sentence(detail: FullCompareDetail) -> str:
    problems = mismatch_total(detail)
    if incomplete_info(detail) is not None:
        if problems == 0:
            return "No problems found in the rows that were checked."
        return f"{_plural(problems, 'problem', 'problems')} found in the rows that were checked."
    if problems == 0:
        return f"All {_n(detail.source_rows)} rows match."
    return (f"{_plural(problems, 'problem', 'problems')} found in "
            f"{_plural(detail.source_rows, 'row', 'rows')}.")


def _table_result(detail: FullCompareDetail) -> str:
    """One line such as ``1,204 different · 3 missing in target of 48.2M rows``."""
    duplicates = detail.duplicate_source_keys + detail.duplicate_target_keys
    parts = [f"{_n(count)} {label}" for count, label in (
        (detail.changed, "different"), (detail.missing_in_target, "missing in target"),
        (detail.extra_in_target, "only in target"), (duplicates, "duplicate keys")) if count]
    reason = incomplete_text(detail)
    if not parts:
        return (f"Stopped early: {reason}" if reason
                else f"All {compact(detail.source_rows)} rows match.")
    text = " · ".join(parts) + f" of {compact(detail.source_rows)} rows"
    return f"{text}. Stopped early: {reason}" if reason else text


def _bar(detail: FullCompareDetail) -> list[BarSegment]:
    duplicates = detail.duplicate_source_keys + detail.duplicate_target_keys
    seen = detail.matched + detail.changed + detail.missing_in_target
    not_compared = max(detail.source_rows - seen, 0) if incomplete_info(detail) else 0
    parts = [("match", "Match", detail.matched), ("different", "Different values", detail.changed),
             ("missing", "Missing in target", detail.missing_in_target),
             ("only_in_target", "Only in target", detail.extra_in_target),
             ("duplicate", "Duplicate keys", duplicates),
             ("not_compared", "Not compared", not_compared)]
    total = sum(count for _k, _l, count in parts)
    if total <= 0:
        return []
    shown = [(kind, label, count, max(100 * count / total, 1.5) if count else 0.0)
             for kind, label, count in parts]
    scale = 100 / sum(width for *_rest, width in shown)  # keep the drawn widths adding up to 100
    segments, start = [], 0.0
    for kind, label, count, width in shown:
        if not count:
            continue
        drawn = round(width * scale, 2)
        segments.append(BarSegment(kind=kind, label=label, percent=round(100 * count / total, 2),
                                   start=round(start, 2), width=drawn))
        start += drawn
    return segments


def _next_steps(detail: FullCompareDetail, status: ValidationStatus) -> list[str]:
    steps: list[str] = []
    info = incomplete_info(detail)
    if info is not None:
        steps.append({
            "cancelled": "The run was cancelled. Run it again, or resume it, to compare the rest.",
            "partition_failed": ("Part of the table failed to compare. Run it again, or resume "
                                 "the run to redo only the failed parts."),
            "order_violation": ("The two databases sort the key differently. Check the sort "
                                "settings (collation in PostgreSQL, NLS in Oracle)."),
            "row_cap": ("The comparison stopped at the row limit. Raise the limit, or remove it, "
                        "to compare every row."),
        }.get(info.kind, "Find out why the comparison stopped, then run it again."))
    if detail.missing_in_target or detail.extra_in_target:
        steps.append("Some rows exist in only one database. Check the data load, the filters and "
                     "the deletes that ran on either side.")
    if detail.changed:
        steps.append("Some rows hold different values. Check the data types and conversions of "
                     "the listed columns, then look at a few of the listed keys in both databases.")
    if detail.duplicate_source_keys or detail.duplicate_target_keys:
        steps.append("Some keys appear more than once. Check the primary or unique key on the "
                     "target.")
    if status == ValidationStatus.NOT_SUPPORTED:
        steps.append("This table has no usable key. Add a primary or unique key.")
    if not steps and status == ValidationStatus.WARNING:
        steps.append("Read the notes: the rows match, with some caveats.")
    return steps


def _table_detail(detail: FullCompareDetail, status: ValidationStatus) -> TableDetail:
    kind = {"primary_key": TEXT.key_note_pk, "unique": TEXT.key_note_unique}.get(
        detail.key_kind or "", TEXT.key_note_other)
    key_note = f"{kind}: {', '.join(detail.key_columns)}" if detail.key_columns else None
    rows = sorted(
        (ProblemRowView(problem=p.problem, label=PROBLEM_LABEL[p.problem],
                        key=[_key_text(part) for part in p.key], columns=list(p.columns),
                        null_changes=dict(p.null_changes))
         for p in detail.problem_rows),
        key=lambda row: _PROBLEM_ORDER.index(row.problem))  # stable: key order is kept
    total = mismatch_total(detail)
    note = (TEXT.list_shows_first.format(listed=_n(len(rows)), total=_n(total))
            if rows and len(rows) < total else None)
    percent = None
    if detail.source_rows > 0:
        exact = min(detail.matched, detail.source_rows) / detail.source_rows * 100
        # never show a table with problems as 100%
        percent = round(min(exact, 99.99) if total else exact, 2)
    columns = [ColumnCount(
                   name=name, rows=count,
                   null_in_target=detail.null_differences.get(name, {}).get("null_in_target", 0),
                   null_in_source=detail.null_differences.get(name, {}).get("null_in_source", 0))
               for name, count in sorted(detail.changed_column_counts.items(),
                                         key=lambda pair: (-pair[1], pair[0]))]
    return TableDetail(
        key_columns=list(detail.key_columns), key_note=key_note,
        rows_in_source=detail.source_rows, rows_in_target=detail.target_rows,
        rows_verified=detail.rows_verified,
        rows_matching=detail.matched, different_values=detail.changed,
        missing_in_target=detail.missing_in_target, only_in_target=detail.extra_in_target,
        duplicate_keys=detail.duplicate_source_keys + detail.duplicate_target_keys,
        percent_matching=percent, bar=_bar(detail), sentence=_table_sentence(detail),
        rows_with_problems=rows, problems_total=total, list_note=note,
        differing_columns=columns,
        differing_columns_note=(TEXT.columns_basis.format(rows=_n(detail.drill_down_rows))
                                if columns and detail.drill_down_rows else None),
        omitted_columns=[OmittedColumnView(name=c.name, reason=c.reason)
                         for c in detail.omitted_columns],
        notes=_unique([_plain_note(note) for note in detail.notes]),
        stopped_early=incomplete_text(detail), next_steps=_next_steps(detail, status))


def _full_data_item(result: ValidationResult) -> ItemView:
    detail = result.full_compare
    assert detail is not None
    status = result.status
    name = result.source_object or result.target_object or result.check_id
    if status in {ValidationStatus.NOT_SUPPORTED, ValidationStatus.SKIPPED}:
        reason = _cap(result.message or _STATUS_SENTENCE[status])
        table = _table_detail(detail, status)
        table.sentence = reason
        outcome = reason
    elif status == ValidationStatus.ERROR:
        outcome = f"The comparison could not finish. {incomplete_text(detail) or ''}".strip()
        table = _table_detail(detail, status)
    else:
        table = _table_detail(detail, status)
        outcome = _table_result(detail)
        if table.omitted_columns and not mismatch_total(detail) and not table.stopped_early:
            outcome += (f" {_plural(len(table.omitted_columns), 'column was', 'columns were')} "
                        "not compared.")
    return ItemView(
        name=name, target_name=_target_name(result), area=_AREAS[result.category][0],
        status=status_view(status), result=outcome, table=table)


# -- standard checks ----------------------------------------------------------------------------


def _target_name(result: ValidationResult) -> str | None:
    source, target = result.source_object, result.target_object
    if not target or (source and source.lower() == target.lower()):
        return None
    return target


def _check_item(result: ValidationResult) -> ItemView:
    status = result.status
    category = result.category
    name = _CONNECTION_NAME.get(result.source_object or "") or (
        result.source_object or result.target_object or _AREAS[category][0])
    hidden = category in _VALUE_HIDDEN
    if hidden and status in {ValidationStatus.FAIL, ValidationStatus.WARNING}:
        outcome, details = f"The two results differ. {TEXT.no_value_shown}", []
        if status == ValidationStatus.WARNING:
            outcome = f"Matches, with notes. {TEXT.no_value_shown}"
    elif status == ValidationStatus.ERROR:
        outcome = f"The check could not finish. {result.error}".strip() if result.error \
            else _STATUS_SENTENCE[status]
        details = []
    else:
        first = result.message or (result.differences[0] if result.differences else None)
        outcome = _cap(first) if first else _STATUS_SENTENCE[status]
        details = _unique([_cap(line) for line in [
            *result.differences, *([result.message] if result.message else [])]])
        details = [line for line in details if line != outcome]
        if hidden:
            details = []
    found_source = found_target = None
    if not hidden and status in {ValidationStatus.FAIL, ValidationStatus.WARNING}:
        found_source, found_target = _safe_value(result.source_value), _safe_value(
            result.target_value)
    return ItemView(
        name=name, target_name=_target_name(result), area=_AREAS[category][0],
        status=status_view(status), result=outcome, details=details,
        found_in_source=found_source, found_in_target=found_target)


# -- the report ---------------------------------------------------------------------------------


def _headline(summary: SummaryView, tables: int, checks: int) -> str:
    total = summary.total
    if total == 0:
        return TEXT.no_results
    noun = "tables" if checks == 0 else ("checks" if tables == 0 else "items")
    differences, unfinished = summary.differences, summary.could_not_finish
    have = "has" if differences == 1 else "have"
    if differences and unfinished:
        return (f"{_n(differences)} of {_n(total)} {noun} {have} differences and "
                f"{_n(unfinished)} could not be finished.")
    if differences:
        return f"{_n(differences)} of {_n(total)} {noun} {have} differences."
    if unfinished:
        return f"{_n(unfinished)} of {_n(total)} {noun} could not be finished."
    notes = []
    if summary.match_with_notes:
        notes.append(f"{_n(summary.match_with_notes)} match with notes")
    if summary.not_checked:
        notes.append(f"{_n(summary.not_checked)} could not be checked")
    if notes:
        return f"No differences were found, but {' and '.join(notes)}."
    return f"Everything that was checked matches ({_n(total)} {noun})."


def _counts(items: list[ItemView]) -> SummaryView:
    def count(code: str) -> int:
        return sum(1 for item in items if item.status.code == code)

    return SummaryView(
        total=len(items), matches=count("pass"), differences=count("fail"),
        match_with_notes=count("warning"),
        not_checked=count("skipped") + count("not_supported"), could_not_finish=count("error"))


def _areas(results: list[ValidationResult]) -> list[AreaView]:
    areas: dict[ValidationCategory, AreaView] = {}
    for result in results:
        label, what = _AREAS[result.category]
        area = areas.setdefault(result.category, AreaView(area=label, what_it_checks=what))
        area.total += 1
        status = result.status
        if status == ValidationStatus.PASS:
            area.matches += 1
        elif status == ValidationStatus.FAIL:
            area.differences += 1
        elif status == ValidationStatus.WARNING:
            area.match_with_notes += 1
        elif status == ValidationStatus.ERROR:
            area.could_not_finish += 1
        else:
            area.not_checked += 1
    return [areas[category] for category in sorted(areas, key=_AREA_ORDER.__getitem__)]


def _not_checked(items: list[ItemView], report: ValidationReport) -> list[NotCheckedView]:
    entries: list[NotCheckedView] = []
    for item in items:
        code = item.status.code
        if code in {"skipped", "not_supported", "error"}:
            entries.append(NotCheckedView(
                item=item.name, area=item.area, what="Everything in this item", why=item.result))
        elif item.table is not None and item.table.stopped_early:
            verified = TEXT.rows_verified.format(rows=_n(item.table.rows_verified))
            entries.append(NotCheckedView(
                item=item.name, area=item.area, what="Part of the rows",
                why=f"{item.table.stopped_early} {verified}"))
        if item.table is not None and code not in {"skipped", "not_supported"}:
            entries.extend(
                NotCheckedView(item=item.name, area=item.area, what=f"Column {c.name}",
                               why=c.reason) for c in item.table.omitted_columns)
    coverage = report.coverage
    if coverage is not None:
        for stage in coverage.not_reached_stages:
            entries.append(NotCheckedView(
                item=_STAGE_LABEL.get(stage, stage), area="Run", what="Whole step",
                why=TEXT.cancelled_step if coverage.cancelled
                else "The run stopped before this step."))
        for stage in coverage.not_selected_stages:
            entries.append(NotCheckedView(
                item=_STAGE_LABEL.get(stage, stage), area="Run", what="Whole step",
                why="Not selected for this run."))
    return entries


def _technical(report: ValidationReport, items: list[ItemView],
               results: list[ValidationResult]) -> TechnicalView:
    coverage = report.coverage
    checks = []
    for item, result in zip(items, results, strict=True):
        detail = result.full_compare
        checks.append(TechnicalCheck(
            item=item.name, check_id=result.check_id, category=result.category.value,
            severity=result.severity.value, duration_ms=result.duration_ms,
            duration_scope=result.duration_scope, scope=result.validation_scope,
            encoding_version=detail.encoding_version if detail else None,
            normalisation_rules=dict(detail.normalisation) if detail else {},
            key_kind=detail.key_kind if detail else None,
            workers=detail.workers if detail else None,
            partitions=len(detail.partitions) if detail else None,
            fallback_reason=detail.fallback_reason if detail else None,
            rows_per_sec=detail.rows_per_sec if detail else None,
            resumed=detail.resumed if detail else None,
            snapshot_consistent=detail.snapshot_consistent if detail else None,
            mismatch_files=len(detail.mismatch_files) if detail else None,
            failure_code=detail.failure if detail else None))
    settings: dict[str, Any] = {}
    if coverage is not None:
        settings = {"sample_limit": coverage.sample_limit,
                    "snapshot_consistent": coverage.snapshot_consistent,
                    "schema_options": dict(coverage.schema_options)}
        if coverage.checksum_limit is not None:
            settings = {"checksum_limit": coverage.checksum_limit, **settings}
    return TechnicalView(
        run_id=report.run_id, migration_id=report.migration_id, profile=report.profile.value,
        mode=_mode(report), discovery_mode=coverage.discovery_mode if coverage else None,
        stages_reached=list(coverage.reached_stages) if coverage else [],
        stages_not_reached=list(coverage.not_reached_stages) if coverage else [],
        stages_not_selected=list(coverage.not_selected_stages) if coverage else [],
        settings=settings, source_version=report.source.version if report.source else None,
        target_version=report.target.version if report.target else None, checks=checks)


def _mode(report: ValidationReport) -> str:
    return report_mode(report)


def _what_was_checked(report: ValidationReport, mode: str) -> str:
    if mode == "full_data":
        text = "Every row of every table that has a key, compared row by row"
    else:
        profile = _PROFILE_LABEL.get(report.profile.value, report.profile.value)
        text = f"Standard checks ({profile} profile)"
        if report.coverage is not None and report.coverage.include_row_comparison:
            text += ", plus every row of every table that has a key compared row by row"
    included = report.coverage.included_objects if report.coverage else []
    if included:
        shown = ", ".join(included[:5])
        if len(included) > 5:
            shown += f" and {len(included) - 5} more"
        text += f"; only: {shown}"
    return text


def build_report_view(report: ValidationReport) -> ReportView:
    """The friendly view of ``report``: the single source of every export's wording."""
    ordered = sorted(report.results, key=lambda r: (
        _STATUS_RANK[r.status], _AREA_ORDER[r.category],
        (r.source_object or r.target_object or r.check_id).lower()))
    items = [_full_data_item(r) if r.full_compare is not None else _check_item(r)
             for r in ordered]
    summary = _counts(items)
    mode = _mode(report)
    cancelled = report.coverage is not None and report.coverage.cancelled
    tables = sum(1 for item in items if item.table is not None)
    run = RunView(
        name=report.migration_name, generated=_when(report.generated_at) or "",
        started=_when(report.started_at), finished=_when(report.finished_at),
        took=human_duration(report.duration_ms), source_database=_database(report.source),
        target_database=_database(report.target),
        what_was_checked=_what_was_checked(report, mode),
        warning=" ".join(filter(None, [
            TEXT.cancelled if cancelled else None,
            report.coverage.metadata_warning if report.coverage else None])) or None)
    headline = _headline(summary, tables, len(items) - tables)
    return ReportView(
        title=TEXT.title, headline=f"{TEXT.cancelled_short} {headline}" if cancelled else headline,
        overall=status_view(report.overall_status), summary=summary, run=run,
        areas=_areas(ordered), items=items, not_checked=_not_checked(items, report),
        technical=_technical(report, items, ordered))


def report_schema() -> dict[str, Any]:
    """The JSON Schema of ``report.json``."""
    return ReportView.model_json_schema()


# -- tables shared by the CSV and Excel exports -------------------------------------------------


def summary_headers() -> list[str]:
    return [TEXT.col_status, TEXT.col_item, TEXT.col_target_name, TEXT.col_area, TEXT.col_result,
            TEXT.col_found, TEXT.col_rows_source, TEXT.col_rows_target, TEXT.col_rows_match,
            TEXT.col_different, TEXT.col_missing, TEXT.col_only_target, TEXT.col_duplicates,
            TEXT.col_percent, TEXT.col_omitted, TEXT.col_notes, TEXT.col_next]


def summary_rows(view: ReportView) -> list[list[Any]]:
    """One row per item (every table and every check), worst first; numbers stay numbers."""
    rows: list[list[Any]] = []
    for item in view.items:
        table = item.table
        found = []
        if item.found_in_source is not None or item.found_in_target is not None:
            found.append(f"{TEXT.col_source_value}: {item.found_in_source or '–'}; "
                         f"{TEXT.col_target_value}: {item.found_in_target or '–'}")
        found.extend(item.details)
        row: list[Any] = [item.status.label, item.name, item.target_name or "", item.area,
                          item.result, "; ".join(found)]
        if table is None:
            row.extend([""] * 11)
        else:
            row.extend([
                table.rows_in_source, table.rows_in_target, table.rows_matching,
                table.different_values, table.missing_in_target, table.only_in_target,
                table.duplicate_keys,
                "" if table.percent_matching is None else table.percent_matching,
                "; ".join(f"{c.name} ({c.reason})" for c in table.omitted_columns),
                "; ".join(table.notes), " ".join(table.next_steps)])
        rows.append(row)
    return rows


def summary_tones(view: ReportView) -> list[str]:
    return [item.status.tone for item in view.items]


def problem_headers() -> list[str]:
    return [TEXT.col_table, TEXT.col_problem, TEXT.col_key_columns, TEXT.col_key,
            TEXT.col_differing]


def _column_text(row: ProblemRowView) -> str:
    """The differing columns of a problem row, naming the side that became NULL."""
    labels = {"null_in_target": TEXT.null_in_target, "null_in_source": TEXT.null_in_source}
    return ", ".join(
        f"{name} ({labels[row.null_changes[name]]})" if name in row.null_changes else name
        for name in row.columns)


def problem_rows(view: ReportView) -> list[list[Any]]:
    """Every listed problem row of every table: table, problem, key columns, key, columns."""
    return [[item.name, row.label, ", ".join(item.table.key_columns), " | ".join(row.key),
             _column_text(row)]
            for item in view.tables if item.table for row in item.table.rows_with_problems]


def not_checked_headers() -> list[str]:
    return [TEXT.col_item, TEXT.col_area, TEXT.col_what, TEXT.col_why]


def not_checked_rows(view: ReportView) -> list[list[Any]]:
    return [[e.item, e.area, e.what, e.why] for e in view.not_checked]


def run_info_rows(view: ReportView) -> list[tuple[str, str]]:
    """Plain run facts, then the technical ones under their own heading (empty value)."""
    run = view.run
    rows = [(TEXT.run_name, run.name), (TEXT.col_status, view.overall.label),
            (TEXT.section_summary, view.headline), (TEXT.what_was_checked, run.what_was_checked),
            (TEXT.source_database, run.source_database or ""),
            (TEXT.target_database, run.target_database or ""), (TEXT.started, run.started or ""),
            (TEXT.finished, run.finished or ""), (TEXT.took, run.took or ""),
            (TEXT.generated, run.generated)]
    rows = [(label, value) for label, value in rows if value]
    return [*rows, (TEXT.section_technical, ""), *technical_rows(view)]


LEGEND = [("match", "Match"), ("different", "Different values"), ("missing", "Missing in target"),
          ("only_in_target", "Only in target"), ("duplicate", "Duplicate keys"),
          ("not_compared", "Not compared")]


def _flat(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_flat(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(_flat(v) for v in value)
    return str(value)


def technical_rows(view: ReportView) -> list[tuple[str, str]]:
    """The run-level technical facts as ``(label, text)`` rows (HTML and Excel share them)."""
    tech = view.technical
    rows = [(TEXT.tech_run_id, tech.run_id), (TEXT.tech_migration_id, tech.migration_id),
            (TEXT.tech_profile, tech.profile), (TEXT.tech_mode, tech.mode),
            (TEXT.tech_discovery, tech.discovery_mode),
            (TEXT.tech_steps_reached, tech.stages_reached),
            (TEXT.tech_steps_not_reached, tech.stages_not_reached),
            (TEXT.tech_steps_not_selected, tech.stages_not_selected),
            (TEXT.tech_source_version, tech.source_version),
            (TEXT.tech_target_version, tech.target_version),
            (TEXT.tech_settings, tech.settings)]
    return [(label, _flat(value)) for label, value in rows if _flat(value)]


def technical_check_headers() -> list[str]:
    return [TEXT.col_item, TEXT.tech_check_id, TEXT.tech_category, TEXT.tech_severity,
            TEXT.tech_duration, TEXT.tech_scope, TEXT.tech_encoding, TEXT.tech_key_kind,
            TEXT.tech_workers, TEXT.tech_partitions, TEXT.tech_fallback, TEXT.tech_rate,
            TEXT.tech_resumed, TEXT.tech_snapshot, TEXT.tech_files, TEXT.tech_failure,
            TEXT.tech_rules]


def technical_check_rows(view: ReportView) -> list[list[str]]:
    return [[c.item, c.check_id, c.category, c.severity,
             human_duration(c.duration_ms) or "", c.scope or "", c.encoding_version or "",
             c.key_kind or "", _flat(c.workers), _flat(c.partitions), c.fallback_reason or "",
             _flat(c.rows_per_sec), _flat(c.resumed), _flat(c.snapshot_consistent),
             _flat(c.mismatch_files), c.failure_code or "", _flat(c.normalisation_rules)]
            for c in view.technical.checks]


def write_schema(path: Path = SCHEMA_PATH) -> Path:
    path.write_text(json.dumps(report_schema(), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


if __name__ == "__main__":  # pragma: no cover - regenerates the published schema
    print(f"wrote {write_schema()}")
