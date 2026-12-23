// Run logic of the Run validation page. Pure (no React, no imports besides types) so it is
// unit-tested with `node --test`.
//
// The full data comparison (every row, matched by primary key) is one of the checks of a run. Alone
// it is sent as the full-data mode (mode="full_data", no selected checks, the default profile);
// together with other checks it is sent as a standard run with include_row_comparison. Runs
// without it send exactly what they always did.

import type { ValidationCheck, ValidationProfileName } from "../../api/types";

export type RunMode = "standard" | "full_data";

export interface WorkerSettings {
  maxParallelTables: number;
  maxParallelPartitions: number;
  maxTotalWorkers: number;
  // 0 = compare every row.
  maxRowsPerTable: number;
}

export const DEFAULT_WORKER_SETTINGS: WorkerSettings = {
  maxParallelTables: 1,
  maxParallelPartitions: 6,
  maxTotalWorkers: 6,
  maxRowsPerTable: 0,
};

export interface FullCompareOverrides {
  max_rows_per_table: number;
  parallel: {
    max_parallel_tables: number;
    max_parallel_partitions: number;
    max_total_workers: number;
  };
  // Tables the user agreed to compare although the key has no index (SCHEMA.TABLE).
  allow_unindexed_tables?: string[];
}

export interface RunFields {
  mode?: RunMode;
  profile: ValidationProfileName;
  selected_checks?: ValidationCheck[];
  include_row_comparison?: boolean;
  full_compare?: FullCompareOverrides;
}

function wholeNumber(value: unknown, fallback: number, minimum: number): number {
  const number = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(minimum, Math.floor(number));
}

// The server rejects partitions-per-table above the global cap, and (single_pair, the default
// strategy) tables-at-the-same-time above it too, since each table in progress holds one pair.
export function clampWorkerSettings(input: Partial<WorkerSettings>): WorkerSettings {
  const total = wholeNumber(input.maxTotalWorkers, DEFAULT_WORKER_SETTINGS.maxTotalWorkers, 1);
  const partitions = Math.min(
    wholeNumber(input.maxParallelPartitions, DEFAULT_WORKER_SETTINGS.maxParallelPartitions, 1),
    total,
  );
  return {
    maxParallelTables: Math.min(
      wholeNumber(input.maxParallelTables, DEFAULT_WORKER_SETTINGS.maxParallelTables, 1), total),
    maxParallelPartitions: partitions,
    maxTotalWorkers: total,
    maxRowsPerTable: wholeNumber(input.maxRowsPerTable, DEFAULT_WORKER_SETTINGS.maxRowsPerTable, 0),
  };
}

export function fullCompareOverrides(settings: WorkerSettings, allowUnindexed: string[] = []): FullCompareOverrides {
  const clean = clampWorkerSettings(settings);
  return {
    max_rows_per_table: clean.maxRowsPerTable,
    parallel: {
      max_parallel_tables: clean.maxParallelTables,
      max_parallel_partitions: clean.maxParallelPartitions,
      max_total_workers: clean.maxTotalWorkers,
    },
    ...(allowUnindexed.length > 0 ? { allow_unindexed_tables: [...allowUnindexed] } : {}),
  };
}

// What the full data comparison adds to a validation (or estimate) request.
export function runFields(
  rowComparison: boolean,
  profile: ValidationProfileName,
  selectedChecks: ValidationCheck[],
  workers: WorkerSettings = DEFAULT_WORKER_SETTINGS,
  allowUnindexed: string[] = [],
): RunFields {
  if (rowComparison && selectedChecks.length === 0) {
    return { mode: "full_data", profile: "standard", full_compare: fullCompareOverrides(workers, allowUnindexed) };
  }
  if (rowComparison) {
    return { profile, selected_checks: selectedChecks, include_row_comparison: true, full_compare: fullCompareOverrides(workers, allowUnindexed) };
  }
  return { profile, selected_checks: selectedChecks };
}

// The full data comparison is built and tested for an Oracle source and a PostgreSQL target only;
// the other checks also cover MySQL.
export function fullDataPairSupported(sourceType?: string | null, targetType?: string | null): boolean {
  return !sourceType || !targetType || (sourceType === "oracle" && targetType === "azure_postgresql");
}

