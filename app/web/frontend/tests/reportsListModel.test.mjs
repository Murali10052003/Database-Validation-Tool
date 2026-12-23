import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/reportsListModel.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText;
const model = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

const report = (id, name, status, passed = 0, total = 0) =>
  ({ migration_id: id, migration_name: name, overall_status: status, total, passed, failed: 0, warning: 0 });
const reports = [
  report("a1", "Ad-hoc migration", "FAIL", 2, 4), report("b2", "Testing", "ERROR"),
  report("c3", "Oracle test", "WARNING", 8, 10), report("d4", "Ad-hoc migration", "PASS", 5, 5)];

test("errors count with failures in the status totals", () => {
  assert.deepEqual(model.reportCounts(reports), { all: 4, FAIL: 2, WARNING: 1, PASS: 1 });
});

test("reports are filtered by status and by a part of the name or id, keeping their order", () => {
  const ids = (filter, query = "") => model.filterReports(reports, filter, query).map((r) => r.migration_id);
  assert.deepEqual(ids("all"), ["a1", "b2", "c3", "d4"]);
  assert.deepEqual(ids("FAIL"), ["a1", "b2"]);
  assert.deepEqual(ids("PASS", "AD-HOC"), ["d4"]);
  assert.deepEqual(ids("all", " c3 "), ["c3"]);
  assert.deepEqual(ids("WARNING", "testing"), []);
});

test("reports are split into full data and standard, and older reports count as standard", () => {
  const typed = [{ ...report("a1", "One", "FAIL"), mode: "full_data" }, report("b2", "Two", "PASS"),
    { ...report("c3", "Three", "WARNING"), mode: "standard" }, { ...report("d4", "Four", "FAIL"), mode: "full_data" }];
  assert.deepEqual(typed.map((r) => model.reportKind(r)), ["full_data", "standard", "standard", "full_data"]);
  const groups = model.splitByKind(typed);
  assert.deepEqual(groups.full_data.map((r) => r.migration_id), ["a1", "d4"]);
  assert.deepEqual(groups.standard.map((r) => r.migration_id), ["b2", "c3"]);
  assert.deepEqual(model.splitByKind([]), { full_data: [], standard: [] });
  assert.equal(model.kindLabel("full_data"), "Row-level data comparison");
  assert.equal(model.kindLabel("standard"), "Standard validation");
});

test("the pass share rounds down so a failing report never shows 100%", () => {
  assert.equal(model.passPercent({ passed: 2, total: 4 }), 50);
  assert.equal(model.passPercent({ passed: 999, total: 1000 }), 99);
  assert.equal(model.passPercent({ passed: 0, total: 0 }), 0);
});

test("reports are paged 25 at a time and a stray page is clamped", () => {
  const rows = Array.from({ length: 60 }, (_, i) => i);
  assert.deepEqual([0, 1, 2].map((p) => model.pageOfReports(rows, p).rows.length), [25, 25, 10]);
  assert.equal(model.pageOfReports(rows, 9).page, 2);
  assert.equal(model.pageOfReports(rows, 1).offset, 25);
  assert.equal(model.pageOfReports([], 0).pages, 1);
});
