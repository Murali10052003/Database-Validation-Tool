import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, ApiError } from "../api/client";
import type { EstimateResponse, MigrationRequest, ValidationReport } from "../api/types";
import { CANCELLED_REPORT_NOTE } from "../components/validation/runProgressModel";
import { useActivity } from "./ActivityContext";
import { useToast } from "./ToastContext";

// The validation run that was started from the Run validation page. It lives above the router, so
// it keeps being tracked (and its progress stays reachable from a minimized tab) while the user
// looks at the dashboard, the reports or the logs.

export interface RunProgressState { running: boolean; done: boolean; success: boolean }

interface ActiveRunCtx {
  progress: RunProgressState;
  progressError: string;
  runId: string | null;
  report: ValidationReport | null;
  // How the run ended when it did not finish (failed | interrupted | cancelled).
  runEndState: string | null;
  cancelling: boolean;
  estimating: boolean;
  estimateValidation: (payload: MigrationRequest) => Promise<EstimateResponse>;
  // Whether the run compared every row (the full data progress is only shown for those).
  runFullData: boolean;
  resultsOpen: boolean;
  tabVisible: boolean;
  // Page-provided action that resumes the stopped run (it needs the form's passwords); null when
  // the Run validation page is not open.
  resume: (() => void) | null;
  setResume: (action: (() => void) | null) => void;
  start: (full: boolean, submit: (executionId: string) => Promise<{ run_id: string }>, resumeOf?: { runId: string; state: string | null }) => Promise<void>;
  cancel: () => Promise<void>;
  // Asks the user to confirm stopping the run (the dialog is shown by ActiveRunHost).
  confirmingCancel: boolean;
  askCancel: () => void;
  dismissCancelAsk: () => void;
  openResults: () => void;
  closeResults: () => void;
  dismissTab: () => void;
}

const ActiveRunContext = createContext<ActiveRunCtx | null>(null);

