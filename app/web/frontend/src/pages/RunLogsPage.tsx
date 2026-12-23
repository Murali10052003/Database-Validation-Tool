import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Download, FileText } from "lucide-react";
import { api } from "../api/client";
import type { PartialRunReport, RunEvent, RunRecord } from "../api/types";
import { Topbar } from "../components/layout/Topbar";
import { RefreshIcon } from "../components/ui/icons";
import {
  durationText, formatDateTime, levelTone, rangeText, runStatus, stageLabel, statusCounts, statusLabel,
  statusTone, type Tone,
} from "../components/validation/runLogsModel";
import "../styles/run-logs.css";

function Pill({ tone, children }: { tone: Tone; children: string }) {
  return <span className={`rl-pill rl-pill--${tone}`}>{children}</span>;
}

export function RunLogsPage() {
  const [params, setParams] = useSearchParams();
  const runId = params.get("run") || "";
  const query = params.get("query") || "";
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [selected, setSelected] = useState<RunRecord | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [level, setLevel] = useState("");
  const [stage, setStage] = useState("");
  const [offset, setOffset] = useState(0);
  const [runOffset, setRunOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const [listError, setListError] = useState("");
  const [listLoading, setListLoading] = useState(true);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let active = true;
    setListLoading(true);
    api.listRuns(runOffset).then((data) => { if (active) { setRuns(data); setListError(""); } })
      .catch((err) => { if (active) setListError(String(err)); })
      .finally(() => { if (active) setListLoading(false); });
    return () => { active = false; };
  }, [revision, runOffset]);

  useEffect(() => { setOffset(0); }, [runId, query, level, stage]);
  useEffect(() => {
    let active = true;
    let inFlight = false;
    setEvents([]); setSelected(null); setTotal(0); setError("");
    if (!runId) return;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      setLoading(true);
      try {
        const [run, data] = await Promise.all([api.getRun(runId), api.runEvents(runId, {
          level, stage, query, offset: String(offset), limit: "100",
        })]);
        if (active) { setSelected(run); setEvents(data.items); setTotal(data.total); setError(""); }
      } catch (err) { if (active) setError(String(err)); }
      finally { inFlight = false; if (active) setLoading(false); }
    };
    void load();
    const timer = window.setInterval(() => { void load(); }, 3000);
    return () => { active = false; window.clearInterval(timer); };
  }, [runId, level, stage, query, offset, revision]);

  return <>
    <Topbar title="Run logs" subtitle="Persistent execution history" />
    <div className="page run-logs">
      <section className="rl-card" aria-label="Run history">
        <header className="rl-card__head">
          <h2>Run history</h2>
          <span className="rl-card__meta">{listLoading ? "Loading…" : runs.length ? `Showing ${runOffset + 1}–${runOffset + runs.length}` : "No runs"}</span>
          <div className="rl-card__actions">
            <button type="button" className="btn btn--ghost btn--sm" disabled={!runOffset} onClick={() => setRunOffset(Math.max(0, runOffset - 100))}>Newer</button>
            <button type="button" className="btn btn--ghost btn--sm" disabled={runs.length < 100} onClick={() => setRunOffset(runOffset + 100)}>Older</button>
            <button type="button" className="rl-icon" title="Refresh runs and events" aria-label="Refresh runs and events" onClick={() => setRevision((value) => value + 1)}><RefreshIcon /></button>
          </div>
        </header>
        {listError && <p role="alert" className="rl-note rl-note--bad">{listError}</p>}
        <div className="rl-scroll rl-scroll--runs" tabIndex={0} role="region" aria-label="Runs">
          <table className="rl-table rl-table--runs">
            <thead><tr><th>Status</th><th>Run</th><th>Started</th><th>Duration</th><th>Profile</th></tr></thead>
            <tbody>
              {runId && !runs.some((run) => run.id === runId) && selected && <RunRow run={selected} active onPick={() => undefined} />}
              {runs.map((run) => <RunRow key={run.id} run={run} active={run.id === runId} onPick={() => setParams({ run: run.id })} />)}
            </tbody>
          </table>
          {!listLoading && !runs.length && !listError && <p className="rl-empty">No persisted runs on this page.</p>}
        </div>
      </section>

      {!runId && !listLoading && !listError && runs.length > 0 && <p className="rl-note">Select a run above to see its results and events.</p>}

      {selected && <section className="rl-card" aria-label="Run summary">
        <header className="rl-card__head">
          <h2>{selected.name}</h2>
          <Pill tone={runStatus(selected).tone}>{runStatus(selected).label}</Pill>
          <div className="rl-card__actions">
            <a className="btn btn--secondary btn--sm" href={api.runLogUrl(runId)}><Download size={14} />Download sanitized logs</a>
            {selected.report_id && <Link className="btn btn--secondary btn--sm" to={`/reports/${selected.report_id}`}><FileText size={14} />Open report</Link>}
          </div>
        </header>
        <dl className="rl-facts">
          <div><dt>Execution</dt><dd>{statusLabel(selected.state)}</dd></div>
          <div><dt>Validation</dt><dd>{selected.outcome ? <Pill tone={statusTone(selected.outcome)}>{statusLabel(selected.outcome)}</Pill> : "No result"}</dd></div>
          <div><dt>Profile</dt><dd>{statusLabel(selected.profile)}</dd></div>
          <div><dt>Started</dt><dd>{formatDateTime(selected.started_at)}</dd></div>
          <div><dt>Finished</dt><dd>{selected.finished_at ? formatDateTime(selected.finished_at) : "Not recorded"}</dd></div>
          <div><dt>Duration</dt><dd>{durationText(selected.started_at, selected.finished_at)}</dd></div>
        </dl>
      </section>}

      {runId && <>
        <SavedResults key={runId} runId={runId} revision={revision} />
        <section className="rl-card" aria-label="Run events">
          <header className="rl-card__head">
            <h2>Events</h2>
            <span className="rl-card__meta" aria-live="polite">{loading ? "Loading…" : `${total.toLocaleString("en-US")} matching`}</span>
          </header>
          <div className="rl-toolbar">
            <div className="rl-segments" role="group" aria-label="Log level">
              {[["", "All"], ["info", "Info"], ["warning", "Warning"], ["error", "Error"]].map(([value, label]) =>
                <button type="button" key={value} aria-pressed={level === value} onClick={() => setLevel(value)}>{label}</button>)}
            </div>
            <input className="input" aria-label="Log stage" placeholder="Stage" value={stage} onChange={(event) => setStage(event.target.value)} />
            <input className="input" aria-label="Search run events" placeholder="Search check, object or event" value={query} onChange={(event) => setParams({ run: runId, query: event.target.value })} />
          </div>
          {error ? <p role="alert" className="rl-note rl-note--bad">{error}</p> : <>
            <div className="rl-scroll" tabIndex={0} role="region" aria-label="Events">
              <table className="rl-table">
                <thead><tr><th>Time</th><th>Level</th><th>Stage</th><th>Event</th></tr></thead>
                <tbody>{events.map((event) => {
                  const details = Object.entries(event.details).filter(([, value]) => value != null);
                  return <tr key={event.id} className={`rl-event rl-event--${event.level}`}>
                    <td className="rl-nowrap"><time dateTime={event.time}>{new Date(event.time).toLocaleString()}</time></td>
                    <td><Pill tone={levelTone(event.level)}>{statusLabel(event.level)}</Pill></td>
                    <td>{stageLabel(event.stage)}</td>
                    <td>
                      {stageLabel(event.event)}
                      {details.length > 0 && <details className="rl-details"><summary>{details.length} {details.length === 1 ? "detail" : "details"}</summary>
                        <dl>{details.map(([key, value]) => <div key={key}><dt>{stageLabel(key)}</dt><dd>{String(value)}</dd></div>)}</dl></details>}
                    </td>
                  </tr>;
                })}</tbody>
              </table>
              {!loading && !events.length && <p className="rl-empty">No matching events.</p>}
            </div>
            <footer className="rl-pager">
              <button type="button" className="btn btn--ghost btn--sm" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 100))}>Previous</button>
              <span>{rangeText(offset, events.length, total)}</span>
              <button type="button" className="btn btn--ghost btn--sm" disabled={offset + events.length >= total} onClick={() => setOffset(offset + 100)}>Next</button>
            </footer>
          </>}
        </section>
      </>}
    </div>
  </>;
}

