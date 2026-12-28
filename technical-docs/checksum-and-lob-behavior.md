# Checksum and LOB Behavior

The standard checks no longer count NULLs per column (the NULL-count check was removed).
NULL differences are found by the full data comparison, which compares every row by key and
reports the key and column of each value that became NULL on one side only; see
[Full Data Compare](full-data-compare.md).

Row counts and aggregates share one profile query per table and side; Row-count-only scans use
`COUNT(*)`.

Checksum validation compares at most `validation.data.chunk_size` ordered rows per
table on each side (default **100**, minimum **1**). Larger tables are not skipped:
the validator hashes their first rows in primary-key order, or comparable-column
order when no primary key exists. One extra row is fetched only to detect the cap
and is not hashed. A matching capped comparison is `PASS` for the checked prefix,
with the finding "Matches within first 100-row cap; remaining rows not checked"
(using the configured cap). A mismatch is `FAIL` and also identifies capped coverage.
Matching complete tables within the cap are `PASS`.
Rows beyond the cap are not verified, so keep the row-count check enabled
for broader coverage, or run the full data comparison. Cross-database ordering/collation differences can affect which
rows enter a prefix, especially without a shared numeric primary key.

Large-object columns are not compared, as in the full data comparison: CLOB, NCLOB, BLOB,
BFILE, LONG, LONG RAW and XML, plus PostgreSQL `bytea`, MySQL blob types and SQL Server
`image`. They are not fetched. The finding lists the skipped columns, and a table that
otherwise matches is reported as `WARNING` instead of `PASS`. A mismatch is still `FAIL`.
