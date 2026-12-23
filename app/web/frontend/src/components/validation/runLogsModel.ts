// Pure view helpers of the Run logs page (no React, no imports), unit-tested with `node --test`.
// They only format what the backend reported: they never decide a validation status.

export type Tone = "pass" | "fail" | "warning" | "info" | "neutral";

export interface StatusView {
  label: string;
  tone: Tone;
}

const titleCase = (text: string) => text.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());

/** The tone of a check status (PASS, FAIL ...). */
export function statusTone(status: string): Tone {
  switch (status.toUpperCase()) {
    case "PASS": return "pass";
    case "FAIL": case "ERROR": return "fail";
    case "WARNING": return "warning";
    default: return "neutral";
  }
}

export function statusLabel(status: string): string {
  return status.toUpperCase() === "NOT_SUPPORTED" ? "Not supported" : titleCase(status.toLowerCase());
}

/** One status for a run: its validation outcome once finished, else how the execution stands. */
export function runStatus(run: { state: string; outcome: string | null }): StatusView {
  const state = run.state.toLowerCase();
  if (state === "completed") {
    return run.outcome ? { label: statusLabel(run.outcome), tone: statusTone(run.outcome) }
      : { label: "Completed", tone: "neutral" };
  }
  if (state === "running" || state === "queued" || state === "pending") return { label: titleCase(state), tone: "info" };
  if (state === "failed" || state === "error") return { label: "Error", tone: "fail" };
  if (state === "interrupted" || state === "cancelled") return { label: titleCase(state), tone: "warning" };
  return { label: titleCase(state), tone: "neutral" };
}

export function levelTone(level: string): Tone {
  const value = level.toLowerCase();
  return value === "error" ? "fail" : value === "warning" ? "warning" : value === "info" ? "info" : "neutral";
}

/** `19s`, `2m 5s`, `1h 3m`; a dash while the run has no end. */
export function durationText(started: string, finished: string | null): string {
  if (!finished) return "—";
  const seconds = Math.round((Date.parse(finished) - Date.parse(started)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/** `9 Dec 2026, 10:57 PM` in the viewer's time zone. */
export function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso
    : date.toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" });
}

const STATUS_ORDER = ["FAIL", "ERROR", "WARNING", "PASS", "SKIPPED", "NOT_SUPPORTED"];

export interface StatusCount {
  status: string;
  label: string;
  count: number;
  tone: Tone;
}

/** The per-status counts, worst first. */
export function statusCounts(counts: Record<string, number>): StatusCount[] {
  const rank = (status: string) => {
    const index = STATUS_ORDER.indexOf(status.toUpperCase());
    return index < 0 ? STATUS_ORDER.length : index;
  };
  return Object.entries(counts)
    .filter(([, count]) => count > 0)
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([status, count]) => ({ status, label: statusLabel(status), count, tone: statusTone(status) }));
}

const STAGE_NAMES: Record<string, string> = { full_data_compare: "Row-level data comparison" };

export function stageLabel(stage: string): string {
  return STAGE_NAMES[stage] ?? titleCase(stage);
}

/** `1–50 of 120`, or `0` when there is nothing. */
export function rangeText(offset: number, shown: number, total: number): string {
  return total && shown ? `${offset + 1}–${offset + shown} of ${total}` : "0";
}
