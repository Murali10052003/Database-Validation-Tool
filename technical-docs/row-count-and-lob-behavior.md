# Row Count and LOB Behavior

The standard checks no longer count NULLs per column (the NULL-count check was removed).
NULL differences are found by the full data comparison, which compares every row by key and
reports the key and column of each value that became NULL on one side only; see
[Full Data Compare](full-data-compare.md).

Row counts and aggregates share one profile query per table and side; Row-count-only scans use
`COUNT(*)`.

The standard checks do not compare LOB contents: row counts ignore them and aggregates cover
numeric columns only. The full data comparison also leaves LOB columns out and lists them in
the report. Oracle CLOB/NCLOB and BLOB locators returned by a query (for example a custom
query) are read into text/bytes before the results leave the adapter; read failures remain
execution errors, and large values can consume substantial memory.

Checksum validation has been removed. Configurations that still list `checksum` load and it is
ignored, and reports saved earlier still show their checksum results.
