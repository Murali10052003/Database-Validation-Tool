import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/fullDataProgress.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText;
const view = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

const table = (extra = {}) => ({ table: "HR.A", state: "running", rows_done: 0, est_rows: 1000, rows_per_sec: 100, eta_seconds: null,
  partitions_done: 0, partitions_total: 1, mismatches: 0, ...extra });

test("durations are readable and missing values show a dash", () => {
  assert.deepEqual([0, 12, 70, 3900, 7384].map(view.formatDuration), ["0s", "12s", "1m 10s", "1h 05m", "2h 03m"]);
  assert.equal(view.formatDuration(null), "—");
  assert.equal(view.formatDuration(-1), "—");
  assert.equal(view.formatDuration(Number.NaN), "—");
});

test("a range collapses when both ends read the same", () => {
  assert.equal(view.formatRange(70, 3900), "1m 10s – 1h 05m");
  assert.equal(view.formatRange(10, 10.2), "10s");
  assert.equal(view.formatRange(null, 5), "—");
});

test("counts and rates are grouped, and an unknown rate is a dash", () => {
  assert.equal(view.formatCount(48200000), "48,200,000");
  assert.equal(view.formatCount(null), "—");
  assert.equal(view.formatRate(20000.4), "20,000 rows/s");
  assert.equal(view.formatRate(0), "—");
});

test("the throughput source has a plain title", () => {
  assert.match(view.throughputLabel("measured"), /earlier run/);
  assert.match(view.throughputLabel("calibration"), /test read/);
  assert.match(view.throughputLabel("default"), /guess/);
});

test("estimate rows list the biggest table first and mark tables that are not compared", () => {
  const rows = view.estimateRows([
    { table: "HR.SMALL", est_rows: 10, key_columns: ["ID"], workers: 1, partitions: 1, fallback_reason: "single worker", comparable: true, eta_s: 1, eta_low_s: 1, eta_high_s: 2 },
    { table: "HR.NOKEY", est_rows: null, key_columns: [], workers: 1, partitions: 1, fallback_reason: null, comparable: false, eta_s: null, eta_low_s: null, eta_high_s: null },
    { table: "HR.BIG", est_rows: 5000000, key_columns: ["A", "B"], workers: 4, partitions: 16, fallback_reason: null, comparable: true, eta_s: 100, eta_low_s: 70, eta_high_s: 130 },
  ]);
  assert.deepEqual(rows.map(row => row.table), ["HR.BIG", "HR.SMALL", "HR.NOKEY"]);
  assert.deepEqual(rows[0], { table: "HR.BIG", rows: "5,000,000", key: "A, B", range: "1m 10s – 2m 10s", keyLevel: "ok", keyTip: "", rowCount: 5000000 });
  assert.equal(rows[2].range, "not compared");
});

const estimateTable = (name, rows) => ({ table: name, est_rows: rows, key_columns: ["ID"], workers: 1, partitions: 1, fallback_reason: null, comparable: true, eta_s: 1, eta_low_s: 1, eta_high_s: 2 });

test("estimate rows get a warning or blocked icon only for keys without an index", () => {
  const rows = view.estimateRows(
    [estimateTable("HR.OK", 30000000), estimateTable("HR.WARN", 100), estimateTable("HR.BLOCK", 20000000)],
    [
      { table: "HR.WARN", code: "unindexed_key", message: "The key has no index in Oracle" },
      { table: "HR.BLOCK", code: "unindexed_key_blocked", message: "Blocked: over 10,000,000 rows" },
      { table: "HR.BLOCK", code: "unindexed_key", message: "ignored: blocked wins" },
      { table: null, code: "other", message: "unrelated" },
    ],
  );
  const level = Object.fromEntries(rows.map(row => [row.table, row.keyLevel]));
  assert.deepEqual(level, { "HR.OK": "ok", "HR.BLOCK": "blocked", "HR.WARN": "warning" });
  assert.equal(rows.find(row => row.table === "HR.BLOCK").keyTip, "Blocked: over 10,000,000 rows");
  assert.equal(rows.find(row => row.table === "HR.OK").keyTip, "");
  assert.deepEqual(["ok", "warning", "blocked"].map(view.keyLevelIcon), ["", "⚠️", "⛔"]);
});

