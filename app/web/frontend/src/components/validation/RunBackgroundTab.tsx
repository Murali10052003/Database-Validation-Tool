import { Check, CircleX, LoaderCircle, X } from "lucide-react";

/**
 * Floating tab shown when the validation results dialog is closed while a run is still active.
 * Stays visible until the run finishes (then auto-dismisses after a few seconds) or the user
 * dismisses it; clicking the tab itself reopens the results dialog.
 */
export function RunBackgroundTab({ running, success, title, subtitle, onReopen, onDismiss }: {
  running: boolean;
  success: boolean;
  title: string;
  subtitle?: string;
  onReopen: () => void;
  onDismiss: () => void;
}) {
  const tone = running ? "" : success ? " run-bg-tab--finished" : " run-bg-tab--failed";
  const Icon = running ? LoaderCircle : success ? Check : CircleX;
  return <button type="button" className={`run-bg-tab${tone}`} onClick={onReopen} aria-label={`${title}${subtitle ? `. ${subtitle}` : ""}. Click to reopen the results dialog.`}>
    <span className="run-bg-tab__icon"><Icon size={17} aria-hidden="true" className={running ? "run-bg-tab__spin" : undefined} /></span>
    <span className="run-bg-tab__text"><strong>{title}</strong>{subtitle && <span>{subtitle}</span>}</span>
    <span className="run-bg-tab__view">View progress</span>
    <span className="run-bg-tab__close" role="button" tabIndex={0} aria-label="Dismiss" title="Dismiss"
      onClick={event => { event.stopPropagation(); onDismiss(); }}
      onKeyDown={event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); event.stopPropagation(); onDismiss(); } }}>
      <X size={14} aria-hidden="true" />
    </span>
  </button>;
}
