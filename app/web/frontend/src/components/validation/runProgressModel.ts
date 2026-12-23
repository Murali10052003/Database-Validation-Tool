import type { RunEvent } from "../../api/types";

export function visibleRunStages(events: RunEvent[]): string[] {
  return [...new Set(events.map(event => event.stage))]
    .filter(stage => stage !== "custom_query");
}
export const CANCEL_RUN_LABEL = "Cancel validation";

export const CANCEL_RUN_CONFIRM = {
  title: "Cancel this validation?",
  lead: "The run stops now. What was compared so far is kept in a report that is marked as cancelled; tables not reached are not compared.",
  keep: "Keep running",
  confirm: "Cancel validation",
};

export const CANCELLED_REPORT_NOTE = "This run was cancelled before it finished. The report covers only what was compared before it stopped.";

// A run state that ends the run; "cancelled" still has a (partial) report.
export function runEnded(state: string): boolean {
  return ["completed", "cancelled", "failed", "interrupted"].includes(state);
}

export function isCancelledReport(report: { coverage?: { cancelled?: boolean } | null } | null | undefined): boolean {
  return Boolean(report?.coverage?.cancelled);
}

// What the execution header says; a cancelled run is neither "complete" nor "failed".
export function executionTitle(input: { running: boolean; done: boolean; success: boolean; cancelling: boolean; cancelled: boolean }): string {
  if (input.running) return input.cancelling ? "Cancelling validation…" : "Validation in progress";
  if (input.done) return input.cancelled ? "Validation cancelled" : input.success ? "Execution complete" : "Execution failed";
  return "Ready to validate";
}
