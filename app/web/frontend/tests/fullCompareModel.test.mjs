import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/fullCompareModel.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText;
const model = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

const detail = (extra = {}) => ({
  key_columns: ["ID"], compared_columns: ["NAME"], omitted_columns: [], encoding_version: "FDV-ENC v2",
  normalisation: {}, source_rows: 48_200_000, target_rows: 48_200_000, matched: 48_198_793,
  missing_in_target: 3, extra_in_target: 0, changed: 1204, duplicate_source_keys: 0, duplicate_target_keys: 0,
  changed_column_counts: {}, drill_down_rows: 0, sample_keys: {}, keys_written: 0, keys_truncated: false,
  mismatch_files: [], complete: true, rows_verified: 48_200_000, row_cap_hit: false, order_violation: false,
  cancelled: false, notes: [], workers: 4, partitions: [], snapshot_consistent: false, resumed: false,
  resume_count: 0, ...extra });

const small = (extra = {}) => detail({
  source_rows: 6, target_rows: 6, matched: 6, changed: 0, missing_in_target: 0, ...extra });

const problem = (key, kind, columns = []) => ({ key, problem: kind, columns });

test("a column that became NULL on one side only names the side next to its name", () => {
  const d = small({ changed: 2, problem_rows: [
    { key: [2], problem: "changed", columns: ["NAME"], null_changes: { NAME: "null_in_target" } },
    { key: [3], problem: "changed", columns: ["AMT", "NAME"], null_changes: { AMT: "null_in_source" } },
    problem([4], "changed", ["NAME"]),
  ] });
  const rows = model.problemRows(d);
  assert.deepEqual(rows[0].columns.map((name) => model.columnLabel(rows[0], name)), ["NAME (NULL in target)"]);
  assert.deepEqual(rows[1].columns.map((name) => model.columnLabel(rows[1], name)), ["AMT (NULL in source)", "NAME"]);
  assert.deepEqual(rows[2].columns.map((name) => model.columnLabel(rows[2], name)), ["NAME"]);
  assert.deepEqual(rows[2].nullChanges, {});
});

test("compact numbers match the HTML and CSV exports", () => {
  assert.deepEqual([999, 1204, 999_999, 1_000_000, 48_200_000, 999_960_000, 1_500_000_000].map(model.compact),
    ["999", "1,204", "999,999", "1.0M", "48.2M", "1.0B", "1.5B"]);
});

test("the one-line summary for a complete result", () => {
  assert.equal(model.summaryLine(detail()), "1,204 changed · 3 missing · 0 extra of 48.2M rows");
});

test("an incomplete result without mismatches says why, with the partition number", () => {
  const partitions = Array.from({ length: 24 }, (_, no) => ({ no, status: no === 6 ? "failed" : "completed" }));
  const d = detail({ changed: 0, missing_in_target: 0, complete: false, failure: "partition_failed", partitions });
  assert.equal(model.summaryLine(d), "Incomplete: partition 7/24 failed");
});

test("incomplete mismatches keep the counts and add the reason", () => {
  const d = detail({ complete: false, cancelled: true, rows_verified: 1000, est_rows: 48_000_000 });
  assert.equal(model.summaryLine(d), "1,204 changed · 3 missing · 0 extra of 48.2M rows (incomplete: cancelled)");
  assert.equal(model.incomplete(detail()), null);
});

test("order violations and the row cap are separate reasons", () => {
  assert.equal(model.incomplete(detail({ order_violation: true, complete: false })).kind, "order_violation");
  assert.equal(model.incomplete(detail({ row_cap_hit: true })).kind, "row_cap");
});

