import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/runProgressModel.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
const model = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

test("UI progress hides custom query without removing other stages or modifying logs", () => {
  const events = ["connectivity", "row_count", "custom_query", "aggregate", "checksum", "checksum"]
    .map(stage => ({ stage, event: "stage_finished", details: {} }));
  const original = structuredClone(events);
  assert.deepEqual(model.visibleRunStages(events), ["connectivity", "row_count", "aggregate", "checksum"]);
  assert.deepEqual(events, original);
  assert.deepEqual(model.visibleRunStages([]), []);
});
test("a run that ends as cancelled still has a report, and the header says so", () => {
  assert.equal(model.runEnded("cancelled"), true);
  assert.equal(model.runEnded("running"), false);
  assert.equal(model.isCancelledReport({ coverage: { cancelled: true } }), true);
  assert.equal(model.isCancelledReport({ coverage: {} }), false);
  assert.equal(model.isCancelledReport(null), false);
  const base = { running: false, done: true, success: false, cancelling: false, cancelled: true };
  assert.equal(model.executionTitle(base), "Validation cancelled");
  assert.equal(model.executionTitle({ ...base, cancelled: false }), "Execution failed");
  assert.equal(model.executionTitle({ ...base, running: true, done: false }), "Validation in progress");
  assert.equal(model.executionTitle({ ...base, running: true, done: false, cancelling: true }), "Cancelling validation…");
});
