import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/runLogsModel.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText;
const model = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

test("a finished run shows its validation outcome, an unfinished one how it stands", () => {
  const view = (state, outcome = null) => model.runStatus({ state, outcome });
  assert.deepEqual(view("completed", "FAIL"), { label: "Fail", tone: "fail" });
  assert.deepEqual(view("completed", "PASS"), { label: "Pass", tone: "pass" });
  assert.deepEqual(view("completed", "WARNING"), { label: "Warning", tone: "warning" });
  assert.deepEqual(view("completed"), { label: "Completed", tone: "neutral" });
  assert.deepEqual(view("running"), { label: "Running", tone: "info" });
  assert.deepEqual(view("failed"), { label: "Error", tone: "fail" });
  assert.deepEqual(view("interrupted"), { label: "Interrupted", tone: "warning" });
});

test("durations read as seconds, minutes or hours, and a dash without an end", () => {
  const at = (s) => new Date(Date.UTC(2026, 11, 9, 17, 27, 0) + s * 1000).toISOString();
  assert.equal(model.durationText(at(0), at(19)), "19s");
  assert.equal(model.durationText(at(0), at(125)), "2m 5s");
  assert.equal(model.durationText(at(0), at(3780)), "1h 3m");
  assert.equal(model.durationText(at(0), null), "—");
  assert.equal(model.durationText(at(10), at(0)), "—");
});

test("check counts are listed worst first and zero counts are dropped", () => {
  const list = model.statusCounts({ PASS: 2, FAIL: 2, SKIPPED: 0, WARNING: 1, NOT_SUPPORTED: 3 });
  assert.deepEqual(list.map((c) => [c.status, c.label, c.count, c.tone]), [
    ["FAIL", "Fail", 2, "fail"], ["WARNING", "Warning", 1, "warning"],
    ["PASS", "Pass", 2, "pass"], ["NOT_SUPPORTED", "Not supported", 3, "neutral"]]);
});

test("levels, stages and ranges are formatted plainly", () => {
  assert.deepEqual(["error", "warning", "info", "debug"].map(model.levelTone), ["fail", "warning", "info", "neutral"]);
  assert.equal(model.stageLabel("full_data_compare"), "Row-level data comparison");
  assert.equal(model.stageLabel("discovery"), "Discovery");
  assert.equal(model.rangeText(100, 50, 230), "101–150 of 230");
  assert.equal(model.rangeText(0, 0, 0), "0");
});
