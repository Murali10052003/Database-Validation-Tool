// Step gating, connection picking and link handling of the Run validation page. Pure (type
// imports only) so it is unit-tested with `node --test`.

export type StepId = "connections" | "discovery" | "review";
export type Side = "source" | "target";

export const STEP_ORDER: StepId[] = ["connections", "discovery", "review"];

// 1 connections not yet passing · 2 ready to discover · 3 discovering
// 4 discovered with unsaved mapping changes · 5 ready to validate
export type Stage = 1 | 2 | 3 | 4 | 5;

export interface StageInputs {
  connected: boolean;
  discovering: boolean;
  hasPlan: boolean;
  mappingDirty: boolean;
}

export function hasSourceTables(plan: { source: { tables: number } } | null): boolean {
  return !!plan && plan.source.tables > 0;
}

export function isEmptySourceDiscoveryError({ status, message }: { status: number; message: string }): boolean {
  return status === 400 && message.startsWith("No source tables were discovered.");
}

export function workflowStage({ connected, discovering, hasPlan, mappingDirty }: StageInputs): Stage {
  if (!connected) return 1;
  if (discovering) return 3;
  if (!hasPlan) return 2;
  return mappingDirty ? 4 : 5;
}

// Review & validate (and the Run validation button) unlock only once discovery has finished.
export function stepUnlocked(step: StepId, stage: Stage): boolean {
  if (step === "connections") return true;
  if (step === "discovery") return stage >= 2;
  return stage >= 4;
}

export function furthestUnlocked(requested: StepId, stage: Stage): StepId {
  const index = STEP_ORDER.indexOf(requested);
  for (let i = index; i > 0; i--) if (stepUnlocked(STEP_ORDER[i], stage)) return STEP_ORDER[i];
  return "connections";
}

export type StepTone = "done" | "progress" | "warn" | "locked" | "ready";

export function stepTone(step: StepId, stage: Stage): StepTone {
  if (step === "connections") return stage === 1 ? "progress" : "done";
  if (step === "discovery") return stage === 1 ? "locked" : stage === 4 ? "warn" : stage === 5 ? "done" : "progress";
  return stage < 4 ? "locked" : "ready";
}

export type PickDecision =
  | { action: "set" }
  | { action: "clear" }
  | { action: "reject"; reason: "same-connection" | "source-only" };

// Clicking Source/Target on a saved connection: the selected one again clears that side; the
// same connection cannot be both sides; only target-capable engines can be the target.
export function pickDecision(
  side: Side, id: string, selected: Partial<Record<Side, string | null>>, targetCapable: boolean,
): PickDecision {
  if (selected[side] === id) return { action: "clear" };
  if (selected[side === "source" ? "target" : "source"] === id) return { action: "reject", reason: "same-connection" };
  if (side === "target" && !targetCapable) return { action: "reject", reason: "source-only" };
  return { action: "set" };
}

// Which server and login a list of databases belongs to: everything that changes what the login
// can see, but not the chosen database (or the password).
export function serverKey(connection: {
  type?: string; host?: string; port?: number | null; username?: string; auth_method?: string;
  entra_mode?: string; entra_client_id?: string; entra_tenant_id?: string; ssl?: boolean;
}): string {
  return JSON.stringify([connection.type, connection.host, connection.port, connection.username,
    connection.auth_method, connection.entra_mode, connection.entra_client_id,
    connection.entra_tenant_id, connection.ssl]);
}

// The server's databases are listed and the user has not picked the one the connection uses.
export function awaitingDatabase(
  list: { server: string; picked?: string } | null,
  connection: Parameters<typeof serverKey>[0] & { database?: string | null },
): boolean {
  return list?.server === serverKey(connection) && list.picked !== connection.database;
}

// Links carry saved connection ids and the step only: never passwords, hosts or usernames.
export function linkSearch(source: string | null, target: string | null, step: StepId): string {
  const params = new URLSearchParams();
  if (source) params.set("source", source);
  if (target) params.set("target", target);
  params.set("step", step);
  return params.toString();
}

// The address this page wrote itself is remembered for the browser tab. When the page opens with
// that same address, or after a refresh or back/forward, nobody sent a link: only a link opened
// from elsewhere (another tab, a message, a bookmark of someone else's) deserves the notice.
export function isOwnAddress(search: string, lastWritten: string | null, navigation: string | null): boolean {
  if (navigation === "reload" || navigation === "back_forward") return true;
  return lastWritten !== null && search === lastWritten;
}

export interface ParsedLink {
  hasLink: boolean;
  source: string | null;
  target: string | null;
  missing: Side[];
  // A later step asked for by the link; it cannot open until connections pass again.
  lockedStep: StepId | null;
  fromConnections: boolean;
}

export function parseLink(params: URLSearchParams, knownIds: Iterable<string>): ParsedLink {
  const known = new Set(knownIds);
  const result: ParsedLink = { hasLink: false, source: null, target: null, missing: [], lockedStep: null, fromConnections: params.get("from") === "connections" };
  for (const side of ["source", "target"] as const) {
    const id = params.get(side);
    if (!id) continue;
    result.hasLink = true;
    if (known.has(id)) result[side] = id;
    else result.missing.push(side);
  }
  const step = params.get("step");
  if (result.hasLink && (step === "discovery" || step === "review")) result.lockedStep = step;
  return result;
}

export interface SidebarBadge {
  text: string;
  tone: "" | "info" | "warn" | "ok";
  spinning: boolean;
}

export function runBadge(stage: Stage, percent: number | null, validating: boolean): SidebarBadge {
  if (validating) return { text: "Running", tone: "info", spinning: true };
  if (stage === 3) return { text: `${Math.round(percent ?? 0)}%`, tone: "info", spinning: true };
  if (stage === 4) return { text: "Unsaved", tone: "warn", spinning: false };
  if (stage === 5) return { text: "Ready", tone: "ok", spinning: false };
  return { text: `Step ${stage}`, tone: "", spinning: false };
}

export function unmatchedSourceTables(matches: { unmatched_source_tables: string[] }[]): number {
  return matches.reduce((total, match) => total + match.unmatched_source_tables.length, 0);
}
