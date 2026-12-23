import { ArrowRight } from "lucide-react";
import type { ValidationResult, ValidationStatus } from "../../api/types";
import { CATEGORY_LABEL, categoryOf } from "./reportModel";
import { summaryLine } from "./fullCompareModel";
import { StatusPill } from "./parts";
import { reportValue, presenceText } from "./reportValue";

/** Source/Target cell: a clear Present/Missing badge for existence checks, numbers/strings otherwise. */
function PresenceCell({ value, status }: { value: unknown; status: ValidationStatus }) {
  const presence = presenceText(value);
  if (presence) {
    return <span className={`report-presence report-presence--${presence === "Present" ? "present" : "missing"}`}>{presence === "Present" ? "✓ Present" : "✗ Missing"}</span>;
  }
  if (value == null && status === "NOT_SUPPORTED") {
    return <span className="report-presence report-presence--muted">Not supported</span>;
  }
  return <div className="report-value-preview">{reportValue(value)}</div>;
}

export function ReportCheckTable({ checks, compact = false, onInspect }: {
  checks: ValidationResult[];
  compact?: boolean;
  onInspect: (result: ValidationResult) => void;
}) {
  return <div className="report-table-scroll" tabIndex={0} role="region" aria-label={compact ? "Priority findings" : "Check results"}>
    <table className={compact ? "report-table" : "report-table report-table--results"}>
      <thead><tr><th>Status</th><th>Object / Check</th>{!compact && <><th>Source</th><th>Target</th></>}<th>Finding</th><th><span className="report-visually-hidden">Actions</span></th></tr></thead>
      <tbody>{checks.length ? checks.map((result, index) => <tr key={`${result.check_id}-${index}`}>
        <td><StatusPill status={result.status} /></td>
        <td className="report-object">
          <strong>{result.object_parent || result.source_object || result.target_object || result.check_id}</strong>
          {result.object_kind && <div className="report-object-kind"><span className="report-kind-pill">{result.object_kind}</span>{result.object_name && <code>{result.object_name}</code>}</div>}
          {result.object_detail && <span className="report-object-detail">{result.object_detail}</span>}
          <small>{CATEGORY_LABEL[categoryOf(result)]} · {result.check_id}</small>
        </td>
        {!compact && <><td><PresenceCell value={result.source_value} status={result.status} /></td><td><PresenceCell value={result.target_value} status={result.status} /></td></>}
        <td className="report-finding"><div className="report-value-preview">{result.full_compare ? summaryLine(result.full_compare) : result.finding_summary || result.error || result.differences?.join("; ") || result.message || (result.status === "PASS" ? "" : "No finding recorded")}</div></td>
        <td><button type="button" className="report-link" aria-label={`Inspect ${result.source_object || result.target_object || result.check_id} ${result.check_id}`} onClick={() => onInspect(result)}>Inspect<ArrowRight size={14} /></button></td>
      </tr>) : <tr><td colSpan={compact ? 4 : 6} className="report-empty">No checks match this view.</td></tr>}</tbody>
    </table>
  </div>;
}