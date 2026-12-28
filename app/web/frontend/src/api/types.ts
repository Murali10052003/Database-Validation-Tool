// Types mirroring the FastAPI schemas in app/schemas/api.py and app/reporting.

export type DatabaseType =
  | "oracle"
  | "mysql"
  | "sqlserver"
  | "azure_postgresql"
  | "azure_sql"
  | "azure_mysql";

export type DeploymentPlatform = "self_managed" | "azure" | "unknown";
export type AuthMethod = "password" | "entra";
export type ValidationProfileName = "quick" | "standard" | "full" | "custom";
export type ValidationCheck = "schema" | "constraints" | "indexes" | "sequences" | "views" | "routines" | "triggers" | "partitions" | "row_count" | "aggregate" | "referential_integrity" | "checksum";

export type ValidationStatus =
  | "PASS"
  | "FAIL"
  | "WARNING"
  | "SKIPPED"
  | "NOT_SUPPORTED"
  | "ERROR";

export interface ConnectionInput {
  type: DatabaseType;
  platform: DeploymentPlatform;
  host: string;
  port: number | null;
  service?: string | null;
  database?: string | null;
  username: string;
  password: string;
  entra_token?: string;
  entra_token_expires_at?: number;
  auth_method: AuthMethod;
  entra_mode?: "browser" | "local";
  entra_client_id?: string;
  entra_tenant_id?: string;
  ssl: boolean;
}

export interface MappingInput {
  type_overrides?: Record<string, string>;
  schemas: Record<string, string>;
  tables: Record<string, string>;
  columns?: Record<string, string>;
  included_objects?: string[];
  excluded_objects: string[];
}

export interface FullCompareSettings {
  max_rows_per_table?: number;
  parallel?: {
    max_parallel_tables?: number;
    max_parallel_partitions?: number;
    max_total_workers?: number;
  };
  // Tables (SCHEMA.TABLE) allowed to compare although their key has no usable index.
  allow_unindexed_tables?: string[];
}

export interface MigrationRequest {
  discovery_mode?: "full" | "refresh" | "reuse";
  source_inventory_id?: string | null;
  target_inventory_id?: string | null;
  mapping_version_id?: string | null;
  selected_checks?: ValidationCheck[];
  // "full_data" is a run of the row comparison alone: no selected checks, default profile.
  mode?: "standard" | "full_data";
  // A standard run that also compares every row, as its last stage.
  include_row_comparison?: boolean;
  full_compare?: FullCompareSettings;
  name?: string;
  source: Partial<ConnectionInput>;
  target: Partial<ConnectionInput>;
  mapping?: Partial<MappingInput>;
  profile: ValidationProfileName;
  // Independent per-side discovery scope; omit to keep legacy all-schema behaviour.
  source_schemas?: string[];
  target_schemas?: string[];
}

export interface DatabaseOption {
  name: string;
  can_connect: boolean;
}

export interface DatabaseListResponse {
  databases: DatabaseOption[];
}

export interface SchemaListResponse {
  database_type: DatabaseType;
  version?: string | null;
  schemas: string[];
}

export interface ConnectionCheck {
  success: boolean;
  database_type: DatabaseType;
  version?: string | null;
  latency_ms?: number | null;
  message?: string | null;
  error?: string | null;
}

export interface TestConnectionResponse {
  source: ConnectionCheck;
  target: ConnectionCheck;
}

export interface ObjectCounts {
  database_type: DatabaseType;
  version?: string | null;
  schemas: number;
  tables: number;
  columns: number;
  indexes: number;
  constraints: number;
  sequences: number;
  views: number;
}

export interface TableMatch {
  source: string;
  target: string;
  match_type: string;
}

export interface SchemaMatch {
  source: string;
  target: string;
  match_type: string;
  matched_tables: TableMatch[];
  unmatched_source_tables: string[];
  unmatched_target_tables: string[];
}

export interface AmbiguousMatch {
  source: string;
  candidates: string[];
}

