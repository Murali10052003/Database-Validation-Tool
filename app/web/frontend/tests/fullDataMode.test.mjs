import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/fullDataMode.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText;
const mode = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

test("full data compare is supported for Oracle to PostgreSQL only, with a notice for other pairs", () => {
  assert.equal(mode.fullDataPairSupported("oracle", "azure_postgresql"), true);
  assert.equal(mode.fullDataPairSupported("mysql", "azure_postgresql"), false);
  assert.equal(mode.fullDataPairSupported("oracle", "azure_mysql"), false);
  assert.equal(mode.fullDataPairSupported("azure_postgresql", "oracle"), false);
  assert.equal(mode.fullDataPairSupported(undefined, "azure_postgresql"), true);
  const notice = mode.fullDataPairNotice("MySQL", "PostgreSQL", true);
  assert.match(notice.title, /can't run with this pair/);
  assert.match(notice.text, /source is MySQL and your target is PostgreSQL/);
  assert.match(notice.text, /run is blocked/);
  assert.match(mode.fullDataPairNotice("MySQL", "PostgreSQL", false).title, /Oracle → PostgreSQL only/);
});

test("runs without the full data comparison send exactly what they always did: no mode key", () => {
  const fields = mode.runFields(false, "full", ["schema", "row_count"]);
  assert.deepEqual(fields, { profile: "full", selected_checks: ["schema", "row_count"] });
  assert.ok(!("mode" in fields) && !("full_compare" in fields) && !("include_row_comparison" in fields));
});

test("the full data comparison alone sends mode full_data, the default profile and no selected checks", () => {
  const fields = mode.runFields(true, "full", []);
  assert.equal(fields.mode, "full_data");
  assert.equal(fields.profile, "standard");
  assert.ok(!("selected_checks" in fields) && !("include_row_comparison" in fields));
  assert.deepEqual(fields.full_compare, {
    max_rows_per_table: 0,
    parallel: { max_parallel_tables: 1, max_parallel_partitions: 6, max_total_workers: 6 },
  });
});

test("the full data comparison together with other checks is one standard run that adds it", () => {
  const fields = mode.runFields(true, "custom", ["schema", "row_count"]);
  assert.ok(!("mode" in fields));
  assert.equal(fields.profile, "custom");
  assert.deepEqual(fields.selected_checks, ["schema", "row_count"]);
  assert.equal(fields.include_row_comparison, true);
  assert.equal(fields.full_compare.max_rows_per_table, 0);
});

test("the allow list goes into the request only when it is not empty", () => {
  assert.ok(!("allow_unindexed_tables" in mode.runFields(true, "standard", [], mode.DEFAULT_WORKER_SETTINGS).full_compare));
  assert.ok(!("allow_unindexed_tables" in mode.runFields(true, "standard", [], mode.DEFAULT_WORKER_SETTINGS, []).full_compare));
  const fields = mode.runFields(true, "standard", [], mode.DEFAULT_WORKER_SETTINGS, ["HR.ORDERS"]);
  assert.deepEqual(fields.full_compare.allow_unindexed_tables, ["HR.ORDERS"]);
  assert.deepEqual(mode.runFields(true, "custom", ["schema"], mode.DEFAULT_WORKER_SETTINGS, ["HR.ORDERS"]).full_compare.allow_unindexed_tables, ["HR.ORDERS"]);
  // Runs without the comparison never carry it.
  assert.ok(!("full_compare" in mode.runFields(false, "full", ["schema"], mode.DEFAULT_WORKER_SETTINGS, ["HR.ORDERS"])));
});

test("a re-run of a stored run keeps its allow list", () => {
  const stored = { mode: "full_data", full_compare: { allow_unindexed_tables: ["HR.ORDERS"] } };
  assert.deepEqual(mode.allowUnindexedOf(stored), ["HR.ORDERS"]);
  assert.deepEqual(mode.rerunFields(stored).full_compare.allow_unindexed_tables, ["HR.ORDERS"]);
  assert.deepEqual(mode.allowUnindexedOf({ mode: "full_data" }), []);
  assert.ok(!("allow_unindexed_tables" in mode.rerunFields({ mode: "full_data" }).full_compare));
});

test("the selection rules follow the checks", () => {
  assert.equal(mode.selectionIsValid(false, 0), false);
  assert.equal(mode.selectionIsValid(false, 2), true);
  assert.equal(mode.selectionIsValid(true, 0), true);
  assert.equal(mode.selectionSummary(true, 0), "Full data comparison");
  assert.equal(mode.selectionSummary(true, 3), "3 checks selected + full data comparison");
  assert.equal(mode.selectionSummary(false, 3), "3 checks selected");
  assert.equal(mode.reviewSummary(true, "full", 0), "full data comparison");
  assert.equal(mode.reviewSummary(true, "custom", 4), "custom / 4 checks + full data comparison");
  assert.equal(mode.reviewSummary(false, "full", 9), "full / 9 checks");
});

test("worker settings are whole numbers and partitions never exceed the global cap", () => {
  const clean = mode.clampWorkerSettings({ maxParallelTables: 0, maxParallelPartitions: 9, maxTotalWorkers: 4, maxRowsPerTable: -5 });
  assert.deepEqual(clean, { maxParallelTables: 1, maxParallelPartitions: 4, maxTotalWorkers: 4, maxRowsPerTable: 0 });
  assert.deepEqual(mode.clampWorkerSettings({ maxTotalWorkers: "3.7", maxParallelPartitions: Number.NaN }),
    { maxParallelTables: 1, maxParallelPartitions: 3, maxTotalWorkers: 3, maxRowsPerTable: 0 });
  assert.deepEqual(mode.clampWorkerSettings({}), mode.DEFAULT_WORKER_SETTINGS);
  assert.equal(mode.fullCompareOverrides({ ...mode.DEFAULT_WORKER_SETTINGS, maxTotalWorkers: 2 }).parallel.max_parallel_partitions, 2);
});

test("runs saved before the mode existed read back as standard", () => {
  assert.equal(mode.isFullDataRun(undefined), false);
  assert.equal(mode.isFullDataRun({ profile: "full" }), false);
  assert.equal(mode.isFullDataRun({ mode: "standard" }), false);
  assert.equal(mode.isFullDataRun({ mode: "full_data" }), true);
});

test("a re-run carries the mode and the worker settings across", () => {
  const stored = { mode: "full_data", profile: "standard", selected_checks: null,
    full_compare: { max_rows_per_table: 500, parallel: { max_parallel_tables: 2, max_parallel_partitions: 3, max_total_workers: 4 } } };
  const fields = mode.rerunFields(stored);
  assert.equal(fields.mode, "full_data");
  assert.ok(!("selected_checks" in fields));
  assert.deepEqual(fields.full_compare, { max_rows_per_table: 500, parallel: { max_parallel_tables: 2, max_parallel_partitions: 3, max_total_workers: 4 } });
  assert.deepEqual(mode.workerSettingsOf(stored), { maxParallelTables: 2, maxParallelPartitions: 3, maxTotalWorkers: 4, maxRowsPerTable: 500 });
  assert.deepEqual(mode.rerunFields({ profile: "custom", selected_checks: ["schema"] }),
    { mode: "standard", profile: "custom", selected_checks: ["schema"] });
  assert.deepEqual(mode.rerunFields({ mode: "standard" }), { mode: "standard", profile: "standard", selected_checks: undefined });
});

test("a re-run of a standard run that also compared every row keeps both", () => {
  const stored = { mode: "standard", include_row_comparison: true, profile: "custom", selected_checks: ["schema", "row_count"],
    full_compare: { max_rows_per_table: 10, parallel: { max_total_workers: 4 } } };
  assert.equal(mode.comparedEveryRow(stored), true);
  assert.equal(mode.comparedEveryRow({ mode: "full_data" }), true);
  assert.equal(mode.comparedEveryRow({ mode: "standard" }), false);
  const fields = mode.rerunFields(stored);
  assert.equal(fields.include_row_comparison, true);
  assert.deepEqual(fields.selected_checks, ["schema", "row_count"]);
  assert.equal(fields.profile, "custom");
  assert.equal(fields.full_compare.max_rows_per_table, 10);
});

test("a stored full data run without settings falls back to the defaults", () => {
  assert.deepEqual(mode.workerSettingsOf({ mode: "full_data" }), mode.DEFAULT_WORKER_SETTINGS);
});

test("resume is offered only for a full data run that failed or was interrupted", () => {
  const base = { fullData: true, runId: "abc", running: false, runState: "interrupted" };
  assert.equal(mode.canResumeRun(base), true);
  assert.equal(mode.canResumeRun({ ...base, runState: "failed" }), true);
  assert.equal(mode.canResumeRun({ ...base, runState: "cancelled" }), true);
  assert.equal(mode.canResumeRun({ ...base, runState: "completed" }), false);
  assert.equal(mode.canResumeRun({ ...base, runState: null }), false);
  assert.equal(mode.canResumeRun({ ...base, running: true }), false);
  assert.equal(mode.canResumeRun({ ...base, runId: null }), false);
  assert.equal(mode.canResumeRun({ ...base, fullData: false }), false);
  assert.equal(mode.RESUME_LABEL, "Resume interrupted run");
});

test("tables at the same time never exceed the connection budget (one pair per table)", () => {
  const clamped = mode.clampWorkerSettings({ maxParallelTables: 4, maxTotalWorkers: 2 });
  assert.equal(clamped.maxParallelTables, 2);
  assert.equal(mode.clampWorkerSettings({ maxParallelTables: 2, maxTotalWorkers: 6 }).maxParallelTables, 2);
});
