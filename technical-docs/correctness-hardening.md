# Correctness Hardening

Completed checks are now saved incrementally to the catalog. Open **Logs > Run logs
> Saved check results** to inspect partial results after an interruption. This does
not provide automatic resume, retries, or row-range checkpoints. See the
[simple interruption guide](../documentation/desktop-persistence-and-reruns.md#saving-progress-when-validation-stops).
Catalog version 1 is backed up and upgraded to version 2 on first use of this code.
Stop other writers first; older Docker images cannot use the upgraded catalog.
The previously built/exported image does not include this change until rebuilt.

The web UI now submits validation as a background job and polls its run ID. After
acceptance, closing the browser does not stop validation while the backend remains
running. Reopen **Logs > Run logs** to view progress and the final report. One
background job is accepted at a time. Backend restarts interrupt jobs; there is no
automatic resume, retry, row grouping, or checksum behavior change. Run a single
web-server process per catalog. See
[background validation](../documentation/desktop-persistence-and-reruns.md#background-validation-in-simple-terms)
for credentials, shutdown behavior, and API details.

The correctness hardening changes make scalar comparison exact, replace ambiguous
checksum serialization, preserve numeric declarations, and prevent unsupported
types or incomplete runs from receiving an unqualified PASS. See
[comparison policies and remaining limits](../documentation/correctness.md).
Existing saved reports are not recalculated; rerun validation to apply these changes.

**Data checks on large tables.** Row counts and numeric aggregates are
measured with **one scan per table per side** instead of one scan per check and per
numeric column: a single `SELECT COUNT(*), MIN/MAX/SUM/COUNT(num)… FROM t`
built only from the checks you selected (so Row counts alone is still a plain `COUNT(*)`).
Very wide tables
are split into several statements (Oracle allows 1,000 expressions per SELECT). Tables
are profiled concurrently on separate connections (`validation.data.parallel_workers`,
default 4, so up to that many connections per database; set `1` to keep a single
connection) and the source and target of a table are scanned at the same time.
Structural metadata is loaded only when a selected check needs it (aggregates do, because
they skip key columns), no longer because of the profile name.

Every data query has a time limit (`validation.data.timeout_seconds`, default 300 s, `0`
disables it), enforced by the database driver so the query is actually stopped (Oracle
`call_timeout`, PostgreSQL `statement_timeout`, SQL Server query timeout, MySQL
`max_execution_time`). This covers the profile scans, checksum fetches and orphan counts.
When the single scan times out it degrades in steps and always says what is exact:

1. **Exact, by key range.** If the table has a single numeric primary key, the scan is
   retried over `validation.data.fallback_chunks` key ranges (default 32, `0` disables),
   each with its own time limit, and the pieces are added up. The result is exact and can
   PASS.
2. **Exact row count on its own**, then, with
   `validation.data.row_count_strategy: exact_then_estimate` (the default), the database's
   statistics estimate: row counts from Oracle `NUM_ROWS`, PostgreSQL `reltuples`, SQL
   Server `sys.partitions` and MySQL `TABLE_ROWS`. An estimate is reported as **WARNING**, never PASS: equal
   estimates do not prove the tables match. The result shows which side was estimated and
   the report coverage mode is `statistics_estimate`. Aggregates have no reliable estimate,
   so they are reported as an **ERROR** that says the query timed out.
3. With no statistics (for example before `ANALYZE`), or with `row_count_strategy: exact`,
   the check is an **ERROR** that says so.

`validation.data.max_table_rows_for_column_checks` (default `0`, no limit) skips the
aggregate scans of tables whose statistics estimate is above that many rows;
they are reported **SKIPPED** with the reason, while row counts still run. If one column makes
the combined scan fail (for example a `SUM` overflow), the parts are re-run separately so
that column alone is reported as an ERROR. Min/max statistics are deliberately not used as
an estimate (histograms are not true extremes), and sampling is not used because samples
from two databases are not comparable.

The datatype coverage phase adds test fixtures and assertions only; it does not
change production comparison behavior. Every candidate type has positive,
changed-value and incompatible-declaration scenarios. Unsupported arrays/enums/
time-with-time-zone must remain explicit, not receive a false PASS.

The reporting layer adds explicit incomplete-check indicators, measured data coverage,
and persistent run logs. See [reports and run logs](../documentation/reports-and-logs.md)
for status semantics, storage/retention settings, API endpoints, and security limits.
