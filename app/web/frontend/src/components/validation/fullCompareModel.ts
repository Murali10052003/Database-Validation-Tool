// Pure view model of one full-data table result. Types only are imported, so `node --test` can
// load it. It formats what the backend reported; it never re-derives a status, and it only ever
// handles counts, key lists and column names (the API sends no row values).

import type { FullCompareDetail, FullCompareProblem, ValidationResult } from "../../api/types";

export function isFullDataResult(result: ValidationResult): boolean {
  return result.full_compare != null;
}

/** `1,204` below a million, `48.2M` / `1.5B` above (the HTML and CSV exports use the same rule). */
export function compact(value: number): string {
  if (value >= 999_950_000) return `${(Math.floor((value + 50_000_000) / 100_000_000) / 10).toFixed(1)}B`;
  if (value >= 1_000_000) return `${(Math.floor((value + 50_000) / 100_000) / 10).toFixed(1)}M`;
  return value.toLocaleString("en-US");
}

export type IncompleteKind = "cancelled" | "order_violation" | "partition_failed" | "row_cap" | "failed";

export interface Incomplete {
  kind: IncompleteKind;
  reason: string;
}

/** Why the comparison did not cover every row, or `null` when it did. */
export function incomplete(detail: FullCompareDetail): Incomplete | null {
  if (detail.cancelled) return { kind: "cancelled", reason: "cancelled" };
  if (detail.order_violation) return { kind: "order_violation", reason: "order violation" };
  const failed = detail.partitions.filter((p) => p.status === "failed" || p.status === "cancelled");
  const total = detail.partitions.length;
  if (detail.failure && failed.length) {
    const reason = failed.length === 1
      ? `partition ${failed[0].no + 1}/${total} failed`
      : `${failed.length} of ${total} partitions failed`;
    return { kind: "partition_failed", reason };
  }
  if (detail.row_cap_hit) return { kind: "row_cap", reason: "row limit reached" };
  if (!detail.complete && detail.failure) {
    return { kind: "failed", reason: detail.failure.replace(/_/g, " ") };
  }
  return null;
}

export function mismatchTotal(detail: FullCompareDetail): number {
  return detail.changed + detail.missing_in_target + detail.extra_in_target
    + detail.duplicate_source_keys + detail.duplicate_target_keys;
}

export function summaryLine(detail: FullCompareDetail): string {
  const why = incomplete(detail);
  if (why && mismatchTotal(detail) === 0) return `Incomplete: ${why.reason}`;
  const duplicates = detail.duplicate_source_keys + detail.duplicate_target_keys;
  const parts = [`${detail.changed.toLocaleString("en-US")} changed`,
    `${detail.missing_in_target.toLocaleString("en-US")} missing`,
    `${detail.extra_in_target.toLocaleString("en-US")} extra`];
  if (duplicates) parts.push(`${duplicates.toLocaleString("en-US")} duplicate`);
  const text = `${parts.join(" · ")} of ${compact(detail.source_rows)} rows`;
  return why ? `${text} (incomplete: ${why.reason})` : text;
}

const count = (value: number) => value.toLocaleString("en-US");
const plural = (value: number, one: string, many: string) => `${count(value)} ${value === 1 ? one : many}`;

/** The one plain sentence under the table name. */
export function problemSentence(detail: FullCompareDetail): string {
  const problems = mismatchTotal(detail);
  if (incomplete(detail)) {
    return problems === 0
      ? "No problems found in the rows that were checked."
      : `${plural(problems, "problem", "problems")} found in the rows that were checked.`;
  }
  return problems === 0
    ? `All ${count(detail.source_rows)} rows match.`
    : `${plural(problems, "problem", "problems")} found in ${plural(detail.source_rows, "row", "rows")}.`;
}

export interface SummaryStat {
  label: string;
  value: number;
  tone: "ok" | "bad" | "neutral";
}

/** The summary strip with plain labels; a zero is hidden unless it is the match count. */
export function summaryStats(detail: FullCompareDetail): SummaryStat[] {
  const all: SummaryStat[] = [
    { label: "rows in source", value: detail.source_rows, tone: "neutral" },
    { label: "rows in target", value: detail.target_rows, tone: "neutral" },
    { label: "match", value: detail.matched, tone: "ok" },
    { label: "different", value: detail.changed, tone: "bad" },
    { label: "missing in target", value: detail.missing_in_target, tone: "bad" },
    { label: "only in target", value: detail.extra_in_target, tone: "bad" },
    { label: "duplicate keys", value: detail.duplicate_source_keys + detail.duplicate_target_keys, tone: "bad" },
  ];
  return all.filter((stat) => stat.value > 0 || stat.label === "match");
}

export interface MatchSummary {
  matchPercent: number;
  attentionPercent: number;
  left: string;
  right: string;
}

