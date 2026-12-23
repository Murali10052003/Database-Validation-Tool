import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, Search } from "lucide-react";
import type { ReportListItem } from "../api/types";
import { api } from "../api/client";
import { Topbar } from "../components/layout/Topbar";
import { RefreshIcon } from "../components/ui/icons";
import { statusLabel, statusTone } from "../components/validation/runLogsModel";
import { CANCELLED_REPORT_NOTE } from "../components/validation/runProgressModel";
import {
  filterReports, kindLabel, pageOfReports, passPercent, reportCounts, splitByKind, type ReportFilter,
  type ReportKind,
} from "../components/validation/reportsListModel";
import { formatDateTime, formatDuration } from "../utils/format";
import { useToast } from "../state/ToastContext";
import "../styles/run-logs.css";
import "../styles/reports-list.css";

const FILTERS: { id: ReportFilter; label: string; tone: string }[] = [
  { id: "all", label: "All reports", tone: "neutral" },
  { id: "FAIL", label: "Failed", tone: "fail" },
  { id: "WARNING", label: "Warnings", tone: "warning" },
  { id: "PASS", label: "Passed", tone: "pass" },
];

const SECTIONS: { kind: ReportKind; description: string; empty: string }[] = [
  { kind: "full_data", description: "Row-by-row comparison by primary key", empty: "No row-level data comparison reports yet." },
  { kind: "standard", description: "Structure and data checks chosen from a profile", empty: "No standard validation reports yet." },
];

export function ReportsPage() {
  const { push } = useToast();
  const [reports, setReports] = useState<ReportListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<ReportFilter>("all");

  const load = async () => {
    setLoading(true);
    try {
      setReports(await api.listReports());
    } catch (err) {
      push(err instanceof Error ? err.message : "Failed to load reports", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const counts = useMemo(() => reportCounts(reports), [reports]);
  const groups = useMemo(() => splitByKind(filterReports(reports, filter, query)), [reports, filter, query]);
  const totals = useMemo(() => splitByKind(reports), [reports]);

  return (
    <>
      <Topbar title="Reports" subtitle="Saved validation results" />
      <div className="page run-logs">
        <div className="rl-stats rl-stats--wide" role="group" aria-label="Filter by outcome">
          {FILTERS.map((item) => (
            <button type="button" key={item.id} className={`rl-stat rl-stat--${item.tone}`} aria-pressed={filter === item.id}
              onClick={() => setFilter(item.id)}>
              <span>{item.label}</span><strong>{counts[item.id].toLocaleString("en-US")}</strong>
            </button>
          ))}
        </div>

        <div className="rp-toolbar">
          <label className="rp-search">
            <Search size={15} aria-hidden="true" />
            <input className="input" type="search" aria-label="Search reports" placeholder="Search by name or id"
              value={query} onChange={(event) => setQuery(event.target.value)} />
          </label>
          <button type="button" className="rl-icon" title="Refresh reports" aria-label="Refresh reports" onClick={load}><RefreshIcon size={15} /></button>
        </div>

        {SECTIONS.map((section) => (
          <ReportsSection key={section.kind} kind={section.kind} description={section.description} empty={section.empty}
            rows={groups[section.kind]} total={totals[section.kind].length} loading={loading} resetKey={`${filter}|${query}`} />
        ))}
      </div>
    </>
  );
}

function ReportsSection({ kind, description, empty, rows, total, loading, resetKey }: {
  kind: ReportKind; description: string; empty: string; rows: ReportListItem[]; total: number; loading: boolean; resetKey: string;
}) {
  const [page, setPage] = useState(0);
  useEffect(() => { setPage(0); }, [resetKey]);
  const visible = pageOfReports(rows, page);
  const withProfile = kind === "standard";
  const title = kindLabel(kind);

  return (
    <section className="rl-card" aria-label={title}>
      <header className="rl-card__head">
        <h2>{title}</h2>
        <span className="rl-card__meta">{loading ? "Loading…" : total === rows.length ? `${total.toLocaleString("en-US")} reports` : `${rows.length.toLocaleString("en-US")} of ${total.toLocaleString("en-US")}`}</span>
        <span className="rp-desc">{description}</span>
      </header>
      <div className="rl-scroll" tabIndex={0} role="region" aria-label={`${title} reports`}>
        <table className={`rl-table rp-table${withProfile ? "" : " rp-table--narrow"}`}>
          <thead>
            <tr>
              <th>Status</th><th>Migration</th>{withProfile && <th>Profile</th>}<th>Checks passed</th><th>Failed</th><th>Warnings</th><th>Duration</th><th>Generated</th>
              <th><span className="rl-sr">Open</span></th>
            </tr>
          </thead>
          <tbody>
            {visible.rows.map((report) => {
              const percent = passPercent(report);
              return (
                <tr key={report.migration_id}>
                  <td><span className={`rl-pill rl-pill--${statusTone(report.overall_status)}`}>{statusLabel(report.overall_status)}</span>{report.cancelled && <> <span className="rl-pill rl-pill--neutral" title={CANCELLED_REPORT_NOTE}>Cancelled</span></>}</td>
                  <td>
                    <Link className="rp-name" to={`/reports/${report.migration_id}`}>{report.migration_name}</Link>
                    <div className="rp-id">{report.migration_id}</div>
                  </td>
                  {withProfile && <td>{statusLabel(report.profile)}</td>}
                  <td>
                    <div className="rp-bar" role="img" aria-label={`${percent}% passed`}><i style={{ width: `${percent}%` }} /></div>
                    <div className="rp-barlabel">{report.passed.toLocaleString("en-US")} of {report.total.toLocaleString("en-US")} · {percent}%</div>
                  </td>
                  <td className={report.failed ? "rp-bad" : "rp-zero"}>{report.failed}</td>
                  <td className={report.warning ? "rp-warn" : "rp-zero"}>{report.warning}</td>
                  <td className="rl-nowrap">{formatDuration(report.duration_ms)}</td>
                  <td className="rl-nowrap">{formatDateTime(report.generated_at)}</td>
                  <td><Link className="rp-open" to={`/reports/${report.migration_id}`} aria-label={`Open ${report.migration_name}`}><ArrowRight size={16} /></Link></td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {!loading && !rows.length && <p className="rl-empty">{total ? "No reports match these filters." : empty}</p>}
      </div>
      {visible.pages > 1 && (
        <footer className="rl-pager">
          <button type="button" className="btn btn--ghost btn--sm" disabled={visible.page === 0} onClick={() => setPage(visible.page - 1)}>Previous</button>
          <span>{visible.offset + 1}–{visible.offset + visible.rows.length} of {rows.length} · Page {visible.page + 1} of {visible.pages}</span>
          <button type="button" className="btn btn--ghost btn--sm" disabled={visible.page >= visible.pages - 1} onClick={() => setPage(visible.page + 1)}>Next</button>
        </footer>
      )}
    </section>
  );
}
