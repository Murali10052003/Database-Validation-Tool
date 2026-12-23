import { useEffect, useRef } from "react";
import { X } from "lucide-react";
import { useActiveRun } from "../../state/ActiveRunContext";
import { statusTone } from "../../utils/format";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card } from "../ui/Card";
import { ConfirmDialog, type ConfirmContent } from "../ui/ConfirmDialog";
import { RESUME_LABEL, canResumeRun } from "./fullDataMode";
import { CANCEL_RUN_CONFIRM } from "./runProgressModel";
import { ResultsPanel } from "./ResultsPanel";
import { RunBackgroundTab } from "./RunBackgroundTab";
import { RunProgress } from "./RunProgress";
import "../../styles/run-workflow.css";

// The progress dialog and the minimized tab of the running validation. Mounted once in the app
// layout, so they are available on every page, not only on Run validation.
export function ActiveRunHost() {
  const run = useActiveRun();
  const { progress, report, runId, runEndState } = run;
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    if (run.resultsOpen && !dialog.current?.open) dialog.current?.showModal();
    if (!run.resultsOpen && dialog.current?.open) dialog.current.close();
  }, [run.resultsOpen]);

  const confirm: ConfirmContent | null = run.confirmingCancel ? {
    tone: "warning", title: CANCEL_RUN_CONFIRM.title, lead: CANCEL_RUN_CONFIRM.lead,
    actions: [{ label: CANCEL_RUN_CONFIRM.keep, onClick: () => {} }, { label: CANCEL_RUN_CONFIRM.confirm, variant: "danger", onClick: () => void run.cancel() }],
  } : null;
  const confirmCancel = run.askCancel;
  const resumable = canResumeRun({ fullData: run.runFullData, runId, running: progress.running, runState: runEndState });

  if (!progress.running && !progress.done && !run.resultsOpen) return null;
  const title = progress.running ? "Validation running" : runEndState === "cancelled" ? "Validation cancelled" : progress.success ? "Validation finished" : "Validation stopped";
  return <>
    <dialog ref={dialog} className="workflow-results" aria-labelledby="workflow-results-title" onCancel={run.closeResults} onClose={run.closeResults}>
      <header>
        <h2 id="workflow-results-title">{progress.running ? "Validation in progress" : "Validation results"}</h2>
        <button type="button" className="connections-icon" aria-label="Minimize" title={progress.running ? "Minimize: the run continues in the background" : "Close"} onClick={run.closeResults}><X size={18} /></button>
      </header>
      {progress.running && <p className="field__hint">You can close this window or go to another page: the run continues, and a tab in the bottom-left corner brings you back here.</p>}
      <RunProgress running={progress.running} done={progress.done} success={progress.success} runId={runId} outcome={report?.overall_status} fullData={run.runFullData} cancelling={run.cancelling} cancelled={runEndState === "cancelled"} onCancel={runId ? confirmCancel : undefined} />
      {run.progressError && <p role="status">{run.progressError}</p>}
      {resumable && <p role="status">The run stopped before finishing. Resume keeps the key ranges it completed and compares the rest. {run.resume
        ? <Button variant="secondary" onClick={() => { run.closeResults(); run.resume?.(); }}>{RESUME_LABEL}</Button>
        : "Open Run validation to resume it."}</p>}
      {report && <Card title="Results" actions={<Badge tone={statusTone(report.overall_status)}>OVERALL: {report.overall_status}</Badge>}><ResultsPanel report={report} /></Card>}
    </dialog>
    <ConfirmDialog content={confirm} onClose={run.dismissCancelAsk} />
    {run.tabVisible && <RunBackgroundTab running={progress.running} success={progress.success} title={title} onReopen={run.openResults} onDismiss={run.dismissTab} />}
  </>;
}
