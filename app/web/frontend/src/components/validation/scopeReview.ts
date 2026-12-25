import type { PlanResponse } from "../../api/types";

// A matched / unmatched view of the tables a plan covers, grouped by source schema, plus the
// helpers the object-scope review needs. Pure functions only so they can be unit tested.

export type RowState = "matched" | "mapped" | "review" | "source-only";
export type StatusFilter = "all" | "attention" | "matched" | "review" | "source-only" | "excluded";
export type TableSort = "source-asc" | "source-desc" | "target-asc" | "target-desc";

export interface ReviewRow {
  // SCHEMA.TABLE: the key used by included/excluded objects and by table overrides.
  id: string;
  schema: string;
  table: string;
  // Qualified target (schema.table), or "" when there is none.
  target: string;
  state: RowState;
  // A likely target among the unmapped target tables (unqualified name).
  suggestion?: { target: string; score: number };
}

export interface ReviewGroup {
  schema: string;
  targetSchema: string;
  rows: ReviewRow[];
  // Target tables of the matched schema that no source table maps to (unqualified).
  unmapped: string[];
}

export interface ScopeState {
  all: boolean;
  included: string[];
  excluded: string[];
}

export interface ReviewCounts {
  total: number;
  matched: number;
  review: number;
  sourceOnly: number;
  targetOnly: number;
  included: number;
  excluded: number;
}

export const MIN_SUGGESTION = 0.8;
const MAX_SUGGESTION_PAIRS = 40_000;
const lower = (value: string) => value.toLowerCase();

function levenshtein(a: string, b: string): number {
  let previous = Array.from({ length: b.length + 1 }, (_, index) => index);
  for (let i = 1; i <= a.length; i++) {
    const current = [i];
    for (let j = 1; j <= b.length; j++) {
      current[j] = Math.min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    }
    previous = current;
  }
  return previous[b.length];
}

// 0..1 similarity ignoring case and punctuation (CUSTOMER_ITEMS vs customer_item).
export function similarity(a: string, b: string): number {
  const normalise = (value: string) => lower(value).replace(/[^a-z0-9]/g, "");
  const x = normalise(a), y = normalise(b);
  if (!x || !y) return 0;
  return x === y ? 1 : 1 - levenshtein(x, y) / Math.max(x.length, y.length);
}

// One-to-one best matches between unmatched source tables and unmapped target tables.
export function suggestTargets(tables: string[], targets: string[]): Map<string, { target: string; score: number }> {
  const result = new Map<string, { target: string; score: number }>();
  if (!tables.length || !targets.length || tables.length * targets.length > MAX_SUGGESTION_PAIRS) return result;
  const pairs: { table: string; target: string; score: number }[] = [];
  for (const table of tables) {
    for (const target of targets) {
      const score = similarity(table, target);
      if (score >= MIN_SUGGESTION) pairs.push({ table, target, score });
    }
  }
  pairs.sort((a, b) => b.score - a.score || a.table.localeCompare(b.table));
  const usedTargets = new Set<string>();
  for (const pair of pairs) {
    if (result.has(pair.table) || usedTargets.has(pair.target)) continue;
    result.set(pair.table, { target: pair.target, score: pair.score });
    usedTargets.add(pair.target);
  }
  return result;
}

export function buildReview(plan: PlanResponse, schemas: Record<string, string>, overrides: Record<string, string>): ReviewGroup[] {
  const mapped = new Map(Object.entries(overrides).map(([key, value]) => [lower(key), value.trim()] as [string, string]).filter(([, value]) => value));
  return plan.schema_matches.map(match => {
    const targetSchema = schemas[match.source] || match.target;
    const freed: string[] = [];
    const row = (table: string, auto: string): ReviewRow => {
      const id = `${match.source}.${table}`;
      const override = mapped.get(lower(id));
      if (override && lower(override) !== lower(auto)) {
        if (auto) freed.push(auto.slice(auto.indexOf(".") + 1));
        return { id, schema: match.source, table, target: override, state: "mapped" };
      }
      return { id, schema: match.source, table, target: auto, state: auto ? "matched" : "source-only" };
    };
    const rows = [
      ...match.matched_tables.map(table => row(table.source, `${targetSchema}.${table.target}`)),
      ...match.unmatched_source_tables.map(table => row(table, "")),
    ].sort((a, b) => a.table.localeCompare(b.table));
    const prefix = `${lower(targetSchema)}.`;
    const used = new Set(rows.filter(item => lower(item.target).startsWith(prefix)).map(item => lower(item.target.slice(prefix.length))));
    const unmapped = [...new Set([...match.unmatched_target_tables, ...freed])]
      .filter(table => !used.has(lower(table)))
      .sort((a, b) => a.localeCompare(b));
    const suggestions = suggestTargets(rows.filter(item => item.state === "source-only").map(item => item.table), unmapped);
    for (const item of rows) {
      const suggestion = item.state === "source-only" ? suggestions.get(item.table) : undefined;
      if (suggestion) Object.assign(item, { state: "review" as const, suggestion });
    }
    return { schema: match.source, targetSchema, rows, unmapped };
  });
}