test("next actions follow the kind of difference", () => {
  const texts = model.nextActions(detail({ duplicate_target_keys: 1 }), "FAIL").join(" | ");
  assert.match(texts, /check the load, filters/);
  assert.match(texts, /listed columns/);
  assert.match(texts, /primary\/unique constraint/);
  assert.match(model.nextActions(detail({ complete: false, cancelled: true }), "FAIL")[0], /resume/);
  assert.match(model.nextActions(detail({ complete: false, order_violation: true }), "ERROR")[0], /collation/);
  assert.match(model.nextActions(detail({ changed: 0, missing_in_target: 0 }), "NOT_SUPPORTED")[0], /primary or unique key/);
  assert.match(model.nextActions(detail({ changed: 0, missing_in_target: 0 }), "PASS")[0], /No corrective action/);
});

test("the mismatch download needs written keys and a run id", () => {
  assert.equal(model.mismatchUrl("abc", "HR.EMP"), "/api/runs/abc/mismatches/HR.EMP");
  const withKeys = detail({ keys_written: 3, mismatch_files: ["a/b.jsonl"] });
  assert.equal(model.canDownloadMismatches(withKeys, "abc"), true);
  assert.equal(model.canDownloadMismatches(withKeys, null), false);
  assert.equal(model.canDownloadMismatches(detail(), "abc"), false);
});

test("the sentence is plain for zero and for some problems", () => {
  assert.equal(model.problemSentence(small()), "All 6 rows match.");
  assert.equal(model.problemSentence(small({ matched: 4, changed: 1, missing_in_target: 1 })), "2 problems found in 6 rows.");
  assert.equal(model.problemSentence(small({ source_rows: 1, matched: 0, changed: 1 })), "1 problem found in 1 row.");
  assert.equal(model.problemSentence(detail()), "1,207 problems found in 48,200,000 rows.");
});

test("an unfinished check never claims that all rows match", () => {
  const stopped = small({ complete: false, cancelled: true });
  assert.equal(model.problemSentence(stopped), "No problems found in the rows that were checked.");
});

test("key values are shown per key column, a NULL key part as NULL", () => {
  const d = small({ key_columns: ["ORDER_ID", "LINE_NO"],
    problem_rows: [problem([1, 3], "changed", ["QTY"]), problem(["a", null], "missing_in_target")] });
  assert.deepEqual(model.keyHeaders(d), ["ORDER_ID", "LINE_NO"]);
  assert.deepEqual(model.problemRows(d).map((r) => r.keys), [["1", "3"], ["a", "NULL"]]);
  assert.deepEqual(model.keyHeaders(small({ key_columns: [] })), ["Key"]);
});

test("the key note says whether the primary key or a unique key identifies the rows", () => {
  assert.equal(model.keyNote(small({ key_kind: "primary_key" })), "Each row is identified by the table's primary key: ID");
  assert.equal(model.keyNote(small({ key_kind: "unique", key_columns: ["A", "B"] })), "Each row is identified by the table's unique key: A, B");
  assert.equal(model.keyNote(small({ key_columns: [] })), null);
});

test("problem rows are ordered changed, missing, only in target, duplicate and keep key order", () => {
  const d = small({
    problem_rows: [
      problem([9], "duplicate_key"), problem([7], "extra_in_target"), problem([5], "missing_in_target"),
      problem([2], "changed", ["NAME", "AMT"]), problem([1], "changed", ["NAME"])] });
  assert.deepEqual(model.problemRows(d).map((r) => [r.keys[0], r.label, r.columns]), [
    ["2", "Different values", ["NAME", "AMT"]],
    ["1", "Different values", ["NAME"]],
    ["5", "Missing in target", []],
    ["7", "Only in target", []],
    ["9", "Duplicate key", []]]);
  assert.deepEqual(model.problemRows(small()), []);
});

