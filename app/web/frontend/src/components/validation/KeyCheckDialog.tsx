import { useEffect, useRef, useState } from "react";
import { TriangleAlert } from "lucide-react";
import { ALLOW_ANYWAY_LABEL, allowAnywayHelp, formatCount, isAllowed, keyLevelIcon, keyProblems, sideWithoutIndex, toggleAllowed, type KeyCheckTableView } from "./fullDataProgress";

interface Props {
  // The checked tables; the dialog is open while this is set.
  tables: KeyCheckTableView[] | null;
  onProceed: (allowed: string[]) => void;
  onCancel: () => void;
}

// Shown before a run that was not estimated first, when some table has a key without a usable index.
export function KeyCheckDialog({ tables, onProceed, onCancel }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [allowed, setAllowed] = useState<string[]>([]);
  useEffect(() => {
    setAllowed([]);
    if (tables && !dialog.current?.open) dialog.current?.showModal();
    if (!tables && dialog.current?.open) dialog.current.close();
  }, [tables]);
  const problems = tables ? keyProblems(tables) : [];
  return (
    <dialog ref={dialog} className="confirm-dialog" aria-labelledby="key-check-title" onCancel={onCancel} onClose={onCancel}>
      {tables && <div className="confirm-dialog__inner">
        <div className="confirm-dialog__head">
          <span className="confirm-dialog__icon confirm-dialog__icon--warning"><TriangleAlert size={22} /></span>
          <div>
            <h2 id="key-check-title">Some tables have no index on their key</h2>
            <p>Without an index the database has to read and sort the whole table. Tables marked ⛔ are skipped unless you allow them.</p>
          </div>
        </div>
        <div className="confirm-dialog__body">
          <ul className="key-check__list">
            {problems.map(item => <li key={item.table}>
              <span className="key-check__icon" role="img" aria-label={item.level === "blocked" ? "Blocked" : "Warning"}>{keyLevelIcon(item.level)}</span>
              <span className="key-check__text">
                <strong>{item.table}</strong>
                <small>{item.est_rows == null ? "Rows unknown" : `${formatCount(item.est_rows)} rows`} · {sideWithoutIndex(item)}</small>
                {item.level === "blocked" && <label className="full-data__allow">
                  <input type="checkbox" checked={isAllowed(allowed, item.table)}
                    onChange={event => setAllowed(current => toggleAllowed(current, item.table, event.target.checked))} />
                  <span>{ALLOW_ANYWAY_LABEL}</span>
                  <small>{allowAnywayHelp()}</small>
                </label>}
              </span>
            </li>)}
          </ul>
        </div>
        <div className="confirm-dialog__actions">
          <button type="button" className="btn btn--secondary btn--sm" onClick={onCancel}>Cancel</button>
          <button type="button" className="btn btn--primary btn--sm" onClick={() => onProceed(allowed)}>Proceed</button>
        </div>
      </div>}
    </dialog>
  );
}