// Unmapped target tables that are not simply the suggestion for some source table.
export function targetOnlyTables(group: ReviewGroup): string[] {
  const suggested = new Set(group.rows.map(row => lower(row.suggestion?.target ?? "")));
  return group.unmapped.filter(table => !suggested.has(lower(table)));
}

export function sortReviewRows(rows: ReviewRow[], sort: TableSort): ReviewRow[] {
  const targetSort = sort.startsWith("target");
  const direction = sort.endsWith("desc") ? -1 : 1;
  const name = (row: ReviewRow) => targetSort
    ? (row.target ? row.target.slice(row.target.indexOf(".") + 1) : row.suggestion?.target || "")
    : row.table;
  return [...rows].sort((a, b) => {
    const first = name(a), second = name(b);
    if (!first || !second) return first ? -1 : second ? 1 : a.table.localeCompare(b.table);
    return direction * first.localeCompare(second) || a.table.localeCompare(b.table);
  });
}

/* ------------------------------------------------------------------ object scope */

// Excluded objects always win; an object matches a name equal to it or to one of its parents (schema).
export function scopeMatcher(scope: ScopeState): (id: string) => boolean {
  const hit = (names: Set<string>, id: string) => {
    const key = lower(id);
    if (names.has(key)) return true;
    for (let dot = key.indexOf("."); dot > 0; dot = key.indexOf(".", dot + 1)) if (names.has(key.slice(0, dot))) return true;
    return false;
  };
  const included = new Set(scope.included.map(lower)), excluded = new Set(scope.excluded.map(lower));
  return id => (scope.all || hit(included, id)) && !hit(excluded, id);
}

export function includedTables(plan: PlanResponse, scope: ScopeState, schemas: Record<string, string>): string[] {
  const included = scopeMatcher(scope);
  const skippedSchemas = new Set(Object.entries(schemas).filter(([, target]) => !target.trim()).map(([source]) => lower(source)));
  return plan.schema_matches.flatMap(match => {
    if (skippedSchemas.has(lower(match.source))) return [];
    return [...match.matched_tables.map(table => table.source), ...match.unmatched_source_tables]
      .sort((a, b) => a.localeCompare(b))
      .map(table => `${match.source}.${table}`)
      .filter(included);
  });
}

export function setInclusion(scope: ScopeState, ids: string[], checked: boolean): ScopeState {
  const keys = new Set(ids.map(lower));
  if (checked) {
    const excluded = scope.excluded.filter(name => !keys.has(lower(name)));
    if (scope.all) return { ...scope, excluded };
    const covered = scopeMatcher({ ...scope, excluded });
    return { ...scope, excluded, included: [...scope.included, ...ids.filter(id => !covered(id))] };
  }
  const included = scope.included.filter(name => !keys.has(lower(name)));
  const still = scopeMatcher({ ...scope, included });
  return { ...scope, included, excluded: [...scope.excluded, ...ids.filter(still)] };
}

export function reviewCounts(groups: ReviewGroup[], scope: ScopeState): ReviewCounts {
  const included = scopeMatcher(scope);
  const counts: ReviewCounts = { total: 0, matched: 0, review: 0, sourceOnly: 0, targetOnly: 0, included: 0, excluded: 0 };
  for (const group of groups) {
    counts.targetOnly += targetOnlyTables(group).length;
    for (const row of group.rows) {
      counts.total++;
      if (row.state === "review") counts.review++;
      else if (row.state === "source-only") counts.sourceOnly++;
      else counts.matched++;
      included(row.id) ? counts.included++ : counts.excluded++;
    }
  }
  return counts;
}

export function rowVisible(row: ReviewRow, included: boolean, filter: StatusFilter, query: string): boolean {
  const needle = lower(query.trim());
  if (needle && !lower(`${row.table} ${row.target} ${row.suggestion?.target ?? ""}`).includes(needle)) return false;
  switch (filter) {
    case "attention": return row.state === "review" || row.state === "source-only";
    case "matched": return row.state === "matched" || row.state === "mapped";
    case "review":
    case "source-only": return row.state === filter;
    case "excluded": return !included;
    default: return true;
  }
}

export function withOverride(overrides: Record<string, string>, id: string, target: string | null): Record<string, string> {
  const next = Object.fromEntries(Object.entries(overrides).filter(([key]) => lower(key) !== lower(id)));
  if (target) next[id] = target;
  return next;
}