test("the filter tabs count every problem and filter the listed rows", () => {
  const d = small({
    changed: 1204, missing_in_target: 1, extra_in_target: 1, matched: 0,
    problem_rows: [problem([1], "changed", ["NAME"]), problem([5], "missing_in_target"),
      problem([7], "extra_in_target"), problem([9], "duplicate_key")] });
  assert.deepEqual(model.problemTabs(d).map((t) => [t.id, t.label, t.count]), [
    ["all", "All", 1206], ["changed", "Different", 1204],
    ["missing_in_target", "Missing", 1], ["extra_in_target", "Only in target", 1]]);
  const rows = model.problemRows(d);
  const keys = (query) => model.filterProblems(rows, { ...model.NO_QUERY, ...query }).map((r) => r.keys[0]);
  assert.deepEqual(keys({}), ["1", "5", "7", "9"]);
  assert.deepEqual(keys({ tab: "missing_in_target" }), ["5"]);
  assert.deepEqual(keys({ tab: "changed" }), ["1"]);
});

test("rows can be found by a part of the key and by a column that differs", () => {
  const rows = model.problemRows(small({ problem_rows: [
    problem([1004], "changed", ["QTY", "PRICE"]), problem([1005], "changed", ["PRICE"]),
    problem([2004], "missing_in_target")] }));
  const keys = (query) => model.filterProblems(rows, { ...model.NO_QUERY, ...query }).map((r) => r.keys[0]);
  assert.deepEqual(keys({ search: " 004 " }), ["1004", "2004"]);
  assert.deepEqual(keys({ column: "PRICE" }), ["1004", "1005"]);
  assert.deepEqual(keys({ column: "QTY", search: "1005" }), []);
  assert.deepEqual(model.differingColumnNames(rows), ["PRICE", "QTY"]);
  assert.equal(model.isFiltered(model.NO_QUERY), false);
  assert.equal(model.isFiltered({ ...model.NO_QUERY, search: "  " }), false);
  assert.equal(model.isFiltered({ ...model.NO_QUERY, column: "QTY" }), true);
  assert.equal(model.isFiltered({ ...model.NO_QUERY, tab: "changed" }), true);
});

test("sorting by a key column is numeric for numbers, and a second click reverses it", () => {
  const rows = model.problemRows(small({ problem_rows: [
    problem([10, "b"], "changed"), problem([9, "a"], "missing_in_target"), problem([100, "a"], "changed")] }));
  const order = (sort) => model.sortProblems(rows, sort).map((r) => r.keys.join("/"));
  assert.deepEqual(order(null), ["10/b", "100/a", "9/a"]);
  assert.deepEqual(order({ by: 0, dir: 1 }), ["9/a", "10/b", "100/a"]);
  assert.deepEqual(order({ by: 0, dir: -1 }), ["100/a", "10/b", "9/a"]);
  assert.deepEqual(order({ by: 1, dir: 1 }), ["100/a", "9/a", "10/b"]);
  assert.deepEqual(order({ by: "problem", dir: -1 }), ["9/a", "10/b", "100/a"]);
  const first = model.nextSort(null, 0);
  assert.deepEqual([first, model.nextSort(first, 0), model.nextSort(first, "problem")],
    [{ by: 0, dir: 1 }, { by: 0, dir: -1 }, { by: "problem", dir: 1 }]);
});

test("the summary strip hides zeros except match", () => {
  assert.deepEqual(model.summaryStats(small()).map((c) => c.label), ["rows in source", "rows in target", "match"]);
  const none = model.summaryStats(small({ matched: 0, source_rows: 0, target_rows: 0 }));
  assert.deepEqual(none.map((c) => c.label), ["match"]);
  const all = model.summaryStats(small({ changed: 1, missing_in_target: 2, extra_in_target: 3, duplicate_target_keys: 4 }));
  assert.deepEqual(all.map((c) => [c.label, c.value]), [
    ["rows in source", 6], ["rows in target", 6], ["match", 6], ["different", 1],
    ["missing in target", 2], ["only in target", 3], ["duplicate keys", 4]]);
});

test("the match bar never rounds a table with problems up to 100%", () => {
  const bar = model.matchSummary(detail({ source_rows: 250_000, matched: 248_915 }));
  assert.equal(bar.left, "99.56% of source rows match");
  assert.equal(bar.right, "1,085 of 250,000 source rows need attention");
  assert.equal(model.matchSummary(detail({ source_rows: 10_000_000, matched: 9_999_999 })).left, "99.99% of source rows match");
  assert.equal(model.matchSummary(detail({ source_rows: 4, matched: 2 })).left, "50.0% of source rows match");
  assert.equal(model.matchSummary(small()).left, "100.0% of source rows match");
  assert.equal(model.matchSummary(small({ source_rows: 0, matched: 0 })), null);
});

