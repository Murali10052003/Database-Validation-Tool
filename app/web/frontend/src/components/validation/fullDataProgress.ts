// Display logic for the full data estimate and live progress. Pure (types only), unit-tested
// with `node --test`. Counts and names only: there are no row values to show.

export interface EstimateTableView {
  table: string;
  est_rows: number | null;
  key_columns: string[];
  workers: number;
  partitions: number;
  fallback_reason: string | null;
  comparable: boolean;
  eta_s: number | null;
  eta_low_s: number | null;
  eta_high_s: number | null;
}

export interface EstimateTotalsView {
  eta_s: number;
  eta_low_s: number;
  eta_high_s: number;
  throughput_source: "measured" | "calibration" | "default";
  rows_per_sec: number;
}

export interface EstimateWarningView {
  table?: string | null;
  code: string;
  message: string;
}

export interface TableProgressView {
  table: string;
  state: "pending" | "running" | "completed" | "failed" | "skipped" | "cancelled";
  rows_done: number;
  est_rows: number | null;
  rows_per_sec: number | null;
  eta_seconds: number | null;
  partitions_done: number;
  partitions_total: number;
  mismatches: number;
}

// How often the run dialog asks the server for the per-table snapshot.
export const PROGRESS_POLL_MS = 2000;

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes) return `${minutes}m ${String(secs).padStart(2, "0")}s`;
  return `${secs}s`;
}

export function formatRange(low: number | null | undefined, high: number | null | undefined): string {
  if (low == null || high == null) return "—";
  const from = formatDuration(low);
  const to = formatDuration(high);
  return from === to ? from : `${from} – ${to}`;
}

export function formatCount(value: number | null | undefined): string {
  return value == null ? "—" : Math.round(value).toLocaleString("en-US");
}

export function formatRate(rowsPerSec: number | null | undefined): string {
  return rowsPerSec == null || rowsPerSec <= 0 ? "—" : `${Math.round(rowsPerSec).toLocaleString("en-US")} rows/s`;
}

export function throughputLabel(source: EstimateTotalsView["throughput_source"]): string {
  switch (source) {
    case "measured": return "Measured speed of an earlier run";
    case "calibration": return "Calibration (a short test read of the largest table)";
    default: return "Default guess (no measurement yet)";
  }
}

export interface EstimateRow {
  table: string;
  rows: string;
  key: string;
  range: string;
  // Key index health of the table: nothing extra is shown for "ok".
  keyLevel: KeyLevel;
  keyTip: string;
  // Row count behind the "Allow anyway" text; null when unknown.
  rowCount: number | null;
}

export type KeyLevel = "ok" | "warning" | "blocked";

export const UNINDEXED_WARNING_CODE = "unindexed_key";
export const UNINDEXED_BLOCKED_CODE = "unindexed_key_blocked";

export const ALLOW_ANYWAY_LABEL = "Allow anyway";

export function keyLevelIcon(level: KeyLevel): string {
  return level === "blocked" ? "⛔" : level === "warning" ? "⚠️" : "";
}

// What the checkbox explains.
export function allowAnywayHelp(): string {
  return "No index on the primary key, so it will take longer than usual.";
}

// One display row per table; the biggest tables first (they dominate the total). The warnings
// of the estimate mark tables whose key has no usable index.
export function estimateRows(tables: EstimateTableView[], warnings: EstimateWarningView[] = []): EstimateRow[] {
  const byTable = new Map<string, EstimateWarningView>();
  for (const warning of warnings) {
    if (warning.table && (warning.code === UNINDEXED_WARNING_CODE || warning.code === UNINDEXED_BLOCKED_CODE)
        && byTable.get(warning.table)?.code !== UNINDEXED_BLOCKED_CODE) {
      byTable.set(warning.table, warning);
    }
  }
  return [...tables]
    .sort((a, b) => (b.est_rows ?? -1) - (a.est_rows ?? -1) || a.table.localeCompare(b.table))
    .map(item => {
      const warning = byTable.get(item.table);
      const keyLevel: KeyLevel = !warning ? "ok" : warning.code === UNINDEXED_BLOCKED_CODE ? "blocked" : "warning";
      return {
        table: item.table,
        rows: formatCount(item.est_rows),
        key: item.key_columns.join(", ") || "—",
        range: item.comparable ? formatRange(item.eta_low_s, item.eta_high_s) : "not compared",
        keyLevel,
        keyTip: warning?.message ?? "",
        rowCount: item.est_rows,
      };
    });
}

export function totalsLine(totals: EstimateTotalsView): string {
  return `${formatRange(totals.eta_low_s, totals.eta_high_s)} at ${formatRate(totals.rows_per_sec)}`;
}

export interface EstimateCheckView {
  check: string;
  label: string;
  covers: string;
  eta_s: number;
  eta_low_s: number;
  eta_high_s: number;
}

export interface EstimateCheckRow {
  check: string;
  label: string;
  covers: string;
  range: string;
}

// One line per selected check, in run order, as the server sent them.
export function estimateCheckRows(checks: EstimateCheckView[]): EstimateCheckRow[] {
  return checks.map(item => ({
    check: item.check, label: item.label, covers: item.covers,
    range: formatRange(item.eta_low_s, item.eta_high_s),
  }));
}

// The total of every selected check, as a range.
export function grandTotalLine(response: { total_eta_low_s: number; total_eta_high_s: number }): string {
  return formatRange(response.total_eta_low_s, response.total_eta_high_s);
}

// -- keys without an index ------------------------------------------------------------------

export interface KeyCheckTableView {
  table: string;
  est_rows: number | null;
  level: KeyLevel;
  reason?: string | null;
  unindexed_in: string[];
}