test("the allow checkbox gives one short reason", () => {
  assert.equal(view.ALLOW_ANYWAY_LABEL, "Allow anyway");
  assert.equal(view.allowAnywayHelp(), "No index on the primary key, so it will take longer than usual.");
});

const keyTable = (name, level, rows, unindexed = ["Oracle"]) => ({ table: name, est_rows: rows, level, reason: null, unindexed_in: level === "ok" ? [] : unindexed });

test("the run-without-estimate dialog is needed only when a table is blocked", () => {
  assert.equal(view.needsKeyDialog([]), false);
  assert.equal(view.needsKeyDialog([keyTable("HR.A", "ok", 5), keyTable("HR.B", "ok", 50000000)]), false);
  assert.equal(view.needsKeyDialog([keyTable("HR.A", "ok", 5), keyTable("HR.B", "warning", 10)]), false);
  assert.equal(view.needsKeyDialog([keyTable("HR.C", "blocked", null)]), true);
});

test("the dialog lists only blocked tables, biggest first, and names the side without an index", () => {
  const problems = view.keyProblems([
    keyTable("HR.OK", "ok", 9),
    keyTable("HR.SMALL", "warning", 100),
    keyTable("HR.BIG", "blocked", 20000000, ["PostgreSQL"]),
    keyTable("HR.BOTH", "blocked", 30000000, ["Oracle", "PostgreSQL"]),
  ]);
  assert.deepEqual(problems.map(item => item.table), ["HR.BOTH", "HR.BIG"]);
  assert.equal(view.sideWithoutIndex(problems[1]), "No index in PostgreSQL");
  assert.equal(view.sideWithoutIndex(problems[0]), "No index in Oracle and PostgreSQL");
});

test("allowing a table is a toggle that ignores case", () => {
  const on = view.toggleAllowed(["HR.A"], "HR.B", true);
  assert.deepEqual(on, ["HR.A", "HR.B"]);
  assert.equal(view.isAllowed(on, "hr.b"), true);
  assert.deepEqual(view.toggleAllowed(on, "hr.b", false), ["HR.A"]);
  assert.deepEqual(view.toggleAllowed(on, "HR.B", true), ["HR.A", "HR.B"]);
});

test("the totals line shows the range and the speed it is based on", () => {
  assert.equal(view.totalsLine({ eta_s: 100, eta_low_s: 70, eta_high_s: 3900, throughput_source: "measured", rows_per_sec: 20000 }), "1m 10s – 1h 05m at 20,000 rows/s");
});

test("the estimate lists every selected check and one total for all of them", () => {
  const checks = [
    { check: "structure", label: "Structure checks", covers: "6 selected", eta_s: 6, eta_low_s: 3, eta_high_s: 12 },
    { check: "full_data_compare", label: "Full data comparison", covers: "18,400,000 rows · 124 tables", eta_s: 2520, eta_low_s: 1800, eta_high_s: 3600 },
  ];
  assert.deepEqual(view.estimateCheckRows(checks), [
    { check: "structure", label: "Structure checks", covers: "6 selected", range: "3s – 12s" },
    { check: "full_data_compare", label: "Full data comparison", covers: "18,400,000 rows · 124 tables", range: "30m 00s – 1h 00m" },
  ]);
  assert.equal(view.grandTotalLine({ total_eta_low_s: 1803, total_eta_high_s: 3612 }), "30m 03s – 1h 00m");
  assert.deepEqual(view.estimateCheckRows([]), []);
});

test("a running table never reaches 100 percent and a finished one is always 100", () => {
  assert.equal(view.tablePercent(table({ rows_done: 250 })), 25);
  assert.equal(view.tablePercent(table({ rows_done: 5000 })), 99.9);
  assert.equal(view.tablePercent(table({ est_rows: null })), null);
  assert.equal(view.tablePercent(table({ state: "completed", rows_done: 7, est_rows: 1000 })), 100);
});