test("the list says what it shows, and when it holds fewer rows than there are problems", () => {
  const rows = Array.from({ length: 1000 }, (_, i) => problem([i], "changed", ["NAME"]));
  const d = detail({ problem_rows: rows, changed: 1000, missing_in_target: 145 });
  const listed = model.problemRows(d);
  assert.equal(model.showingLine(model.pageOf(listed, 0), listed.length, false), "Showing 1–50 of 1,000");
  assert.equal(model.showingLine(model.pageOf(listed, 19), listed.length, true), "Showing 951–1,000 of 1,000 (filtered)");
  assert.equal(model.showingLine(model.pageOf([], 0), 0, true), "Showing 0");
  assert.equal(model.limitNote(d, "all"), "The list shows the first 1,000 of 1,145 problems. Download the full list to see all of them.");
  assert.equal(model.limitNote(d, "changed"), null);
  assert.equal(model.limitNote(d, "missing_in_target"), null);
});

test("rows are paged by the chosen size and a stray page is clamped", () => {
  const rows = model.problemRows(small({ problem_rows: Array.from({ length: 120 }, (_, i) => problem([i], "changed")) }));
  assert.deepEqual([model.pageOf(rows, 0).rows.length, model.pageOf(rows, 1).rows.length, model.pageOf(rows, 2).rows.length], [50, 50, 20]);
  assert.equal(model.pageOf(rows, 2).pages, 3);
  assert.equal(model.pageOf(rows, 9).page, 2);
  assert.equal(model.pageOf(rows, 1, 25).offset, 25);
  assert.equal(model.pageOf(rows, 0, 200).pages, 1);
  assert.equal(model.pageOf([], 0).pages, 1);
  assert.deepEqual(model.PAGE_SIZES, [25, 50, 100, 200]);
});

test("the stopped-early banner appears only for an unfinished check, in plain words", () => {
  assert.equal(model.stoppedEarlyBanner(small()), null);
  for (const extra of [{ cancelled: true }, { order_violation: true }, { row_cap_hit: true },
    { complete: false, failure: "partition_failed", partitions: [{ no: 0, status: "failed" }] }]) {
    assert.equal(model.stoppedEarlyBanner(small(extra)), "This check stopped early, so these results are incomplete.");
  }
});

test("the omitted-columns line appears only when columns were left out", () => {
  assert.equal(model.omittedColumnsLine(small()), null);
  const d = small({ omitted_columns: [{ name: "DOC", reason: "LOB column excluded (CLOB)" }, { name: "TSTZ", reason: "" }] });
  assert.equal(model.omittedColumnsLine(d), "Some columns were not compared: DOC (LOB column excluded (CLOB)); TSTZ");
});

test("nothing the dialog says uses internal wording", () => {
  const d = small({ changed: 1, matched: 5, cancelled: true,
    omitted_columns: [{ name: "DOC", reason: "CLOB" }],
    problem_rows: [problem([1], "changed", ["NAME"])] });
  const text = [model.problemSentence(d), model.stoppedEarlyBanner(d), model.omittedColumnsLine(d), model.keyNote(d),
    ...model.summaryStats(d).map((c) => c.label), ...model.problemTabs(d).map((t) => t.label),
    model.matchSummary(d).left, model.matchSummary(d).right, model.limitNote(d, "all") ?? "",
    ...model.problemRows(d).flatMap((r) => [r.label, ...r.columns]),
    model.showingLine(model.pageOf(model.problemRows(d), 0), 1, true)].join(" ");
  assert.doesNotMatch(text, /drill|partition|FDV|JSONL|normalis|snapshot|worker/i);
});
