# Reports and Exports

Every report is written for the person who has to decide whether the migration is good, not for the
person who built the validator. One plain-language **report view** (`app/reporting/report_view.py`)
holds *all* the wording: status names ("Matches", "Differences found", "Matches, with notes",
"Not checked", "Cannot be checked", "Could not finish"), problem names ("Different values",
"Missing in target", "Only in target"), the reasons something was not checked, and why a
comparison stopped early. The HTML, Excel, CSV and JSON exports only lay that view out, so they
always say the same thing. Standard checks and row-by-row (full data) results are both covered, in one report when a run did both.
**Row values never appear**: only counts, keys, column names and the validators' own messages; the
values of checks that could hold data (custom queries, sample data, fingerprints) are left out.

| Export | Who it is for | What is in it |
| --- | --- | --- |
| **HTML** (`.html`, "View HTML") | Managers and reviewers; e-mail or print it | One self-contained page (inline CSS and SVG, no scripts, print styles). A headline sentence, counts, a per-table summary with status icons and a bar of how many rows match, "Rows with problems" per table (the first 50 are listed; Excel and CSV list all), "What was not checked and why", and a collapsed **Technical details** section |
| **Excel** (`validation-<run>.xlsx`, "Excel") | Analysts who filter and sort | Sheets **Summary**, **Problem rows**, **Not checked** and **Run info**, with status colours, an autofilter and a frozen header row on every sheet, and column widths that fit. Text is never stored as a formula |
| **CSV** (`.csv.zip`, "CSV") | People loading the results into other tools | `summary.csv` (one row per table or check) and `problem-rows.csv` (one row per listed problem row: table, problem, key columns, key, columns that differ; a column that became NULL on one side only is shown as `NAME (NULL in target)` or `NAME (NULL in source)`), plain headers, UTF-8 **with a BOM** so Excel shows Japanese correctly. `.csv` alone returns `summary.csv`. Cells that start with `=`, `+`, `@` or `-letter` get a leading apostrophe |
| **JSON** (`report.json`, "JSON") | Scripts and dashboards | The only JSON download in the UI: the friendly report view (its `technical` object holds the check ids, settings and timings), with `schema_version` (`"1.0"`) and a published JSON Schema: `app/reporting/report.schema.json` (also `GET /api/report-schema.json`; regenerate with `python -m app.reporting.report_view`) |

Technical words (check ids, encoding version, normalisation rules, key ranges, workers, timings)
appear **only** in the HTML's "Technical details", the Run info sheet's "Technical details"
section and the JSON's `technical` object; a test fails if one appears anywhere else. Dependencies:
Jinja2 (HTML, autoescape on, so a key such as `<b>&"x"` is shown, never interpreted) and XlsxWriter
(Excel). The schema lives in `app/reporting` and not in `docs/` because `docs/` is git-ignored in
this project.

Golden files for each format are in `tests/reporting/golden`; after an intended wording or layout
change regenerate them with `UPDATE_GOLDEN=1` and review the diff.
