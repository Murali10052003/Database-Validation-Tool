import { useState } from "react";
import { LockKeyhole } from "lucide-react";
import type { ValidationCheck, ValidationProfileName } from "../../api/types";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { CHECK_GROUPS, FULL_DATA_CHECK_LABEL, presetChecks, VALIDATION_CHECKS } from "./validationSelection";

interface Props {
  value: ValidationProfileName;
  selected: ValidationCheck[];
  onChange: (value: ValidationProfileName, checks: ValidationCheck[]) => void;
  // The full data comparison: the last check of the data group, in the same run and report.
  rowComparison: boolean;
  onRowComparison: (on: boolean) => void;
  // Set when the chosen databases cannot be compared row by row: the check is disabled.
  rowComparisonDisabledReason?: string | null;
}

export function ProfileSelector({ value, selected, onChange, rowComparison, onRowComparison, rowComparisonDisabledReason }: Props) {
  const [showFullDataNote, setShowFullDataNote] = useState(false);
  const count = selected.length + (rowComparison ? 1 : 0);
  return <section className="validation-picker" aria-label="Validation checks">
    <div className="validation-picker__head"><h3>Validation checks</h3><span>{count} of {VALIDATION_CHECKS.length + 1} selected</span></div>
    <div className="validation-presets" role="radiogroup" aria-label="Validation preset">
      {(["quick", "standard", "custom"] as const).map(profile => <label key={profile}>
        <input type="radio" name="validation-profile" value={profile} checked={value === profile} onChange={() => onChange(profile, profile === "custom" ? selected : presetChecks(profile))} />
        <span>{profile === "quick" ? "Quick checks" : profile[0].toUpperCase() + profile.slice(1)}</span>
      </label>)}
    </div>
    <div className="validation-required"><span><LockKeyhole size={13} />Connectivity required</span><span><LockKeyhole size={13} />Discovery required</span></div>
    <div className="validation-checks">{CHECK_GROUPS.map(group => <fieldset key={group.title}>
      <legend>{group.title}</legend>
      {group.ids.map(id => VALIDATION_CHECKS.find(check => check.id === id)!).map(check => <label key={check.id} className={check.id === "checksum" ? "validation-check--with-hint" : undefined}>
        <span className="validation-check__control">
          <input type="checkbox" checked={selected.includes(check.id)} onChange={event => onChange("custom", event.target.checked ? [...selected, check.id] : selected.filter(id => id !== check.id))} />{check.label}
        </span>
        {check.id === "checksum" && <span className="validation-check__hint">First 100 ordered rows checked on both sides</span>}
      </label>)}
      {group.title === "Data" && <label className={`validation-check--with-hint${rowComparisonDisabledReason ? " is-disabled" : ""}`} title={rowComparisonDisabledReason ?? undefined}>
        <span className="validation-check__control">
          <input type="checkbox" checked={rowComparison} disabled={!!rowComparisonDisabledReason} onChange={event => {
            const checked = event.target.checked;
            onRowComparison(checked);
            if (checked) setShowFullDataNote(true);
          }} />{FULL_DATA_CHECK_LABEL}
        </span>
        <span className="validation-check__hint">{rowComparisonDisabledReason ?? "Every row, by primary key. Much slower than the other checks."}</span>
      </label>}
    </fieldset>)}</div>
    {rowComparison && <p className="field__hint" role="note">The full data comparison lists the primary key and column of every row where a value became NULL on one side only. It runs after the other checks, in the same report.</p>}
    {!count && <p role="status">Select at least one validation check.</p>}
    <ConfirmDialog content={showFullDataNote ? {
      tone: "info",
      title: "Before running a full data comparison",
      lead: "This check compares every row and may take considerably longer than the other checks.",
      body: <ol className="full-data-note">
        <li><div><strong>Check the keys</strong><p>Each source and target table needs a primary key or a unique key on non-null columns. Tables without a usable key cannot be compared.</p></div></li>
        <li><div><strong>Index the keys</strong><p>Index the comparison key on both sides for better performance. Large unindexed tables may be blocked unless you explicitly allow them.</p></div></li>
        <li><div><strong>Estimate the time</strong><p>Select <b>Estimate time</b> before running to review the expected duration and key or index warnings. The estimate is optional.</p></div></li>
      </ol>,
      actions: [{ label: "Got it", variant: "primary", onClick: () => {} }],
    } : null} onClose={() => setShowFullDataNote(false)} />
  </section>;
}