// Tables the user has to look at before a run: only the blocked ones (large or of unknown size
// and without an index). A small table without an index just runs a bit longer.
export function keyProblems(tables: KeyCheckTableView[]): KeyCheckTableView[] {
  return tables
    .filter(item => item.level === "blocked")
    .sort((a, b) => (b.est_rows ?? -1) - (a.est_rows ?? -1) || a.table.localeCompare(b.table));
}

// The pre-run dialog appears only when something needs attention.
export function needsKeyDialog(tables: KeyCheckTableView[]): boolean {
  return keyProblems(tables).length > 0;
}

export function sideWithoutIndex(item: KeyCheckTableView): string {
  return item.unindexed_in.length > 0 ? `No index in ${item.unindexed_in.join(" and ")}` : "No index";
}

export function toggleAllowed(allowed: string[], table: string, on: boolean): string[] {
  const rest = allowed.filter(name => name.toLowerCase() !== table.toLowerCase());
  return on ? [...rest, table] : rest;
}

export function isAllowed(allowed: string[], table: string): boolean {
  return allowed.some(name => name.toLowerCase() === table.toLowerCase());
}

// -- live progress ---------------------------------------------------------------------

// Percent done of one table, or null when its size is unknown. A running table never shows
// 100%: its estimate is approximate, so only "completed" is final.
export function tablePercent(table: TableProgressView): number | null {
  if (table.state === "completed") return 100;
  if (!table.est_rows || table.est_rows <= 0) return null;
  return Math.min(99.9, Math.max(0, (table.rows_done / table.est_rows) * 100));
}

export interface OverallProgress {
  tablesTotal: number;
  // Tables that are over: completed, failed or skipped.
  tablesDone: number;
  tablesFailed: number;
  tablesSkipped: number;
  tablesCancelled: number;
  rowsDone: number;
  estRows: number | null;
  percent: number | null;
  rowsPerSec: number | null;
  etaSeconds: number | null;
  mismatches: number;
}

const OVER_STATES: TableProgressView["state"][] = ["completed", "failed", "skipped"];

export function isTableOver(table: TableProgressView): boolean {
  return OVER_STATES.includes(table.state);
}

// Overall figures over every table of the run, queued ones included. The percent counts a
// finished table as 1, a queued one as 0 and a running one by its own share, so it moves
// smoothly. The ETA is known only once every table has started and has a size.
export function overallProgress(tables: TableProgressView[]): OverallProgress {
  let rowsDone = 0;
  let estimated = 0;
  let allSized = tables.length > 0;
  let remaining = 0;
  let rate = 0;
  let mismatches = 0;
  let tablesDone = 0;
  let tablesFailed = 0;
  let tablesSkipped = 0;
  let tablesCancelled = 0;
  let share = 0;
  for (const table of tables) {
    rowsDone += table.rows_done;
    mismatches += table.mismatches;
    const over = isTableOver(table);
    if (over) tablesDone += 1;
    if (table.state === "failed") tablesFailed += 1;
    if (table.state === "skipped") tablesSkipped += 1;
    if (table.state === "cancelled") tablesCancelled += 1;
    if (!over && !((table.est_rows ?? 0) > 0)) allSized = false;
    estimated += over ? Math.max(table.est_rows ?? 0, table.rows_done) : (table.est_rows ?? 0);
    share += over ? 1 : (table.state === "running" ? (tablePercent(table) ?? 0) / 100 : 0);
    if (table.state === "running") {
      remaining += Math.max((table.est_rows ?? 0) - table.rows_done, 0);
      rate += table.rows_per_sec ?? 0;
    }
  }
  const finished = tables.length > 0 && tablesDone === tables.length;
  return {
    tablesTotal: tables.length,
    tablesDone,
    tablesFailed,
    tablesSkipped,
    tablesCancelled,
    rowsDone,
    estRows: allSized ? estimated : null,
    percent: tables.length === 0 ? null : finished ? 100 : Math.min(99.9, (share / tables.length) * 100),
    rowsPerSec: rate > 0 ? rate : null,
    etaSeconds: rate > 0 && allSized ? remaining / rate : null,
    mismatches,
  };
}

// "3 of 12 tables completed", with the failed and skipped ones named.
export function completedLine(overall: OverallProgress): string {
  const extra = [
    overall.tablesFailed ? `${overall.tablesFailed} failed` : "",
    overall.tablesSkipped ? `${overall.tablesSkipped} skipped` : "",
    overall.tablesCancelled ? `${overall.tablesCancelled} cancelled` : "",
  ].filter(Boolean).join(", ");
  return `${overall.tablesDone} of ${overall.tablesTotal} tables completed${extra ? ` (${extra})` : ""}`;
}

export function tableStateLabel(state: TableProgressView["state"]): string {
  switch (state) {
    case "completed": return "Done";
    case "failed": return "Failed";
    case "skipped": return "Skipped";
    case "cancelled": return "Cancelled";
    case "pending": return "Queued";
    default: return "Running";
  }
}

// Running tables first, then queued, failed, skipped and finished ones; each group by name.
export function sortProgress(tables: TableProgressView[]): TableProgressView[] {
  const rank = (state: TableProgressView["state"]) => (
    state === "running" ? 0 : state === "failed" ? 1 : state === "pending" ? 2 : state === "skipped" || state === "cancelled" ? 3 : 4);
  return [...tables].sort((a, b) => rank(a.state) - rank(b.state) || a.table.localeCompare(b.table));
}
export function partitionsLabel(table: TableProgressView): string {
  return table.partitions_total > 1 ? `${table.partitions_done}/${table.partitions_total} ranges` : "1 range";
}

// Only a full data run has per-table progress, and only while it runs.
export function shouldPollProgress(fullData: boolean, running: boolean): boolean {
  return fullData && running;
}