export interface PlanProgress {
  state: "running" | "cancelling" | "completed" | "failed" | "cancelled";
  percent?: number;
  stage?: string;
  message?: string;
  error?: string;
}

export interface PlanResponse {
  source_inventory_id?: string | null;
  target_inventory_id?: string | null;
  mapping_version_id?: string | null;
  saved_mapping?: MappingInput | null;
  source: ObjectCounts;
  target: ObjectCounts;
  schema_matches: SchemaMatch[];
  unmatched_source_schemas: string[];
  unmatched_target_schemas: string[];
  ambiguous_schemas: AmbiguousMatch[];
  suggested_mapping: Record<string, string>;
  // false = inventories hold schema/table names only; other metadata is collected at validation time.
  metadata_complete?: boolean;
  source_scope?: string[] | null;
  target_scope?: string[] | null;
}

export interface ValidationSummary {
  total: number;
  passed: number;
  failed: number;
  warning: number;
  skipped: number;
  not_supported: number;
  error: number;
}

export interface FullCompareOmittedColumn {
  name: string;
  reason: string;
}

export interface FullComparePartition {
  no: number;
  low?: unknown[] | null;
  high?: unknown[] | null;
  status: "pending" | "running" | "completed" | "failed" | "cancelled";
  rows: number;
  matched: number;
  mismatches: number;
  attempts: number;
  error?: string | null;
  reused?: boolean;
}

export interface FullCompareProblem {
  key: unknown[];
  problem: "changed" | "missing_in_target" | "extra_in_target" | "duplicate_key";
  columns: string[];
  // Of the differing columns, the ones that became NULL on one side only (left out when none).
  null_changes?: Record<string, "null_in_target" | "null_in_source">;
}

// Counts, key lists and column names only: the backend never sends row values.
export interface FullCompareDetail {
  key_columns: string[];
  key_kind?: string | null;
  compared_columns: string[];
  omitted_columns: FullCompareOmittedColumn[];
  encoding_version: string;
  normalisation: Record<string, unknown>;
  source_rows: number;
  target_rows: number;
  matched: number;
  missing_in_target: number;
  extra_in_target: number;
  changed: number;
  duplicate_source_keys: number;
  duplicate_target_keys: number;
  changed_column_counts: Record<string, number>;
  // Column -> rows where the target became NULL / the source was NULL (left out when none).
  null_differences?: Record<string, { null_in_target?: number; null_in_source?: number }>;
  drill_down_rows: number;
  sample_keys: Record<string, unknown[][]>;
  // Left out by the backend when there are no problems.
  problem_rows?: FullCompareProblem[];
  problem_rows_total?: number;
  keys_written: number;
  keys_truncated: boolean;
  keys_truncation_reason?: string | null;
  mismatch_files: string[];
  complete: boolean;
  rows_verified: number;
  est_rows?: number | null;
  row_cap_hit: boolean;
  order_violation: boolean;
  cancelled: boolean;
  failure?: string | null;
  notes: string[];
  workers: number;
  partitions: FullComparePartition[];
  fallback_reason?: string | null;
  snapshot_consistent: boolean;
  resumed: boolean;
  resume_count: number;
  duration_ms?: number | null;
  rows_per_sec?: number | null;
}

export interface ValidationResult {
  full_compare?: FullCompareDetail | null;
  coverage?: Record<string, unknown> | null;
  classification?: "datatype" | "column_attributes" | "execution" | null;
  validation_scope?: string | null;
  duration_scope?: string | null;
  check_id: string;
  category: string;
  object_type?: string | null;
  source_object?: string | null;
  target_object?: string | null;
  object_parent?: string | null;
  object_name?: string | null;
  object_kind?: string | null;
  object_detail?: string | null;
  status: ValidationStatus;
  severity: string;
  source_value?: unknown;
  target_value?: unknown;
  finding_summary?: string | null;
  differences: string[];
  duration_ms?: number | null;
  error?: string | null;
  message?: string | null;
}

