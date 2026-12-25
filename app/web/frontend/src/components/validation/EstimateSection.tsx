import { CircleAlert, Gauge } from "lucide-react";
import type { EstimateResponse } from "../../api/types";
import { Button } from "../ui/Button";
import { ALLOW_ANYWAY_LABEL, allowAnywayHelp, estimateCheckRows, estimateRows, grandTotalLine, isAllowed as allowedHas, keyLevelIcon, throughputLabel, totalsLine } from "./fullDataProgress";
import "../../styles/full-data.css";

interface Props {
  estimate: EstimateResponse | null;
  estimating: boolean;
  estimateError: string;
  canEstimate: boolean;
  onEstimate: () => void;
  // Tables allowed to compare although their key has no index, and the change handler.
  allowedTables: string[];
  onAllowTable: (table: string, on: boolean) => void;
}

// The optional "Estimated time" of the Run validation page: one estimate for every selected check.
// The run can start with or without it.
export function EstimateSection({ estimate, estimating, estimateError, canEstimate, onEstimate, allowedTables, onAllowTable }: Props) {
  return <section className="step-sub" aria-label="Estimated time">
    <header className="step-sub__head"><h3>Estimated time</h3><span>Optional</span></header>
    <div className="step-sub__body">
      <div className="full-data__estimate-panel">
        <div className="full-data__estimate-head">
          <h3>Estimate</h3>
          <Button variant="secondary" size="sm" icon={<Gauge size={15} />} loading={estimating} disabled={!canEstimate || estimating} onClick={onEstimate}>{estimate ? "Re-estimate" : "Estimate time"}</Button>
        </div>
        {estimating && <p role="status" className="field__hint">Estimating time. Wait for the estimate to finish before starting validation.</p>}
        {!estimating && !estimate && !estimateError && <p className="field__hint">Estimates how long every check selected above will take. It reads table statistics and, if the full data comparison is selected and no earlier run was measured, streams the largest table for a few seconds. You can start the run without it.</p>}
        {estimateError && <p role="alert" className="full-data__error"><CircleAlert size={15} aria-hidden="true" /> {estimateError}</p>}
        {estimate && <EstimatePanel estimate={estimate} allowed={allowedTables} onAllow={onAllowTable} />}
      </div>
    </div>
  </section>;
}

export function EstimatePanel({ estimate, allowed = [], onAllow }: { estimate: EstimateResponse; allowed?: string[]; onAllow?: (table: string, on: boolean) => void }) {
  const rows = estimateRows(estimate.tables, estimate.warnings);
  return <div className="full-data__estimate" role="region" aria-label="Estimate">
    <p className="full-data__total"><strong>{grandTotalLine(estimate)}</strong><span>Total for every selected check</span></p>
    <div className="full-data__table-wrap">
      <table className="full-data__table">
        <thead><tr><th scope="col">Check</th><th scope="col">Covers</th><th scope="col">Estimate</th></tr></thead>
        <tbody>{estimateCheckRows(estimate.checks).map(row => <tr key={row.check}><th scope="row">{row.label}</th><td>{row.covers}</td><td>{row.range}</td></tr>)}</tbody>
      </table>
    </div>
    <p className="field__hint">A range, not a promise: it comes from approximate database statistics and rough rates. Tables without statistics are named below and add no time.</p>
    {estimate.warnings.filter(warning => warning.code === "no_statistics").map(warning => <p key={warning.table} className="field__hint">{warning.table}: {warning.message}</p>)}
    {estimate.totals && rows.length > 0 && <>
      <p className="full-data__total"><strong>Full data comparison: {totalsLine(estimate.totals)}</strong>
        <span>{throughputLabel(estimate.totals.throughput_source)}</span></p>
      <p className="field__hint">Tables without a key are not compared and add no time.</p>
      <div className="full-data__table-wrap">
        <table className="full-data__table">
          <thead><tr><th scope="col">Table</th><th scope="col">Rows (est.)</th><th scope="col">Key</th><th scope="col">Estimate</th></tr></thead>
          <tbody>{rows.map(row => {
            const isAllowed = row.keyLevel === "blocked" && allowedHas(allowed, row.table);
            return <tr key={row.table}>
              <th scope="row">
                {row.keyLevel !== "ok" && <span className={`full-data__key-icon full-data__key-icon--${row.keyLevel}`} role="img" title={row.keyTip}
                  aria-label={row.keyLevel === "blocked" ? "Blocked: the key has no index" : "Warning: the key has no index"}>{keyLevelIcon(row.keyLevel)}</span>}
                {row.table}
                {row.keyLevel === "blocked" && onAllow && <label className="full-data__allow" title={allowAnywayHelp()}>
                  <input type="checkbox" checked={isAllowed} onChange={event => onAllow(row.table, event.target.checked)} />
                  <span>{ALLOW_ANYWAY_LABEL}</span>
                  <small>{allowAnywayHelp()}</small>
                </label>}
              </th>
              <td>{row.rows}</td><td>{row.key}</td><td>{isAllowed ? "will compare (slow)" : row.range}</td>
            </tr>;
          })}</tbody>
        </table>
      </div>
    </>}
  </div>;
}