/** The bar under the summary strip: the share of source rows that match. */
export function matchSummary(detail: FullCompareDetail): MatchSummary | null {
  if (detail.source_rows <= 0) return null;
  const matched = Math.min(detail.matched, detail.source_rows);
  const attention = detail.source_rows - matched;
  const exact = (matched / detail.source_rows) * 100;
  // Never round a table with problems up to 100%.
  const shown = attention > 0 ? Math.floor(exact * 100) / 100 : exact;
  const digits = shown >= 99 && shown < 100 ? 2 : 1;
  return {
    matchPercent: exact,
    attentionPercent: 100 - exact,
    left: `${shown.toFixed(digits)}% of source rows match`,
    right: `${count(attention)} of ${count(detail.source_rows)} source rows need attention`,
  };
}

export const PAGE_SIZES = [25, 50, 100, 200];
export const DEFAULT_PAGE_SIZE = 50;

export type ProblemFilter = "all" | "changed" | "missing_in_target" | "extra_in_target";
type ProblemKind = FullCompareProblem["problem"];

const PROBLEM_LABEL: Record<ProblemKind, string> = {
  changed: "Different values",
  missing_in_target: "Missing in target",
  extra_in_target: "Only in target",
  duplicate_key: "Duplicate key",
};

const PROBLEM_ORDER: ProblemKind[] = ["changed", "missing_in_target", "extra_in_target", "duplicate_key"];

/** One key value as text; a NULL key part is shown as NULL. */
function keyText(part: unknown): string {
  return part === null || part === undefined ? "NULL" : typeof part === "string" ? part : String(part);
}

/** The headers of the key columns, one per column of the table's key. */
export function keyHeaders(detail: FullCompareDetail): string[] {
  return detail.key_columns.length ? detail.key_columns : ["Key"];
}

/** Says which key identifies the rows: the primary key, or the unique key used instead. */
export function keyNote(detail: FullCompareDetail): string | null {
  if (!detail.key_columns.length) return null;
  const kind = detail.key_kind === "primary_key" ? "primary key" : detail.key_kind === "unique" ? "unique key" : "key";
  return `Each row is identified by the table's ${kind}: ${detail.key_columns.join(", ")}`;
}

export interface ProblemRowView {
  problem: ProblemKind;
  label: string;
  keys: string[];
  columns: string[];
  // Of the columns, those that became NULL on one side only: column -> which side.
  nullChanges: Record<string, "null_in_target" | "null_in_source">;
}

const NULL_CHANGE_LABEL = { null_in_target: "NULL in target", null_in_source: "NULL in source" } as const;

/** A differing column's name, with the side that became NULL when it did. */
export function columnLabel(row: ProblemRowView, name: string): string {
  const change = row.nullChanges[name];
  return change ? `${name} (${NULL_CHANGE_LABEL[change]})` : name;
}

/** The listed problem rows: changed first, then missing, only in target, duplicate (key order kept). */
export function problemRows(detail: FullCompareDetail): ProblemRowView[] {
  const rank = (row: FullCompareProblem) => PROBLEM_ORDER.indexOf(row.problem);
  return (detail.problem_rows ?? [])
    .map((row, index) => ({ row, index }))
    .sort((a, b) => rank(a.row) - rank(b.row) || a.index - b.index)
    .map(({ row }) => ({
      problem: row.problem,
      label: PROBLEM_LABEL[row.problem],
      keys: row.key.map(keyText),
      columns: [...row.columns],
      nullChanges: { ...(row.null_changes ?? {}) },
    }));
}

export interface ProblemTab {
  id: ProblemFilter;
  label: string;
  count: number;
}

/** The real number of problems of each kind, not only the listed ones. */
export function problemTabs(detail: FullCompareDetail): ProblemTab[] {
  return [
    { id: "all", label: "All", count: mismatchTotal(detail) },
    { id: "changed", label: "Different", count: detail.changed },
    { id: "missing_in_target", label: "Missing", count: detail.missing_in_target },
    { id: "extra_in_target", label: "Only in target", count: detail.extra_in_target },
  ];
}

export interface ProblemQuery {
  tab: ProblemFilter;
  column: string;
  search: string;
}

export const NO_QUERY: ProblemQuery = { tab: "all", column: "", search: "" };

export function isFiltered(query: ProblemQuery): boolean {
  return query.tab !== "all" || query.column !== "" || query.search.trim() !== "";
}

/** The rows of one tab, optionally only those that differ in a column or whose key contains the text. */
export function filterProblems(rows: ProblemRowView[], query: ProblemQuery): ProblemRowView[] {
  const text = query.search.trim().toLowerCase();
  return rows.filter((row) =>
    (query.tab === "all" || row.problem === query.tab)
    && (!query.column || row.columns.includes(query.column))
    && (!text || row.keys.join(" ").toLowerCase().includes(text)));
}

/** The column names that appear in the listed rows, for the column filter. */
export function differingColumnNames(rows: ProblemRowView[]): string[] {
  return Array.from(new Set(rows.flatMap((row) => row.columns))).sort((a, b) => a.localeCompare(b));
}

export interface ProblemSort {
  by: number | "problem";
  dir: 1 | -1;
}