test("overall progress adds up the tables and is unknown while a size is unknown", () => {
  const overall = view.overallProgress([
    table({ table: "A", state: "completed", rows_done: 1000, est_rows: 900 }),
    table({ table: "B", rows_done: 500, est_rows: 1500, rows_per_sec: 100, mismatches: 2 }),
  ]);
  assert.equal(overall.tablesTotal, 2);
  assert.equal(overall.tablesDone, 1);
  assert.equal(overall.rowsDone, 1500);
  assert.equal(overall.estRows, 2500);
  assert.equal(Math.round(overall.percent), 67);
  assert.equal(overall.etaSeconds, 10);
  assert.equal(overall.mismatches, 2);
  const unknown = view.overallProgress([table({ est_rows: null, rows_done: 5 })]);
  assert.equal(unknown.percent, 0);
  assert.equal(unknown.etaSeconds, null);
  assert.equal(unknown.estRows, null);
});

test("overall progress is complete only when every table is", () => {
  const done = view.overallProgress([table({ state: "completed", rows_done: 10 }), table({ table: "B", state: "completed", rows_done: 5, est_rows: null })]);
  assert.equal(done.percent, 100);
  assert.equal(done.etaSeconds, null);
  assert.equal(view.overallProgress([]).percent, null);
  assert.equal(view.overallProgress([]).tablesTotal, 0);
});

test("the overall ETA adds the speed of tables running in parallel", () => {
  const overall = view.overallProgress([
    table({ table: "A", rows_done: 0, est_rows: 1000, rows_per_sec: 50 }),
    table({ table: "B", rows_done: 500, est_rows: 1000, rows_per_sec: 50 }),
  ]);
  assert.equal(overall.rowsPerSec, 100);
  assert.equal(overall.etaSeconds, 15);
});

test("running tables sort first, then failures, queued, skipped and finished ones", () => {
  const sorted = view.sortProgress([table({ table: "C", state: "completed" }), table({ table: "B", state: "failed" }), table({ table: "D" }), table({ table: "A" }),
    table({ table: "Q", state: "pending" }), table({ table: "S", state: "skipped" })]);
  assert.deepEqual(sorted.map(item => item.table), ["A", "D", "B", "Q", "S", "C"]);
  assert.equal(view.tableStateLabel("completed"), "Done");
  assert.equal(view.tableStateLabel("pending"), "Queued");
  assert.equal(view.tableStateLabel("skipped"), "Skipped");
  assert.equal(view.partitionsLabel(table({ partitions_done: 3, partitions_total: 24 })), "3/24 ranges");
  assert.equal(view.partitionsLabel(table()), "1 range");
});

test("only a running full data run is polled, every two seconds", () => {
  assert.equal(view.shouldPollProgress(true, true), true);
  assert.equal(view.shouldPollProgress(true, false), false);
  assert.equal(view.shouldPollProgress(false, true), false);
  assert.equal(view.PROGRESS_POLL_MS, 2000);
});

test("queued tables count in the total and the top line says how many are completed", () => {
  const overall = view.overallProgress([
    table({ table: "A", state: "completed", rows_done: 100, est_rows: 100 }),
    table({ table: "B", state: "skipped", est_rows: null }),
    table({ table: "C", state: "failed", est_rows: null }),
    table({ table: "D", rows_done: 500, est_rows: 1000 }),
    table({ table: "E", state: "pending", est_rows: null, rows_done: 0 }),
  ]);
  assert.equal(overall.tablesTotal, 5);
  assert.equal(overall.tablesDone, 3);
  assert.equal(overall.percent, 70);
  assert.equal(overall.etaSeconds, null);
  assert.equal(view.completedLine(overall), "3 of 5 tables completed (1 failed, 1 skipped)");
  const clean = view.overallProgress([table({ state: "completed" }), table({ table: "B", state: "pending", est_rows: null })]);
  assert.equal(view.completedLine(clean), "1 of 2 tables completed");
});
test("cancelled tables are named in the top line and are not counted as completed", () => {
  const overall = view.overallProgress([
    table({ table: "A", state: "completed", rows_done: 10, est_rows: 10 }),
    table({ table: "B", state: "cancelled", rows_done: 4 }),
    table({ table: "C", state: "cancelled", est_rows: null }),
  ]);
  assert.equal(overall.tablesDone, 1);
  assert.equal(overall.tablesCancelled, 2);
  assert.equal(view.completedLine(overall), "1 of 3 tables completed (2 cancelled)");
  assert.equal(view.tableStateLabel("cancelled"), "Cancelled");
  assert.deepEqual(view.sortProgress([table({ table: "Z", state: "completed" }), table({ table: "Y", state: "cancelled" })]).map(item => item.table), ["Y", "Z"]);
});
