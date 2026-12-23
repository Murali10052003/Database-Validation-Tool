import { createContext, useContext, useMemo, useRef, useState, type ReactNode } from "react";
import type { SidebarBadge } from "../components/validation/workflowModel";

// Lets the Run validation page show its progress in the sidebar and stop navigation away
// while discovery is running (the guard returns true when it handled the navigation itself).
type LeaveGuard = (to: string) => boolean;

interface WorkflowStatusCtx {
  runBadge: SidebarBadge | null;
  setRunBadge: (badge: SidebarBadge | null) => void;
  setLeaveGuard: (guard: LeaveGuard | null) => void;
  guardLeave: (to: string) => boolean;
}

const WorkflowStatusContext = createContext<WorkflowStatusCtx | null>(null);

export function WorkflowStatusProvider({ children }: { children: ReactNode }) {
  const [runBadge, setRunBadge] = useState<SidebarBadge | null>(null);
  const guard = useRef<LeaveGuard | null>(null);
  const value = useMemo<WorkflowStatusCtx>(() => ({
    runBadge,
    setRunBadge,
    setLeaveGuard: next => { guard.current = next; },
    guardLeave: to => guard.current?.(to) ?? false,
  }), [runBadge]);
  return <WorkflowStatusContext.Provider value={value}>{children}</WorkflowStatusContext.Provider>;
}

export function useWorkflowStatus(): WorkflowStatusCtx {
  const ctx = useContext(WorkflowStatusContext);
  if (!ctx) throw new Error("useWorkflowStatus must be used within WorkflowStatusProvider");
  return ctx;
}