export const FULL_DATA_PAIR_REASON = "Not available for this pair: the full data comparison supports an Oracle source and a PostgreSQL target only.";

export function fullDataPairNotice(
  sourceName: string, targetName: string, chosen: boolean,
): { title: string; text: string } {
  const pair = `Your source is ${sourceName} and your target is ${targetName}. The full data comparison works for an Oracle source and a PostgreSQL target only.`;
  return chosen
    ? { title: "The full data comparison can't run with this pair", text: `${pair} The run is blocked. Untick it (the other checks support Oracle, PostgreSQL and MySQL), or change the connections.` }
    : { title: "The full data comparison supports Oracle → PostgreSQL only", text: `${pair} It is switched off for this pair; the other checks support Oracle, PostgreSQL and MySQL.` };
}

export const RESUME_LABEL = "Resume interrupted run";

const RESUMABLE_STATES = ["failed", "interrupted", "cancelled"];

// A run that compared every row can be continued; the form still holds the passwords.
export function canResumeRun(input: {
  fullData: boolean;
  runId: string | null;
  running: boolean;
  runState: string | null;
}): boolean {
  return input.fullData && Boolean(input.runId) && !input.running
    && input.runState !== null && RESUMABLE_STATES.includes(input.runState);
}

// The run needs at least one check; the full data comparison counts as one.
export function selectionIsValid(rowComparison: boolean, selectedCount: number): boolean {
  return rowComparison || selectedCount > 0;
}

export function selectionSummary(rowComparison: boolean, selectedCount: number): string {
  if (!rowComparison) return `${selectedCount} checks selected`;
  return selectedCount > 0 ? `${selectedCount} checks selected + full data comparison` : "Full data comparison";
}

export function reviewSummary(rowComparison: boolean, profile: string, selectedCount: number): string {
  if (!rowComparison) return `${profile} / ${selectedCount} checks`;
  return selectedCount > 0 ? `${profile} / ${selectedCount} checks + full data comparison` : "full data comparison";
}

export interface StoredValidation {
  mode?: string | null;
  include_row_comparison?: boolean | null;
  profile?: ValidationProfileName;
  selected_checks?: ValidationCheck[] | null;
  full_compare?: Partial<{
    max_rows_per_table: number;
    parallel: Partial<{
      max_parallel_tables: number;
      max_parallel_partitions: number;
      max_total_workers: number;
    }>;
    allow_unindexed_tables: string[];
  }> | null;
}

// Runs saved before the mode existed have none and read back as standard.
export function isFullDataRun(validation?: StoredValidation | null): boolean {
  return validation?.mode === "full_data";
}

// Whether the stored run compared every row, alone or together with other checks.
export function comparedEveryRow(validation?: StoredValidation | null): boolean {
  return isFullDataRun(validation) || validation?.include_row_comparison === true;
}

// A re-run of a stored run carries its checks, its row comparison and its worker settings across.
export function rerunFields(validation: StoredValidation): RunFields {
  if (comparedEveryRow(validation)) {
    const workers = workerSettingsOf(validation);
    const checks = isFullDataRun(validation) ? [] : validation.selected_checks ?? [];
    return runFields(true, validation.profile ?? "standard", checks, workers, allowUnindexedOf(validation));
  }
  return {
    mode: "standard",
    profile: validation.profile ?? "standard",
    selected_checks: validation.selected_checks ?? undefined,
  };
}

export function allowUnindexedOf(validation: StoredValidation): string[] {
  const stored = validation.full_compare?.allow_unindexed_tables;
  return Array.isArray(stored) ? stored.filter(name => typeof name === "string") : [];
}

export function workerSettingsOf(validation: StoredValidation): WorkerSettings {
  const stored = validation.full_compare;
  return clampWorkerSettings({
    maxRowsPerTable: stored?.max_rows_per_table,
    maxParallelTables: stored?.parallel?.max_parallel_tables,
    maxParallelPartitions: stored?.parallel?.max_parallel_partitions,
    maxTotalWorkers: stored?.parallel?.max_total_workers,
  });
}