function RunRow({ run, active, onPick }: { run: RunRecord; active: boolean; onPick: () => void }) {
  const status = runStatus(run);
  return <tr className={active ? "is-active" : undefined}>
    <td><Pill tone={status.tone}>{status.label}</Pill></td>
    <td><button type="button" className="rl-rowbutton" aria-current={active} onClick={onPick}>{run.name}</button></td>
    <td className="rl-nowrap">{formatDateTime(run.started_at)}</td>
    <td className="rl-nowrap">{durationText(run.started_at, run.finished_at)}</td>
    <td>{statusLabel(run.profile)}</td>
  </tr>;
}

function SavedResults({ runId, revision }: { runId: string; revision: number }) {
  const [report, setReport] = useState<PartialRunReport | null>(null);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState("");
  const [only, setOnly] = useState("");
  useEffect(() => {
    let active = true;
    let pending = false;
    setReport(null);
    setError("");
    const load = async () => {
      if (pending) return;
      pending = true;
      try {
        const data = await api.runResults(runId, offset);
        if (active) { setReport(data); setError(""); }
      } catch (err) { if (active) setError(String(err)); }
      finally { pending = false; }
    };
    void load();
    const timer = window.setInterval(() => { void load(); }, 3000);
    return () => { active = false; window.clearInterval(timer); };
  }, [runId, offset, revision]);

  const counts = report ? statusCounts(report.counts) : [];
  const rows = report ? report.results.filter((result) => !only || result.status === only) : [];

  return <section className="rl-card" aria-label="Saved check results">
    <header className="rl-card__head">
      <h2>Saved check results</h2>
      {report && <span className="rl-card__meta">{report.total.toLocaleString("en-US")} checks · {statusLabel(report.state)}</span>}
    </header>
    {error ? <p role="alert" className="rl-note rl-note--bad">Saved results unavailable: {error}</p> : !report ? <p role="status" className="rl-note">Loading saved results…</p> : <>
      {!report.coverage_complete && <p role="status" className="rl-note rl-note--warn">Incomplete validation. Saved checks are not an overall validation result.</p>}
      {report.error && <p className="rl-note rl-note--bad">Execution error: {report.error}</p>}
      {counts.length > 0
        ? <div className="rl-stats">{counts.map((count) => <button type="button" key={count.status} className={`rl-stat rl-stat--${count.tone}`} aria-pressed={only === count.status}
            title={`Show only ${count.label.toLowerCase()} checks`} onClick={() => setOnly(only === count.status ? "" : count.status)}>
            <span>{count.label}</span><strong>{count.count.toLocaleString("en-US")}</strong></button>)}</div>
        : <p className="rl-note">No completed checks saved.</p>}
      {report.stages.length > 0 && <ul className="rl-stages" aria-label="Stages">{report.stages.map(({ stage, status }) =>
        <li key={stage}><span>{stageLabel(stage)}</span><Pill tone={status === "completed" ? "pass" : status === "failed" ? "fail" : status === "running" ? "info" : "neutral"}>{statusLabel(status)}</Pill></li>)}</ul>}
      <div className="rl-scroll" tabIndex={0} role="region" aria-label="Check results">
        <table className="rl-table">
          <thead><tr><th>Status</th><th>Check</th><th>Source → Target</th><th>Message</th></tr></thead>
          <tbody>{rows.map((result) => <tr key={JSON.stringify([result.check_id, result.category, result.source_object, result.target_object])}>
            <td><Pill tone={statusTone(result.status)}>{statusLabel(result.status)}</Pill></td>
            <td className="rl-mono">{result.check_id}</td>
            <td>{result.source_object || "—"} <span className="rl-arrow" aria-hidden="true">→</span> {result.target_object || "—"}</td>
            <td>{result.message || "—"}
              <details className="rl-details"><summary>Check evidence</summary><pre>{JSON.stringify(result, null, 2)}</pre></details></td>
          </tr>)}</tbody>
        </table>
        {!rows.length && <p className="rl-empty">{only ? "No checks with this status on this page." : "No checks saved yet."}</p>}
      </div>
      <footer className="rl-pager">
        <button type="button" className="btn btn--ghost btn--sm" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 100))}>Previous</button>
        <span>{rangeText(offset, report.results.length, report.total)}</span>
        <button type="button" className="btn btn--ghost btn--sm" disabled={offset + report.results.length >= report.total} onClick={() => setOffset(offset + 100)}>Next</button>
      </footer>
    </>}
  </section>;
}
