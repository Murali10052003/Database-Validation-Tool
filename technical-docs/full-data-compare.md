# Full Data Compare

*Full data comparison* (called "full data" in the API, the CLI and the code) compares **every row of every eligible table**, matched by primary key
(or a unique key on NOT NULL columns), using SHA-256 hashes of normalised values. It is the last
check of a run: it can run **together with** the standard checks, in the same run and report, or
**alone** (`mode: full_data`). It is never part of a profile or of `selected_checks`.

## Enabling it

| Where | How |
| --- | --- |
| UI | **Run validation > Review & Validate**: tick *Full data comparison*, the last check of the *Data* group. With other checks ticked the button reads *Run validation + full data comparison* and the row comparison runs last; with no other check it reads *Run full data comparison*. The check is disabled unless the source is Oracle and the target PostgreSQL |
| API | `POST /api/validations` with `"include_row_comparison": true` next to `profile` / `selected_checks` (a standard run that also compares every row), or with `"mode": "full_data"` and **no** `profile` and **no** `selected_checks` (the comparison alone; they are rejected with 422). `full_compare` settings are accepted with either. The two cannot be combined with each other. Live progress: `GET /api/runs/{id}/progress` lists every table of the run, queued ones first as `pending` (then `running`, `completed`, `failed`, or `skipped` for tables that are not compared); the UI shows "X of Y tables completed" above the list |
| CLI | `validate config.yaml --row-comparison` (adds it to a standard run) or `validate config.yaml --mode full-data` (alone; combining it with `--profile`, `--row-comparison` or configured selected checks is an error) |
| Config file | `validation: { include_row_comparison: true }` or `validation: { mode: full_data }` |

A run with `mode: full_data` executes connectivity, discovery (columns and primary/unique keys only)
and the row-by-row comparison, and nothing else, and no profiling connections. With
`include_row_comparison` the standard stages run first and `full_data_compare` is appended as the
last stage; discovery then also loads the primary/unique keys. A run that fails or is stopped
keeps the results of the stages that finished.

## NULL differences

The standard checks no longer count NULLs per column; the NULL-count check was removed. The
comparison finds NULL differences row by row, for every compared column:

| Source | Target | Result |
| --- | --- | --- |
| a value | NULL | mismatch, reported as `NULL in target` |
| NULL | a value | mismatch, reported as `NULL in source` |
| NULL | NULL | no mismatch |
| a value | the same value | no mismatch |

Oracle `''` counts as NULL (`empty_string_is_null`, on by default), so `''` against NULL is equal.
The problem rows (and the CSV and Excel exports) name the column and which side became NULL, and
the table detail counts the rows per column (`null_differences`). Rows missing in the target or
only in the target are reported as missing or extra, never as NULL differences. Like the other
column names, this is drilled down only for the first `drill_down_limit` changed rows.

## How it works

Both tables are streamed in key order (binary, collation-independent: PostgreSQL
`COLLATE "C"`, Oracle plain or `NLSSORT` depending on the session) through a server-side cursor,
a batch at a time, so memory stays bounded. Each row's non-key columns are normalised
(**FDV-ENC v3**: Oracle `''` is NULL, `CHAR` padding ignored, `1.50` equals `1.5`, timestamps
compared as UTC instants at the configured precision, JSON and UUID canonicalised, `REAL` as
float32) and hashed. The two ordered streams are merge-joined on the key.

**Unicode normalisation (`unicode_nfc`, default `false`).** Text is hashed **exactly as stored**
(after the `''`-is-NULL and `CHAR` trailing-space rules), so the same characters in another
Unicode form, for example "é" as one code point (NFC) against "e" plus a combining accent (NFD),
are reported as a **difference**: a migration that changed the form changed the data. Set
`unicode_nfc: true` to NFC-normalise text on both sides first and treat such values as equal.
The rule is part of the encoding rules shown with each table result and of the resume plan, so a
resumed run refuses to continue if it changed. **Keys are never normalised**, in either mode: two
spellings of a text key are two different rows in both databases. (FDV-ENC v2 always applied
NFC; v3 does not by default.)

Mojibake and other text corruption show up as **Different values** in the affected column.