/** A first click sorts ascending, a second click on the same header descending. */
export function nextSort(current: ProblemSort | null, by: number | "problem"): ProblemSort {
  return current?.by === by ? { by, dir: current.dir === 1 ? -1 : 1 } : { by, dir: 1 };
}

function compareKeyText(a: string, b: string): number {
  const x = Number(a);
  const y = Number(b);
  return a.trim() !== "" && b.trim() !== "" && !Number.isNaN(x) && !Number.isNaN(y) ? x - y : a.localeCompare(b);
}

/** Without a sort the rows keep their order: changed, missing, only in target, duplicate. */
export function sortProblems(rows: ProblemRowView[], sort: ProblemSort | null): ProblemRowView[] {
  if (!sort) return rows;
  const by = sort.by;
  return rows
    .map((row, index) => ({ row, index }))
    .sort((a, b) => {
      const order = by === "problem"
        ? PROBLEM_ORDER.indexOf(a.row.problem) - PROBLEM_ORDER.indexOf(b.row.problem)
        : compareKeyText(a.row.keys[by] ?? "", b.row.keys[by] ?? "");
      return order * sort.dir || a.index - b.index;
    })
    .map(({ row }) => row);
}

export interface ProblemPage {
  rows: ProblemRowView[];
  page: number;
  pages: number;
  offset: number;
}

/** One page of rows; an out-of-range page is clamped. */
export function pageOf(rows: ProblemRowView[], page: number, size = DEFAULT_PAGE_SIZE): ProblemPage {
  const pages = Math.max(1, Math.ceil(rows.length / size));
  const current = Math.min(Math.max(page, 0), pages - 1);
  const offset = current * size;
  return { rows: rows.slice(offset, offset + size), page: current, pages, offset };
}

/** `Showing 1–50 of 157 (filtered)`. */
export function showingLine(page: ProblemPage, total: number, filtered: boolean): string {
  if (total === 0) return "Showing 0";
  const range = `Showing ${count(page.offset + 1)}–${count(page.offset + page.rows.length)} of ${count(total)}`;
  return filtered ? `${range} (filtered)` : range;
}

/** Said when the list holds fewer rows of the chosen tab than there are problems of that kind. */
export function limitNote(detail: FullCompareDetail, tab: ProblemFilter): string | null {
  const listed = problemRows(detail).filter((row) => tab === "all" || row.problem === tab).length;
  const total = problemTabs(detail).find((entry) => entry.id === tab)?.count ?? listed;
  if (listed === 0 || listed >= total) return null;
  return `The list shows the first ${count(listed)} of ${count(total)} problems. Download the full list to see all of them.`;
}

/** A plain warning only when the comparison did not finish. */
export function stoppedEarlyBanner(detail: FullCompareDetail): string | null {
  return incomplete(detail) ? "This check stopped early, so these results are incomplete." : null;
}

/** Only when columns were left out of the comparison. */
export function omittedColumnsLine(detail: FullCompareDetail): string | null {
  if (!detail.omitted_columns.length) return null;
  return `Some columns were not compared: ${detail.omitted_columns
    .map((c) => (c.reason ? `${c.name} (${c.reason})` : c.name)).join("; ")}`;
}

/** What to do next, in the order that matters most. */
export function nextActions(detail: FullCompareDetail, status: string): string[] {
  const out: string[] = [];
  const why = incomplete(detail);
  if (why?.kind === "cancelled") out.push("The run was cancelled: resume it to compare the remaining rows.");
  else if (why?.kind === "partition_failed") out.push("A partition failed: rerun, or resume to redo only the failed ranges.");
  else if (why?.kind === "order_violation") out.push("The two databases order the key differently: check the collation (PostgreSQL) or NLS settings (Oracle).");
  else if (why?.kind === "row_cap") out.push("The row limit stopped the comparison: raise it, or run without a limit.");
  else if (why) out.push("Investigate the failure and rerun.");
  if (detail.missing_in_target || detail.extra_in_target) out.push("Rows differ in presence: check the load, filters and deletes that ran on either side.");
  if (detail.changed) out.push("Changed rows: inspect the listed columns' types and normalisation, then compare them in a sample key.");
  if (detail.duplicate_source_keys || detail.duplicate_target_keys) out.push("Duplicate keys: check the primary/unique constraint on the target.");
  if (status === "NOT_SUPPORTED") out.push("No usable key: add a primary or unique key, or use the checksum check.");
  if (!out.length) out.push(status === "WARNING"
    ? "Review the notes: the comparison passed with caveats."
    : "No corrective action indicated by this check.");
  return out;
}

export function mismatchUrl(runId: string, table: string): string {
  return `/api/runs/${encodeURIComponent(runId)}/mismatches/${encodeURIComponent(table)}`;
}

/** The download is offered only when keys were written, and a run id is known. */
export function canDownloadMismatches(detail: FullCompareDetail, runId?: string | null): boolean {
  return Boolean(runId) && detail.keys_written > 0 && detail.mismatch_files.length > 0;
}