export interface ValidationReport {
  run_id?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  coverage?: {
    mode?: "standard" | "full_data";
    discovery_mode?: string;
    source_inventory_id?: string | null;
    target_inventory_id?: string | null;
    mapping_version_id?: string | null;
    metadata_warning?: string | null;
    selected_stages: string[];
    not_selected_stages: string[];
    not_reached_stages: string[];
    reached_stages: string[];
    included_objects?: string[];
    excluded_objects: string[];
    schema_options: Record<string, boolean>;
    sample_limit?: number | null;
    checksum_limit: number;
    snapshot_consistent: boolean;
    // The user cancelled the run: the report holds only what was compared before it stopped.
    cancelled?: boolean;
    // A standard run that also compared every row (left out otherwise).
    include_row_comparison?: boolean;
  } | null;
  migration_id: string;
  migration_name: string;
  generated_at: string;
  profile: string;
  summary: ValidationSummary;
  overall_status: ValidationStatus;
  duration_ms?: number | null;
  results: ValidationResult[];
}

export interface ReportListItem {
  migration_id: string;
  migration_name: string;
  generated_at: string;
  profile: string;
  // "full_data" for a row-by-row run; reports from older servers have no mode (standard).
  mode?: "standard" | "full_data";
  overall_status: ValidationStatus;
  total: number;
  passed: number;
  failed: number;
  warning: number;
  duration_ms?: number | null;
  cancelled?: boolean;
}

export interface PartialRunReport {
  run_id: string;
  state: string;
  error: string | null;
  coverage_complete: boolean;
  stages: { stage: string; status: string; updated_at: string }[];
  counts: Record<string, number>;
  total: number;
  offset: number;
  limit: number;
  results: ValidationResult[];
}

export interface RunRecord {
  id: string;
  name: string;
  profile: string;
  started_at: string;
  finished_at: string | null;
  state: string;
  outcome: string | null;
  report_id: string | null;
}

export interface RunEvent {
  id: number;
  run_id: string;
  time: string;
  level: string;
  stage: string;
  event: string;
  details: Record<string, unknown>;
}

// -- full data validation ---------------------------------------------------------------

export interface EstimateTable {
  table: string;
  est_rows: number | null;
  stats_last_analyzed: string | null;
  key_columns: string[];
  partitionable: boolean;
  workers: number;
  partitions: number;
  fallback_reason: string | null;
  comparable: boolean;
  eta_s: number | null;
  eta_low_s: number | null;
  eta_high_s: number | null;
}

export interface KeyCheckTable {
  table: string;
  key_columns: string[];
  indexed_source: boolean;
  indexed_target: boolean;
  est_rows: number | null;
  level: "ok" | "warning" | "blocked";
  reason: string | null;
  unindexed_in: string[];
}

export interface KeyCheckResponse {
  tables: KeyCheckTable[];
}

export interface EstimateCheck {
  // structure | row_count | aggregate | checksum | referential_integrity | full_data_compare
  check: string;
  label: string;
  covers: string;
  eta_s: number;
  eta_low_s: number;
  eta_high_s: number;
}

export interface EstimateResponse {
  // The row comparison only: empty / absent when the run does not compare every row.
  tables: EstimateTable[];
  totals?: {
    eta_s: number;
    eta_low_s: number;
    eta_high_s: number;
    throughput_source: "measured" | "calibration" | "default";
    rows_per_sec: number;
  } | null;
  warnings: { table?: string | null; code: string; message: string }[];
  // Every selected check, and the total of all of them.
  checks: EstimateCheck[];
  total_eta_s: number;
  total_eta_low_s: number;
  total_eta_high_s: number;
}

export interface RunTableProgress {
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

export interface RunProgressSnapshot {
  run_id: string;
  state: string;
  source: "live" | "events" | "none";
  stage: string;
  tables: RunTableProgress[];
}
