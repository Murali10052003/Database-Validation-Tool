import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/validation/workflowModel.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
const model = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);

const stage = (overrides = {}) => model.workflowStage({ connected: true, discovering: false, hasPlan: false, mappingDirty: false, ...overrides });

test("stage follows connections, discovery and unsaved mapping changes", () => {
  assert.equal(stage({ connected: false, hasPlan: true }), 1);
  assert.equal(stage(), 2);
  assert.equal(stage({ discovering: true, hasPlan: true }), 3);
  assert.equal(stage({ hasPlan: true, mappingDirty: true }), 4);
  assert.equal(stage({ hasPlan: true }), 5);
});

test("review and the run button unlock only after discovery finishes", () => {
  assert.deepEqual([1, 2, 3, 4, 5].map(value => model.stepUnlocked("review", value)), [false, false, false, true, true]);
  assert.deepEqual([1, 2, 3].map(value => model.stepUnlocked("discovery", value)), [false, true, true]);
  assert.equal(model.furthestUnlocked("review", 2), "discovery");
  assert.equal(model.furthestUnlocked("review", 1), "connections");
  assert.equal(model.furthestUnlocked("review", 5), "review");
  assert.deepEqual([1, 2, 3, 4, 5].map(value => model.stepTone("discovery", value)), ["locked", "progress", "progress", "warn", "done"]);
});

test("a plan without source tables cannot unlock review, even with target tables", () => {
  for (const plan of [null, { source: { tables: 0 }, target: { tables: 3 } }]) {
    assert.equal(model.hasSourceTables(plan), false);
    assert.equal(model.stepUnlocked("review", stage({ hasPlan: model.hasSourceTables(plan) })), false);
  }
  const plan = { source: { tables: 1 }, target: { tables: 0 } };
  assert.equal(model.hasSourceTables(plan), true);
  assert.equal(model.stepUnlocked("review", stage({ hasPlan: model.hasSourceTables(plan) })), true);
});

test("only the API's empty-source rejection triggers the empty discovery warning", () => {
  assert.equal(model.isEmptySourceDiscoveryError({
    status: 400, message: "No source tables were discovered. Check the source schema selection.",
  }), true);
  assert.equal(model.isEmptySourceDiscoveryError({
    status: 400, message: "Schema not found or not visible to this connection: NOPE",
  }), false);
  assert.equal(model.isEmptySourceDiscoveryError({ status: 409, message: "Discovery cancelled" }), false);
});

test("picking toggles the selected side and blocks invalid pairs", () => {
  const selected = { source: "a", target: "b" };
  assert.deepEqual(model.pickDecision("source", "a", selected, false), { action: "clear" });
  assert.deepEqual(model.pickDecision("target", "a", selected, true), { action: "reject", reason: "same-connection" });
  assert.deepEqual(model.pickDecision("target", "c", selected, false), { action: "reject", reason: "source-only" });
  assert.deepEqual(model.pickDecision("source", "c", selected, false), { action: "set" });
});

test("picking another database keeps the server key; another host or user changes it", () => {
  const connection = { type: "azure_postgresql", host: "pg", port: 5432, username: "u", database: "finance" };
  assert.equal(model.serverKey(connection), model.serverKey({ ...connection, database: "hr" }));
  assert.notEqual(model.serverKey(connection), model.serverKey({ ...connection, host: "other" }));
  assert.notEqual(model.serverKey(connection), model.serverKey({ ...connection, username: "v" }));
});

test("a listed server waits until the connection's database has been picked", () => {
  const connection = { type: "azure_postgresql", host: "pg", username: "u", database: "finance" };
  const server = model.serverKey(connection);
  assert.equal(model.awaitingDatabase({ server }, connection), true);
  assert.equal(model.awaitingDatabase({ server, picked: "hr" }, connection), true);
  assert.equal(model.awaitingDatabase({ server, picked: "finance" }, connection), false);
  // No list (not PostgreSQL, or listing failed) or another server: nothing to pick.
  assert.equal(model.awaitingDatabase(null, connection), false);
  assert.equal(model.awaitingDatabase({ server }, { ...connection, host: "other" }), false);
});

test("links hold ids and step only; deleted ids and later steps are reported", () => {
  assert.equal(model.linkSearch("a", null, "discovery"), "source=a&step=discovery");
  const parsed = model.parseLink(new URLSearchParams("source=gone&target=b&step=review&from=connections"), ["a", "b"]);
  assert.deepEqual(parsed, { hasLink: true, source: null, target: "b", missing: ["source"], lockedStep: "review", fromConnections: true });
  assert.equal(model.parseLink(new URLSearchParams("step=review"), []).lockedStep, null);
  assert.equal(model.parseLink(new URLSearchParams("source=a&step=connections"), ["a"]).lockedStep, null);
});

test("a refresh or the address this page wrote itself is not a shared link", () => {
  const own = model.linkSearch("a", "b", "connections");
  assert.equal(model.isOwnAddress(own, null, "reload"), true);
  assert.equal(model.isOwnAddress(own, null, "back_forward"), true);
  assert.equal(model.isOwnAddress(own, own, "navigate"), true);
  assert.equal(model.isOwnAddress(own, null, "navigate"), false);
  assert.equal(model.isOwnAddress(own, model.linkSearch("x", "y", "connections"), "navigate"), false);
  assert.equal(model.isOwnAddress(own, null, null), false);
});

test("sidebar badge mirrors the stage, discovery percent and a running validation", () => {
  assert.deepEqual(model.runBadge(3, 41.6, false), { text: "42%", tone: "info", spinning: true });
  assert.equal(model.runBadge(1, null, false).text, "Step 1");
  assert.equal(model.runBadge(5, null, false).tone, "ok");
  assert.equal(model.runBadge(5, null, true).text, "Running");
  assert.equal(model.unmatchedSourceTables([{ unmatched_source_tables: ["A", "B"] }, { unmatched_source_tables: [] }]), 2);
});