The encoding version and the normalisation rules that were applied are shown with every table
result. Settings live under `validation.full_compare` (`batch_size`, `queue_batches`,
`max_rows_per_table`, `exclude_lob_columns`, `empty_string_is_null`, `timestamp_precision`,
`fixed_string_rtrim`, `unicode_nfc`, `sample_keys_per_kind`, `max_mismatch_keys_per_table`,
`min_free_disk_mb`, `drill_down_limit`, `stall_timeout_seconds`, `first_batch_timeout_seconds`,
`unindexed_block_rows`); every number must be 0 or more. `allow_unindexed_tables` is a list of
`SCHEMA.TABLE` names (see [Keys without an index](#keys-without-an-index)).

## What is compared and what is omitted

- **Compared:** every mapped, non-key column that exists on both sides, in source column order.
- **Omitted, and listed with a reason in the result** (never dropped silently): LOB columns
  (CLOB, NCLOB, BLOB, BFILE, LONG, LONG RAW), XML columns, columns of a datatype the type
  mapping does not know (for example PostgreSQL `timetz`), and columns missing in
  the target. Columns excluded by the mapping are not part of the comparison.
- **Time-zone columns** (Oracle `TIMESTAMP WITH TIME ZONE` / `WITH LOCAL TIME ZONE`, PostgreSQL
  `timestamptz`) are compared as the **UTC instant**: Oracle reads
  `SYS_EXTRACT_UTC(CAST(col AS TIMESTAMP(6) WITH TIME ZONE))`, PostgreSQL `col AT TIME ZONE 'UTC'`,
  and both are encoded as plain UTC timestamps, so the same instant written with another offset
  matches and a one-hour shift is a difference.
- If **every** non-key column is omitted, the table is still compared by **key presence**.
- A table without a primary key or a unique NOT NULL constraint is **NOT_SUPPORTED**
  (use the checksum check, or add a key).

## Status meanings

| Status | When |
| --- | --- |
| PASS | All rows matched, no column omitted, row cap not hit, no caveat |
| WARNING | Everything compared matched, but columns were omitted, the row cap was hit, or there is a caveat (for example a text key sorted through the national character set) |
| FAIL | Any missing, extra, changed or duplicate row. If the run also failed part-way the result carries `complete=false` |
| ERROR | A failure, cancellation, stall or order violation with no difference found so far |
| NOT_SUPPORTED | No usable key, a database in the pair cannot stream in key order, or the key cannot be ordered |
| SKIPPED | The target table does not exist (the schema checks report that) |

Counts are exact: source rows, target rows, matched, missing in target, extra in target, changed,
and duplicate rows per side. If a stream returns keys in a different order than the other
database (a collation or character-set surprise), the table stops with an ERROR
("key order mismatch between engines") instead of reporting false mismatches.

## Which columns changed

For the first `drill_down_limit` changed rows (default 1,000) the validator fetches both rows by
key and compares them column by column with the same normalisation as the hash. Each side is
looked up with its own **raw key values** exactly as the driver delivered them (for example an
Oracle `CHAR(10)` key keeps its blank padding, so it matches the stored value), and the returned
rows are matched by normalised key. The result lists how many rows differ per column
(`changed_column_counts`, based on the rows actually drilled) and the mismatch file names the
columns of each drilled row. If the drill-down cannot run a note says why and the keys are still
reported. A changed row that is equal when fetched again (a concurrent write) is not counted as
drilled; a note says how many such rows there were.

The same result is kept per row as `problem_rows` (`{key, problem, columns}`, with `problem` one of
`changed`, `missing_in_target`, `extra_in_target`, `duplicate_key`): the drilled changed rows in key
order with their differing column names (`columns` is empty when the drill-down did not run or
failed), then the sampled missing, extra and duplicate keys. At most 1,000 entries are kept;
`problem_rows_total` is the real number of problems. Keys and column names only, never row values.
It is stored with the table's checkpoint, so a resumed run shows the same list, and both fields are
left out of the JSON when there are no problems. The report's **Check details** dialog for a
full-data check shows this list as a table: one column per key column, the problem (different,
missing in target, only in target), and the columns that differ. It has a summary strip, a match
bar, tabs with counts, a key search, a column filter, sorting, paging and a download of the full
list.

Lookups use at most 200 keys per statement and bind values only. For a composite key on Oracle
the statement is `(a = :k0 AND b = :k1) OR ...`; PostgreSQL's BitmapOr over the btree index is
fine. `tests/integration/test_key_streaming.py::test_oracle_composite_key_lookup_of_200_keys_uses_the_primary_key_index`
runs `EXPLAIN PLAN` for a 2-column, 200-key lookup and fails on a `TABLE ACCESS FULL`. **Result:
pending the first live run** (record the plan here). If Oracle full-scans, set
`COMPOSITE_LOOKUP = "tuple_in"` in `app/adapters/oracle/data.py` to use
`(a, b) IN ((:k0, :k1), ...)` instead.

## Estimating the duration

Before a long run, ask for an estimate. It covers **every selected check** and is optional: a run
starts with or without it.

| Where | How |
| --- | --- |
| UI | **Run validation > Review & Validate**: press **Estimate time** under *Estimated time*; it estimates every ticked check and is cleared when the selection changes |
| API | `POST /api/validations/estimate` (same body as `POST /api/validations`; `?calibrate=false` skips the test read) |
| CLI | `validate config.yaml --estimate-only` (add `--row-comparison` or `--mode full-data` to include the row comparison) |

The answer lists one range per selected check (`checks`: structure, row counts, aggregates,
checksums, referential integrity, full data comparison) and a total (`total_eta_s`,
`total_eta_low_s`, `total_eta_high_s`); `tables` and `totals` describe the row comparison and are
empty when it is not selected. The figures of the other checks are rough, from fixed scan rates and
the tables' statistics (a table without statistics is named in `warnings` and adds no time); they
use a wide range (x0.5 to x2). The row comparison is estimated as described below.

For the row comparison the answer is a **range per table and in total** (for example "1h 05m - 2h 10m"), the throughput
source and warnings. Time per table is `estimated rows / rows per second`, with +-30%, or +-50%
when the database statistics are old (over 30 days) or their age is unknown. Row counts are
optimizer statistics, so they are approximate; a table without statistics is listed but adds no
time. The speed comes from, in order: the **measured speed of an earlier run** of the same
database pair (catalog table `full_compare_throughput`, written after every table of 10,000 rows
or more), a **calibration** (the largest table is streamed and hashed for
`calibration_seconds` and nothing is stored), or `default_rows_per_sec` (20,000). With
`max_parallel_tables` above 1 the total simulates the tables running side by side. Tables
without a usable key, with omitted columns or with a key that needs a full sort are listed with
a warning. The first start of a new version upgrades the catalog (v3) after taking a backup in
`backups/`.

## Keys without an index

Both databases read a table in key order (`ORDER BY` the key). When a usable index serves the key
this is a cheap ordered read; without one the database reads the whole table and sorts it, which
can take very long and needs a lot of TEMP space. The tool therefore checks, from catalog
metadata only (no data is read), whether the comparison key (the primary key, or the unique NOT
NULL fallback) is served by a usable index on **each** side:

- **Oracle:** an `ENABLED` primary/unique constraint with an index that is `VALID`, or a
  partitioned index (status `N/A`) whose partitions are all `USABLE`; the key columns must be the
  leading columns of the index. A disabled key, or a `RELY` / `NOVALIDATE` key without an index,
  counts as **not indexed**, and so does an `UNUSABLE` index.
- **PostgreSQL:** a valid, ready index whose leading columns are the key columns.

Missing on either side means not indexed, and the message says which side. The row count is the
estimate's `est_rows` (statistics); an unknown count counts as large. The rule per table:

| Key indexed on both sides? | Rows | Result |
| --- | --- | --- |
| Yes | any | No warning, compared normally |
| No | at most `unindexed_block_rows` (default 10,000,000) | Runs, a bit slower; **no warning** (the estimate shows no ⚠️) and a clean result stays **PASS** |
| No | above the threshold, or unknown | **Blocked**: the table is `SKIPPED` ("Not compared: over 10,000,000 rows and the key has no index in Oracle. Allow it to compare with a full-table sort.") unless allowed |

An unindexed or allowed table always runs as **one key range** (one scan and one sort, never
split). Its result carries the note "ORDER_ID has no usable index in Oracle; the database read
the whole table and sorted it. This can be slow and needs TEMP space." in the detail, but the
note does not change the status: a table whose rows all match is **PASS**, and any mismatch is
**FAIL**. To compare a blocked table anyway, list it in `validation.full_compare.allow_unindexed_tables`:

```yaml
validation:
  full_compare:
    unindexed_block_rows: 10000000
    allow_unindexed_tables: [SALES.ORDERS]   # SCHEMA.TABLE, case-insensitive
```

| Where | How |
| --- | --- |
| UI | The estimate marks tables over the threshold whose key has no index with ⛔ (blocked) or ⚠️ (blocked but allowed); a blocked table has an **Allow anyway** checkbox ("No index on the primary key, so it will take longer than usual."). Smaller unindexed tables show nothing. A run started without an estimate first checks the keys and shows a dialog only if some table is blocked |
| API | `POST /api/validations/key-check` (same body as the estimate, `"mode": "full_data"`) returns per table `key_columns`, `indexed_source`, `indexed_target`, `est_rows`, `level` (`ok`, `warning`, `blocked`) and `reason`; the estimate carries the warning codes `unindexed_key` (allowed large table) and `unindexed_key_blocked`, and none for small tables; send `full_compare.allow_unindexed_tables` in the run request |
| CLI | `validate config.yaml --mode full-data --allow-unindexed SCHEMA.TABLE` (repeatable, merged with the YAML list) |

The allow list is part of the resume settings check: a resumed run refuses to continue with a
different list. This is a metadata check, not an optimizer plan: a usable index does not prove the
database will not sort, and a failed metadata query never blocks a run (the key is then treated as
indexed).

## Parallel comparison

Each table is compared with **one of two strategies** (`parallel.strategy`), never both. Both
produce the same counters, sample keys, mismatch records and changed columns.

| | `single_pair` (default) | `key_ranges` |
| --- | --- | --- |
| Connections per table | **One pair** (one Oracle and one PostgreSQL session): the main pair, or one pooled pair per table when several tables run at once | One pooled pair per worker |
| Big tables | May still be cut into key ranges, but they run **one after another** on that pair (per-range resume, shorter Oracle queries) | Ranges run **in parallel**, `max_parallel_partitions` at a time |
| What runs in parallel | The CPU work (key normalisation and hashing) in `hash_processes` worker processes, while both streams keep reading | Database reads and, if `hash_processes` is set explicitly, hashing |
| Connection pool | Created only when `max_parallel_tables` is above 1 | Created for every run |
| Pick it when | Connections are scarce or production load matters, or the CPU, not the databases, is the limit | The databases can serve several range scans at once and you have spare connections |

In plain words: `single_pair` reads each table through one pair of connections and hands the
heavy per-row arithmetic to several CPU processes, so it costs the databases no extra sessions.
`key_ranges` opens more connections so the databases themselves work on several slices of a table
at the same time. Use `single_pair` first; try `key_ranges` only when a live benchmark shows the
databases, not Python, are the bottleneck.

A big table can be cut into **key ranges** that several workers compare at once (`key_ranges`).
Each worker
leases its own pair of database sessions (one Oracle, one PostgreSQL), streams its range from both
databases, hashes and merges it, and writes its own `partition-NNNN.jsonl`. Counters are summed,
sample keys are merged (smallest first, like a single worker) and a table passes only if **every**
range completed and matched. A worker whose connection fails or times out is retried on a fresh
pair (`retry_failed_partition`, default 1) and the failed attempt is discarded; SQL errors and
order violations are not retried. Cancelling releases every cursor, lease and session.

```yaml
validation:
  full_compare:
    parallel:
      enabled: true
      strategy: single_pair           # single_pair | key_ranges (see the table above)
      max_parallel_tables: 1          # tables compared at the same time
      max_parallel_partitions: 6      # key ranges per table (not above max_total_workers)
      max_total_workers: 6            # across the whole run, see "Connections" below
      min_rows_for_parallel: 1000000  # a smaller table is not cut into ranges
      partitions_per_worker: 4        # key ranges = workers x this
      boundary_method: equal_width    # equal_width | quantile (text and composite keys: quantile)
      memory_budget_mb: 1024          # shrinks batches, then workers, to stay inside this
      retry_failed_partition: 1
      require_index_range_scan: true  # no split when the database would scan the table per range
      hash_processes: auto            # auto (cores - 1, at most 4) | N | 0 = on the event loop
      hash_in_flight_batches: null    # batches per side in the pool (default: hash_processes, min 2)
      min_rows_for_hash_pool: 200000  # smaller tables are encoded on the event loop
  connection_pool:
    max_source_connections: 8
    max_target_connections: 8
    reserve_connections: 2            # left for everyone else on each database
    acquire_timeout_seconds: 60
    close_timeout_seconds: 30
    idle_ping_seconds: 30
```

**Hashing in worker processes.** With `hash_processes` above 0 (or `auto`), a batch of rows is
sent to a process pool; the worker normalises the keys and hashes the other columns and sends back
the keys and the digests (as one `bytes` object, 32 bytes per row, to keep pickling cheap). The
reader of each side keeps fetching while earlier batches are being encoded: up to
`hash_in_flight_batches` batches per side are in the pool, and when that many are in flight
fetching waits for the **oldest** one (backpressure). Results reach the merge strictly in fetch
order, so the merge still sees the keys in order. Stall timeouts apply to fetching only, never to
waiting for the pool. The pool is created lazily for the first table of at least
`min_rows_for_hash_pool` estimated rows and shared by all tables of the run (smaller tables, and
tables without statistics, are encoded on the event loop because pickling costs more than it
saves); it is closed when the run ends or is cancelled, and no worker process outlives it. If a
worker crashes the pool is recreated once; if it breaks again the affected batches are encoded on
the event loop and the table says "hashing fell back to a single core". The result is the same
either way.

**Memory bound.** Per side a range holds at most `hash_in_flight_batches + queue_batches` batches
(plus the one being read), so a table holds about
`2 x (hash_in_flight_batches + queue_batches) x batch_size` rows at once, and `memory_budget_mb`
(about 512 bytes per row) shrinks the batch size, then the ranges in parallel, until the
projection fits. For the defaults (`batch_size` 10,000, `queue_batches` 4, 4 batches in flight)
that is about 160,000 rows, roughly 80 MB.

**Connections.** With `single_pair` (the default) a table needs only one pair: the **main pair**
(planning reads, the column drill-down and, when tables run one at a time, the comparison itself),
and the pool is **not created at all** unless `max_parallel_tables` is above 1, in which case each
table in progress leases one pooled pair (so `max_parallel_tables` cannot exceed
`max_total_workers`; the configuration is refused otherwise). With `key_ranges` the pool holds
`min(max_source_connections, max_target_connections, database limit - reserve_connections, max_total_workers) - 1`
pairs: the `- 1` keeps the **main pair** for the validator (planning reads and the column
drill-down). With the defaults that is `min(8, 8, 6) - 1 = 5` pooled pairs, so a table gets at most
**5 parallel workers**; set `max_total_workers: 7` (and `max_source/target_connections` at 7 or
more) to use six. Every worker needs one session on **each** database, so a run opens up to
`workers + 1` sessions per database. The *database limit* is read with the login's own rights
(Oracle: the tighter of the profile `SESSIONS_PER_USER` and the instance `sessions`, minus current
use; PostgreSQL: `max_connections - superuser_reserved_connections`, the role and the database
limits, minus current use); a limit that cannot be read is ignored, so keep
`reserve_connections` generous. With no spare capacity the run simply uses the main pair, one
table after another.

**Sizing `max_total_workers`:** take the smaller of the two databases' free connections, subtract
what other applications need, subtract `reserve_connections`, subtract one for the main pair. More
workers than that only queue. Each worker also holds up to `queue_batches + hash_in_flight_batches`
batches per side in memory (see **Memory bound** above); `memory_budget_mb` shrinks the batch size
(down to 1,000 rows) and then the worker count
when the projection (about 512 bytes per queued row) would exceed it.

**When a table is not split.** The result and the estimate say why (`fallback_reason`), and the
table is compared by one worker on the main pair. Reasons: parallelism disabled; no statistics; the
table is below `min_rows_for_parallel`; no spare connections; a row limit is set
(`max_rows_per_table` compares a key-ordered prefix); the key's order needs a **full sort** (an
Oracle text key on a non-Unicode character set or a linguistic session, or a PostgreSQL text key
whose collation is not `C`/`POSIX`: each range would sort the table again); a key type that cannot
be split; a **fixed-width** (blank-padded) text key; no usable key boundaries; no index range scan
on the key; or extra connections could not be opened. Ranges are half-open, never overlap, leave no
gap, and the same boundaries (taken from the Oracle key values) apply to both databases.

## Mismatch files and what is stored

Mismatched keys go to `<report_dir>/mismatches/<run id>/<table>/partition-0000.jsonl`, one JSON
record per line:

- `{"kind": "missing_in_target" | "extra_in_target" | "changed", "key": [...], "partition": 0}`
  is written for **every** mismatched key as soon as it is found (file order = key order), counts
  against `max_mismatch_keys_per_table` (0 = unlimited) and survives a crash.
- `{"kind": "changed_columns", "key": [...], "partition": 0, "differing_columns": ["NAME"]}` is
  appended after the drill-down, one per drilled key (at most `drill_down_limit`). These do not
  count against `max_mismatch_keys_per_table`.

**Reader contract (reports):** to show the columns of a changed row, join the `changed` and
`changed_columns` records by `key`; a `changed` key without a `changed_columns` record simply was
not drilled. Writing stops if free disk space falls below `min_free_disk_mb` (this also applies to
`changed_columns` records); the result then says `keys_truncated`. **Counters are never capped.**
The first `sample_keys_per_kind` keys per kind are kept in the report.

**No row values are ever stored.** Results, events, logs, reports and mismatch files contain only
keys, kinds, counts and column names. Database error text is reduced to its error code
(`ORA-xxxxx` or `SQLSTATE xxxxx`) because driver messages can echo values.

## Limits

- **No snapshot consistency.** The two tables are read at different moments while they may be
  changing, so rows changed during a long run can show up as differences
  (`snapshot_consistent` is always false).
- **Hashing is CPU-bound** in one Python process (the GIL): by default rows are normalised, hashed
  and merged on one event loop (measured below), so extra key ranges help only while the databases,
  not that one core, are the bottleneck. `hash_processes` moves the normalising and hashing to
  worker processes without opening more database connections (see **Parallel comparison**); the
  merge itself stays on one core. Large tables take
  time in proportion to their size; the result shows rows per second and the workers used.
- **LOB, XML and unknown-type columns are not compared** (see above); a column of an unsupported
  type is reported, not trusted.
- **Keys:** `TIMESTAMP(7-9)` keys are rounded to microseconds, so two keys that round alike are
  reported as a duplicate; text keys are compared by code point, so an Oracle database whose
  character set is not Unicode orders text through the national character set (no index-ordered
  scan, reported as a WARNING note) and conversion differences are reported as real mismatches.
- **Streams bypass statement timeouts**; a stall timeout ends a table whose stream stops
  delivering (`stall_timeout_seconds`, with a longer allowance for the first batch).
- The row cap (`max_rows_per_table`) compares a key-ordered prefix and ends as a WARNING.
- Mismatch files of a resumed run are spread over the runs that wrote them (see **Resuming** below).

## Cancelling a running validation

While a run is active, the progress dialog and the action bar show **Cancel validation** (after
a confirmation). The run stops, keeps what was compared so far and saves a report that is marked
as cancelled:

- The run ends in the state `cancelled` (not `failed`). Its report is listed in Reports with a
  **Cancelled** pill, `coverage.cancelled` is `true` in the report JSON, the headline starts with
  "CANCELLED run." and the HTML/Excel/CSV exports carry the note "the run was stopped by the user
  before it finished". The overall status is never PASS (at best WARNING).
- Tables compared before the cancel keep their results; the table that was running is reported
  as not finished (cancelled) and tables never reached are `SKIPPED` ("the run was cancelled
  before this table started"). The table list shows them as **Cancelled**.
- API: `POST /api/runs/{id}/cancel` returns `202 {run_id, state: "cancelling"}` (repeating it is
  harmless); `404` unknown run, `409` the run is not the active run.
- A cancelled full data run can be resumed like an interrupted one (see below).

## Resuming an interrupted run

A full data run that was **interrupted** (the app stopped, the connection died), **cancelled** or
**failed** can
be continued as a *new* run that reuses the key ranges the first run already finished:

- Web: after a run that compared every row stops, the progress dialog and the action bar offer **Resume
  interrupted run** (the connection passwords are still in the form; they are never stored).
- API: `POST /api/runs/{id}/resume` with the run's configuration again (same body as
  `POST /api/validations`, `mode: "full_data"` or `include_row_comparison: true`); optional `?new_run_id=`. `202` returns
  `{run_id, status_url, resumed_from}`. `404` unknown run, `409` the run is not interrupted, failed or cancelled,
  did not compare every row, another run is active, the databases differ, or settings that change the
  result differ (`max_rows_per_table`, `exclude_lob_columns`, `empty_string_is_null`,
  `timestamp_precision`, `fixed_string_rtrim`, `unicode_nfc`, and a changed
  `allow_unindexed_tables` list); `422` a body without the row comparison. A resumed run that
  also had standard checks runs those stages again (they are quick) and resumes only the row
  comparison.
- CLI: `validate CONFIG --resume RUN_ID` (alone it implies `--mode full-data`; add `--row-comparison` to resume a run that also had
  standard checks; combining it with a profile or `--mode standard` is an error).

How it works: when a key range completes, one transaction writes its counters, sample keys,
mismatch file and the first changed rows (kept for the column drill-down) to the catalog table
`full_compare_checkpoints` (catalog v4, backed up on upgrade). The new run (`resumed_from` is
stored with it) re-runs connectivity and discovery, **keeps the earlier key ranges** (they are not
planned again, because boundary sampling is random), reuses every completed range without reading
it, and compares only the rest. A table the earlier run finished (drill-down included) is reused
whole. Each table carries a `plan_hash` over the settings, the mapping, the compared columns, the
encoding version and the range boundaries; if it differs the table ends as an `ERROR`
("resume refused") instead of mixing results. Results show `resumed`, `resume_count` and which
ranges were `reused`; `snapshot_consistent` stays false. The resumed run saves its own
checkpoints too, so it can be resumed again.

**Granularity: the key range.** A range that was running when the run stopped is compared again
from its first key; a table that was not split (one range, and every table with a composite key)
therefore restarts from the beginning. Checkpoints in the middle of a range (a `last_key`) are not
written: the merge counts rows when they are read, not when they are matched, and duplicate-key
events are written out of key order, so a cut inside a range could double count or lose rows. The
`last_key` column exists in the table for that future step. To keep restarts cheap on very large
tables, let the planner split them (see **Parallel comparison**).

## Measuring throughput

`tests/benchmarks/bench_hash_batch.py` measures hashing alone and
`tests/benchmarks/bench_full_compare.py` runs 1M and 10M rows through the whole single-worker
pipeline against synthetic streams, printing rows per second and where the CPU time goes. They
are not part of the test run.

Measured on one core (Windows ARM64, Python 3.14, a four-column row: integer key, text, decimal,
timestamp; synthetic streams, no database): about **17,000 rows/s per table at 1M rows and 23,500
rows/s at 10M rows** end to end, with the CPU split roughly **hashing 63%, key normalisation 16%,
producing batches 13%, merging 7%**. A 10M-row table therefore takes about seven minutes of
comparison time on one worker even with an infinitely fast database, and real runs are bound by
the slower database. Use the measured rate for ETAs; `default_rows_per_sec` (20,000) is only a
pre-start guess and the pre-run estimate prefers the measured rate once it exists.

## Benchmark gate for the parallel defaults

Two scripts measure the parallel scheduler (neither is part of the test run; set
`$env:PYTHONPATH = "."` first):

- `tests/benchmarks/bench_parallel_full_compare.py --matrix` (also reachable as
  `bench_full_compare.py --matrix`) runs the real scheduler against synthetic streams: `single_pair`
  with 0, 2, 4 and `auto` hash processes and 2/4/8 batches in flight, and `key_ranges` with 2 and 4
  workers. `--rows 1000000 10000000` picks the sizes, `--quick` runs four configurations, and
  `--strategy`, `--workers`, `--hash-processes`, `--in-flight` and `--latency-ms` (a delay per batch
  standing in for a database round trip) run one's own set. Each configuration runs in its own
  process and prints rows/s, the CPU of the main process and of the hashing workers (100% = one
  core), peak memory of the main process, and the smallest setup within 10% of the best.
- `tests/benchmarks/bench_parallel_live.py --config config.yaml --table SCHEMA.TABLE [--matrix]`
  does the same against the **real databases** for one big table (10M+ rows is the point), and
  prints the start/end time of every run so you can line it up with each database's CPU, session
  and I/O monitoring (database load is not measured by the script).

Measured on this development machine (Windows ARM64, 12 logical cores, Python 3.14, synthetic
streams generated in the main process, no latency, 10,000-row batches):

| Configuration (1,000,000 rows per side, run on an otherwise idle machine) | rows/s | vs inline | main CPU % | worker CPU % |
| --- | ---: | ---: | ---: | ---: |
| `single_pair`, inline (`hash_processes: 0`) | 42,455 | 1.00x | 88 | 0 |
| `single_pair`, 2 processes, 2 in flight | **78,603** | 1.85x | 87 | 162 |
| `single_pair`, 2 processes, 4 in flight | 76,527 | 1.80x | 84 | 160 |
| `single_pair`, 2 processes, 8 in flight | 72,087 | 1.70x | 85 | 152 |
| `single_pair`, 4 processes, 2 / 4 / 8 in flight | 75,639 / 77,374 / 74,687 | 1.78x / 1.82x / 1.76x | 86-90 | 175-180 |
| `single_pair`, `auto` (8 processes here: the earlier cap of 8, since lowered to 4), 2 / 4 / 8 in flight | 75,497 / 75,511 / 73,008 | 1.72-1.78x | 88-90 | 180-205 |
| `key_ranges` x2 (two pooled pairs) | 33,595 | 0.79x | 86 | 0 |
| `key_ranges` x4 (four pooled pairs) | 30,385 | 0.72x | 83 | 0 |

At **10,000,000 rows per side**: inline **35,830 rows/s**; `key_ranges` x4 **42,916** (1.20x);
`single_pair` with hashing in processes between **45,000 and 80,000** (2 processes: 57,208 with 2
in flight and 59,738 with 4; 4 processes: 75,747 with 2 in flight and 54,406 and 79,946 with 4;
`auto`: 77,250 and 45,660 for 4 in flight). The same configuration varied by up to 40% between
runs on this machine, so the differences *between* the hashing configurations are within noise,
while the gap to inline (1.3x-2.2x) and the memory behaviour are not.

What the numbers say:

- The **main process is the bottleneck** with hashing in processes (it still reads rows, slices
  keys, merges and pickles batches: 84-96% of a core, while the workers use about 1.6-2 cores). The
  synthetic generator also runs there, standing in for the cost of a database driver. After this
  step the next limit is the single merge loop, not hashing.
- **`key_ranges` does not help here** (it is slower than inline at 1M rows, 1.2x at 10M): with no
  database latency, extra ranges only add start-up and pooling cost; every range still hashes on the
  same event loop. It can only pay off when the databases, not Python, are the limit.
- **More in-flight batches do not help** and cost memory (peak memory grows from 113 MB at 2 to
  177 MB at 8 in flight); more than 2 processes do not help either.

**Defaults set from this:** 2 processes with 2 batches in flight was the smallest setup within
about 10% of the best, but a fixed 2 ignores the machine, so the default is **`single_pair` with
`hash_processes: auto`**: CPU cores - 1 (the main process keeps one core), at most 4, so a 12-core
machine uses 4, a 4-core machine 3 and a 2-core machine 1. The in-flight window defaults to
`hash_processes` (at least 2). The cap of 4 is because 2, 4 and 8 processes were within noise of
each other here while more processes cost memory. It applies to tables of at least
`min_rows_for_hash_pool` (200,000) estimated rows; an explicit number is never capped.
`max_parallel_partitions: 6` stays as the number of range groups a big table is cut into, run one
after another. These are **still provisional for real databases**: with real latency the optimum
can move (check the live benchmark before changing anything).

Both scripts also print, for `key_ranges` runs, the older default rule: if 4 or 6 workers gain
less than **1.3x** over 2 workers, set `max_parallel_partitions` to the smallest worker count within
3% of the best rate (`app/comparison/full_data/tuning.py`).

Earlier measurement of the scheduler with hashing on the event loop (200,000 rows per side, 30 ms
simulated latency per batch): **15,400 rows/s with 1 worker, 15,300 with 2 and 15,700 with 4**. The
run is **bound by the single Python process**, so extra key ranges gained nothing there either.
