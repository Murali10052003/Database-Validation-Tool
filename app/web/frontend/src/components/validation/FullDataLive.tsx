import { useEffect, useState } from "react";
import { CircleAlert } from "lucide-react";
import { api } from "../../api/client";
import type { RunTableProgress } from "../../api/types";
import {
  completedLine,
  formatCount,
  formatDuration,
  formatRate,
  overallProgress,
  partitionsLabel,
  PROGRESS_POLL_MS,
  shouldPollProgress,
  sortProgress,
  tablePercent,
  tableStateLabel,
} from "./fullDataProgress";
import "../../styles/full-data.css";

// Live per-table progress of a full data run: polls the snapshot every two seconds while the
// run is active and keeps the last snapshot on screen afterwards.
export function FullDataLive({ runId, running }: { runId: string | null; running: boolean }) {
  const [tables, setTables] = useState<RunTableProgress[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    let pending = false;
    setTables([]); setError("");
    if (!runId) return;
    const load = async () => {
      if (pending) return;
      pending = true;
      try {
        const snapshot = await api.runProgress(runId);
        if (active) { setTables(snapshot.tables); setError(""); }
      } catch { if (active) setError("Progress unavailable"); }
      finally { pending = false; }
    };
    void load();
    const timer = shouldPollProgress(true, running) ? window.setInterval(() => { void load(); }, PROGRESS_POLL_MS) : undefined;
    return () => { active = false; if (timer) window.clearInterval(timer); };
  }, [runId, running]);
  const overall = overallProgress(tables);
  const tail = [
    `${formatCount(overall.rowsDone)} rows`,
    `${overall.mismatches} mismatches so far`,
    ...(overall.etaSeconds != null && running ? [`about ${formatDuration(overall.etaSeconds)} left`] : []),
  ].join(" · ");
  return <section className="full-data-progress" aria-label="Full data progress">
    <header><h3>{overall.tablesTotal ? completedLine(overall) : "Tables"}</h3>
      <span role="status">{overall.tablesTotal
        ? tail
        : running ? "Waiting for the first table" : "No table progress recorded"}</span></header>
    {overall.percent != null && <div className="full-data-progress__overall"><progress max={100} value={overall.percent} aria-label="Overall progress" /><span>{Math.round(overall.percent)}%</span></div>}
    {error && <p className="run-progress__warning" role="status"><CircleAlert size={16} aria-hidden="true" />{error}</p>}
    {!!tables.length && <ul className="full-data-progress__tables">{sortProgress(tables).map(table => {
      const percent = tablePercent(table);
      const idle = table.state === "pending" || table.state === "skipped";
      return <li key={table.table} className={`full-data-progress__table full-data-progress__table--${table.state}`}>
        <div className="full-data-progress__name"><strong>{table.table}</strong><span>{tableStateLabel(table.state)}</span></div>
        <progress max={100} value={table.state === "pending" || table.state === "skipped" ? 0 : (percent ?? undefined)} aria-label={`${table.table} progress`} />
        {!idle && <dl>
          <div><dt>Done</dt><dd>{percent == null ? "—" : `${Math.round(percent)}%`} ({formatCount(table.rows_done)}{table.est_rows ? ` of ~${formatCount(table.est_rows)}` : ""})</dd></div>
          <div><dt>Speed</dt><dd>{formatRate(table.rows_per_sec)}</dd></div>
          <div><dt>ETA</dt><dd>{table.state === "running" ? formatDuration(table.eta_seconds) : "—"}</dd></div>
          <div><dt>Ranges</dt><dd>{partitionsLabel(table)}</dd></div>
          <div><dt>Mismatches</dt><dd>{formatCount(table.mismatches)}</dd></div>
        </dl>}
      </li>;
    })}</ul>}
  </section>;
}
