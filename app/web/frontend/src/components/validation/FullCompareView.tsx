// The details of one full-data table result, in plain words: what was found, and which rows have
// problems. Every number and text comes from fullCompareModel.ts. Only keys and column names are
// shown, never row values.

import { useState } from "react";
import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight, Download } from "lucide-react";
import type { ValidationResult } from "../../api/types";
import { StatusPill } from "./parts";
import {
  canDownloadMismatches, columnLabel, DEFAULT_PAGE_SIZE, differingColumnNames, filterProblems, isFiltered,
  keyHeaders, keyNote, limitNote, matchSummary, mismatchUrl, nextSort, NO_QUERY,
  omittedColumnsLine, PAGE_SIZES, pageOf, problemRows, problemSentence, problemTabs,
  showingLine, sortProblems, stoppedEarlyBanner, summaryStats, type ProblemQuery, type ProblemSort,
} from "./fullCompareModel";
import "../../styles/full-data.css";

interface Props {
  result: ValidationResult;
  runId?: string | null;
}

export function FullCompareView({ result, runId }: Props) {
  const [query, setQuery] = useState<ProblemQuery>(NO_QUERY);
  const [sort, setSort] = useState<ProblemSort | null>(null);
  const [page, setPage] = useState(0);
  const [size, setSize] = useState(DEFAULT_PAGE_SIZE);
  const detail = result.full_compare;
  if (!detail) return null;

  const table = result.source_object || result.target_object || result.check_id;
  const banner = stoppedEarlyBanner(detail);
  const omitted = omittedColumnsLine(detail);
  const bar = matchSummary(detail);
  const tabs = problemTabs(detail);
  const listed = problemRows(detail);
  const shown = sortProblems(filterProblems(listed, query), sort);
  const visible = pageOf(shown, page, size);
  const headers = keyHeaders(detail);
  const note = limitNote(detail, query.tab);
  const columnNames = differingColumnNames(listed);
  const download = canDownloadMismatches(detail, runId);
  const change = (next: Partial<ProblemQuery>) => { setQuery({ ...query, ...next }); setPage(0); };
  const sortHeader = (by: number | "problem", label: string) => (
    <th key={String(by)} aria-sort={sort?.by === by ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
      <button type="button" className="fdc-sort" onClick={() => setSort(nextSort(sort, by))}>
        {label}{sort?.by === by && <span aria-hidden="true">{sort.dir === 1 ? " ▲" : " ▼"}</span>}
      </button>
    </th>
  );

  return (
    <div className="fdc">
      <div className="fdc-title">
        <StatusPill status={result.status} />
        <h3 className="report-inspect__object">{table}</h3>
      </div>
      <p className="fdc-summary"><strong>{problemSentence(detail)}</strong></p>
      {banner && <p className="fdc-banner" role="alert">{banner}</p>}
      {omitted && <p className="fdc-note">{omitted}</p>}

      <div className="fdc-stats">
        {summaryStats(detail).map((stat) => (
          <div key={stat.label} className={`fdc-stat fdc-stat--${stat.tone}`}>
            <span>{stat.label}</span><strong>{stat.value.toLocaleString("en-US")}</strong>
          </div>
        ))}
      </div>
      {bar && (
        <div>
          <div className="fdc-bar" title="Share of source rows that match">
            <i className="fdc-bar__ok" style={{ width: `${bar.matchPercent}%` }} />
            <i className="fdc-bar__bad" style={{ width: `${bar.attentionPercent}%` }} />
          </div>
          <div className="fdc-barlabel"><span>{bar.left}</span><span>{bar.right}</span></div>
        </div>
      )}

      {tabs[0].count > 0 && (
        <section className="fdc-section">
          <h4>Rows with problems</h4>
          {keyNote(detail) && <p className="fdc-note">{keyNote(detail)}</p>}
          <div className="fdc-toolbar">
            <div className="fdc-tabs" role="group" aria-label="Show rows">
              {tabs.map((tab) => (
                <button type="button" key={tab.id} className="fdc-tab" aria-pressed={query.tab === tab.id}
                  onClick={() => change({ tab: tab.id })}>
                  {tab.label}<small>{tab.count.toLocaleString("en-US")}</small>
                </button>
              ))}
            </div>
            <div className="fdc-filters">
              <input className="input" type="search" aria-label="Find a key" placeholder="Find a key, e.g. 1004"
                value={query.search} onChange={(event) => change({ search: event.target.value })} />
              {columnNames.length > 0 && (
                <select className="input" aria-label="Filter by column" value={query.column}
                  onChange={(event) => change({ column: event.target.value })}>
                  <option value="">Any column</option>
                  {columnNames.map((name) => <option key={name}>{name}</option>)}
                </select>
              )}
            </div>
          </div>

          <div className="fdc-grid" tabIndex={0} role="region" aria-label="Rows with problems">
            {listed.length === 0 ? (
              <div className="fdc-empty">
                <strong>The list of rows was not saved for this check.</strong>
                {download
                  ? "This report was made before row lists were kept. Download the full list, or run the check again to see the rows here."
                  : "This report was made before row lists were kept. Run the check again to see the rows here."}
              </div>
            ) : shown.length === 0 ? (
              <div className="fdc-empty">
                <strong>No rows match these filters.</strong>Clear the search or choose “All”.
              </div>
            ) : (
              <table className="fdc-table">
                <thead>
                  <tr>
                    <th className="fdc-num">#</th>
                    {headers.map((name, index) => sortHeader(index, name))}
                    {sortHeader("problem", "Problem")}
                    <th>Columns that differ</th>
                  </tr>
                </thead>
                <tbody>
                  {visible.rows.map((row, index) => (
                    <tr key={`${visible.offset}-${index}`}>
                      <td className="fdc-num">{(visible.offset + index + 1).toLocaleString("en-US")}</td>
                      {headers.map((name, column) => <td key={name} className="fdc-key">{row.keys[column] ?? ""}</td>)}
                      <td><span className={`fdc-badge fdc-badge--${row.problem}`}>{row.label}</span></td>
                      <td>
                        {row.columns.length
                          ? row.columns.map((name) => <span key={name} className="fdc-col">{columnLabel(row, name)}</span>)
                          : <span className="fdc-dash">—</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          {note && <p className="fdc-note">{note}</p>}

          <div className="fdc-pager">
            <span role="status">{showingLine(visible, shown.length, isFiltered(query))}</span>
            <label className="fdc-pager__group">Rows per page
              <select className="input" value={size}
                onChange={(event) => { setSize(Number(event.target.value)); setPage(0); }}>
                {PAGE_SIZES.map((value) => <option key={value}>{value}</option>)}
              </select>
            </label>
            <span className="fdc-pager__group">
              <button type="button" className="report-icon" title="First page" aria-label="First page"
                disabled={visible.page === 0} onClick={() => setPage(0)}><ChevronsLeft size={16} /></button>
              <button type="button" className="report-icon" title="Previous page" aria-label="Previous page"
                disabled={visible.page === 0} onClick={() => setPage(visible.page - 1)}><ChevronLeft size={16} /></button>
              <label className="fdc-pager__group">Page
                <input key={visible.page} className="input fdc-pager__jump" type="number" min={1} max={visible.pages}
                  defaultValue={visible.page + 1} aria-label="Page number"
                  onBlur={(event) => setPage(Number(event.target.value) - 1)}
                  onKeyDown={(event) => { if (event.key === "Enter") setPage(Number(event.currentTarget.value) - 1); }} />
                of {visible.pages.toLocaleString("en-US")}
              </label>
              <button type="button" className="report-icon" title="Next page" aria-label="Next page"
                disabled={visible.page >= visible.pages - 1} onClick={() => setPage(visible.page + 1)}><ChevronRight size={16} /></button>
              <button type="button" className="report-icon" title="Last page" aria-label="Last page"
                disabled={visible.page >= visible.pages - 1} onClick={() => setPage(visible.pages - 1)}><ChevronsRight size={16} /></button>
            </span>
            {download && runId && (
              <a className="btn btn--secondary btn--sm" href={mismatchUrl(runId, table)} download>
                <Download size={14} />Download full list
              </a>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