export function ActiveRunProvider({ children }: { children: ReactNode }) {
  const { push } = useToast();
  const { log } = useActivity();
  const [progress, setProgress] = useState<RunProgressState>({ running: false, done: false, success: false });
  const [progressError, setProgressError] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const [report, setReport] = useState<ValidationReport | null>(null);
  const [runEndState, setRunEndState] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [estimating, setEstimating] = useState(false);
  const estimatePending = useRef(false);
  const [runFullData, setRunFullData] = useState(false);
  const [resultsOpen, setResultsOpen] = useState(false);
  const [tabHidden, setTabHidden] = useState(true);
  const [resume, setResumeState] = useState<(() => void) | null>(null);
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const setResume = useCallback((action: (() => void) | null) => setResumeState(() => action), []);

  useEffect(() => {
    if (!runId || !progress.running) return;
    let active = true;
    let pending = false;
    const load = async () => {
      if (pending) return;
      pending = true;
      try {
        const run = await api.getRun(runId);
        if (!active) return;
        if (run.state === "completed") {
          const data = await api.getReport(run.report_id || runId);
          if (!active) return;
          setReport(data);
          setProgress({ running: false, done: true, success: true });
          const level = data.overall_status === "PASS" ? "success" : data.overall_status === "FAIL" ? "error" : "warning";
          push(`Validation complete: ${data.overall_status}`, level === "warning" ? "info" : level);
          log(level, "validate", `${data.migration_name}: ${data.overall_status} (${data.summary.passed}/${data.summary.total} passed)`);
        } else if (run.state === "cancelled") {
          const data = await api.getReport(run.report_id || runId).catch(() => null);
          if (!active) return;
          if (data) setReport(data);
          setRunEndState("cancelled");
          setCancelling(false);
          setProgress({ running: false, done: true, success: false });
          push("Validation cancelled. The report is marked as cancelled.", "warning");
          log("warning", "validate", `${CANCELLED_REPORT_NOTE}`);
        } else if (["failed", "interrupted"].includes(run.state)) {
          setRunEndState(run.state);
          setProgress({ running: false, done: true, success: false });
          push(`Validation ${run.state}. Saved results are available in Run logs.`, "error");
        }
        setProgressError("");
      } catch {
        if (active) setProgressError("Progress unavailable. Validation may still be running.");
      } finally { pending = false; }
    };
    void load();
    const timer = window.setInterval(() => { void load(); }, 1500);
    return () => { active = false; window.clearInterval(timer); };
  }, [runId, progress.running, push, log]);

  // Closing the progress dialog while the run is going leaves a small tab in the corner; once the
  // run is over the tab stays for a while, then goes away.
  const previouslyRunning = useRef(false);
  useEffect(() => {
    if (resultsOpen) { setTabHidden(true); previouslyRunning.current = progress.running; return; }
    if (progress.running) setTabHidden(false);
    // The run ended while the dialog was closed (for example on another page): tell the user.
    if (previouslyRunning.current && !progress.running && progress.done) setTabHidden(false);
    previouslyRunning.current = progress.running;
  }, [resultsOpen, progress.running, progress.done]);
  useEffect(() => {
    if (tabHidden || progress.running || !progress.done) return;
    const timer = window.setTimeout(() => setTabHidden(true), 60_000);
    return () => window.clearTimeout(timer);
  }, [tabHidden, progress.running, progress.done]);

  const estimateValidation = useCallback<ActiveRunCtx["estimateValidation"]>(async payload => {
    if (estimatePending.current) throw new Error("An estimate is already running.");
    estimatePending.current = true;
    setEstimating(true);
    try {
      return await api.estimateValidation(payload);
    } finally {
      estimatePending.current = false;
      setEstimating(false);
    }
  }, []);

  const start = useCallback<ActiveRunCtx["start"]>(async (full, submit, resumeOf) => {
    if (estimatePending.current) throw new Error("Wait for the estimate to finish before starting validation.");
    setProgress({ running: true, done: false, success: false });
    setResultsOpen(true);
    setReport(null);
    setProgressError("");
    setRunEndState(null);
    setCancelling(false);
    const executionId = crypto.randomUUID().replace(/-/g, "");
    setRunId(null);
    setRunFullData(full);
    try {
      const response = await submit(executionId);
      setRunId(response.run_id);
      log("info", "validate", `Validation started: ${response.run_id}`);
    } catch (err) {
      if (resumeOf) {
        setRunId(resumeOf.runId);
        setRunEndState(resumeOf.state);
        setProgress({ running: false, done: true, success: false });
        setProgressError(err instanceof ApiError ? err.message : "The run could not be resumed.");
      } else {
        setRunId(executionId);
        setProgress({ running: false, done: true, success: false });
        setProgressError("Submission was not confirmed. Check Run logs before retrying.");
      }
      throw err;
    }
  }, [log]);

  const cancel = useCallback(async () => {
    if (!runId) return;
    setCancelling(true);
    try {
      await api.cancelRun(runId);
      push("Cancelling the validation…", "info");
    } catch (err) {
      setCancelling(false);
      push(err instanceof ApiError ? err.message : "The validation could not be cancelled.", "error");
    }
  }, [runId, push]);

  const value = useMemo<ActiveRunCtx>(() => ({
    progress, progressError, runId, report, runEndState, cancelling, estimating, estimateValidation, runFullData, resultsOpen,
    tabVisible: !tabHidden && !resultsOpen && (progress.running || progress.done),
    resume, setResume, start, cancel, confirmingCancel,
    askCancel: () => setConfirmingCancel(true),
    dismissCancelAsk: () => setConfirmingCancel(false),
    openResults: () => setResultsOpen(true),
    closeResults: () => setResultsOpen(false),
    dismissTab: () => setTabHidden(true),
  }), [progress, progressError, runId, report, runEndState, cancelling, estimating, estimateValidation, runFullData, resultsOpen, tabHidden, resume, setResume, start, cancel, confirmingCancel]);
  return <ActiveRunContext.Provider value={value}>{children}</ActiveRunContext.Provider>;
}

export function useActiveRun(): ActiveRunCtx {
  const ctx = useContext(ActiveRunContext);
  if (!ctx) throw new Error("useActiveRun must be used within ActiveRunProvider");
  return ctx;
}
