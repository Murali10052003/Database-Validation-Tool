// Pure helpers of the Reports list page (no React, no imports), unit-tested with `node --test`.

export interface ReportRow {
  migration_id: string;
  migration_name: string;
  overall_status: string;
  // Reports from older servers have no mode and count as standard.
  mode?: string;
  total: number;
  passed: number;
  failed: number;
  warning: number;
}

export type ReportFilter = "all" | "FAIL" | "WARNING" | "PASS";

export const REPORT_PAGE_SIZE = 25;

/** What a report's run covered: the row comparison alone, or the checks of a profile. */
export function reportScope(report: Pick<ReportRow, "mode">, profileLabel: string): string {
  return report.mode === "full_data" ? "Row comparison only" : profileLabel;
}

/** FAIL and ERROR are listed together as failures; anything not pass or warning counts as other. */
function bucket(status: string): ReportFilter | "other" {
  const value = status.toUpperCase();
  if (value === "FAIL" || value === "ERROR") return "FAIL";
  if (value === "WARNING") return "WARNING";
  if (value === "PASS") return "PASS";
  return "other";
}

export interface ReportCounts {
  all: number;
  FAIL: number;
  WARNING: number;
  PASS: number;
}

export function reportCounts(reports: ReportRow[]): ReportCounts {
  const counts: ReportCounts = { all: reports.length, FAIL: 0, WARNING: 0, PASS: 0 };
  for (const report of reports) {
    const key = bucket(report.overall_status);
    if (key !== "other" && key !== "all") counts[key] += 1;
  }
  return counts;
}

/** Reports of one status whose name or id contains the text (newest-first order is kept). */
export function filterReports<T extends ReportRow>(reports: T[], filter: ReportFilter, query: string): T[] {
  const text = query.trim().toLowerCase();
  return reports.filter((report) =>
    (filter === "all" || bucket(report.overall_status) === filter)
    && (!text || report.migration_name.toLowerCase().includes(text) || report.migration_id.toLowerCase().includes(text)));
}

/** The share of checks that passed, 0 when nothing ran. */
export function passPercent(report: Pick<ReportRow, "passed" | "total">): number {
  return report.total ? Math.floor((report.passed / report.total) * 100) : 0;
}

export interface ReportPage<T> {
  rows: T[];
  page: number;
  pages: number;
  offset: number;
}

/** One page of rows; an out-of-range page is clamped. */
export function pageOfReports<T>(rows: T[], page: number, size = REPORT_PAGE_SIZE): ReportPage<T> {
  const pages = Math.max(1, Math.ceil(rows.length / size));
  const current = Math.min(Math.max(page, 0), pages - 1);
  const offset = current * size;
  return { rows: rows.slice(offset, offset + size), page: current, pages, offset };
}
