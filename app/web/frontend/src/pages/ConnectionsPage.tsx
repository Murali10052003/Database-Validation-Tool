import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { ArrowDownLeft, ArrowRight, ArrowUpRight, KeyRound, ShieldCheck, X } from "lucide-react";
import type { ConnectionInput } from "../api/types";
import { Topbar } from "../components/layout/Topbar";
import { DatabaseIcon } from "../components/ui/icons";
import { SavedConnectionsPanel, canBeTarget } from "../components/validation/SavedConnectionsPanel";
import { connectionEngineNames } from "../components/validation/savedConnectionModel";
import { linkSearch, parseLink, pickDecision, type Side } from "../components/validation/workflowModel";
import { connectionsLoaded, useSavedConnections, type SavedConnection } from "../data/savedConnections";
import { useToast } from "../state/ToastContext";
import "../styles/connections-page.css";

const asInput = (connection?: SavedConnection): Partial<ConnectionInput> => connection ? {
  type: connection.type, host: connection.host, port: connection.port, database: connection.database ?? null,
  service: connection.service ?? null, username: connection.username, auth_method: connection.auth_method, ssl: connection.ssl,
} : {};

export function ConnectionsPage() {
  const saved = useSavedConnections();
  const { push } = useToast();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [selected, setSelected] = useState<Record<Side, string | null>>({ source: null, target: null });
  const [filled, setFilled] = useState<Side | null>(null);
  const preselected = useRef(false);
  const byId = (id: string | null) => saved.find(connection => connection.id === id);
  const source = byId(selected.source);
  const target = byId(selected.target);

  // Arriving from Run validation keeps its current selection (#/connections?source=<id>&target=<id>).
  useEffect(() => {
    if (preselected.current || !connectionsLoaded()) return;
    preselected.current = true;
    const link = parseLink(params, saved.map(connection => connection.id));
    setSelected({ source: link.source, target: link.target });
  }, [saved, params]);

  // A deleted connection disappears from its side.
  useEffect(() => {
    if (!connectionsLoaded()) return;
    setSelected(current => ({
      source: current.source && saved.some(c => c.id === current.source) ? current.source : null,
      target: current.target && saved.some(c => c.id === current.target) ? current.target : null,
    }));
  }, [saved]);

  const pick = (side: Side, connection: SavedConnection) => {
    const decision = pickDecision(side, connection.id, selected, canBeTarget(connection));
    if (decision.action === "reject") {
      const other = side === "source" ? "target" : "source";
      return push(`${connection.label} is already the ${other}. Source and target must be different connections.`, "warning");
    }
    if (decision.action === "clear") {
      setSelected(current => ({ ...current, [side]: null }));
      return push(`${connection.label} removed as ${side}.`, "info");
    }
    const previous = byId(selected[side]);
    setSelected(current => ({ ...current, [side]: connection.id }));
    setFilled(side);
    if (previous) push(`${side === "source" ? "Source" : "Target"} changed from ${previous.label} to ${connection.label}.`, "info");
  };

  const proceed = () => {
    if (!source || !target) return push(`Choose a ${!source && !target ? "source and a target" : !source ? "source" : "target"} first.`, "warning");
    navigate(`/run?${linkSearch(source.id, target.id, "connections")}&from=connections`);
  };

  return (
    <>
      <Topbar title="Connections" subtitle="Saved source and target databases" />
      <div className="page connections-page">
        <div className="connections-page__intro">
          <h2>Saved connections <span className="connections-page__count">{saved.length}</span></h2>
          <p>Click <b>Source</b> or <b>Target</b> on a row to fill in that side, then continue to Run validation.</p>
        </div>

        <section className="connection-slots" aria-label="Selected connections">
          <ConnectionSlot side="source" connection={source} flash={filled === "source"} onClear={() => setSelected(current => ({ ...current, source: null }))} />
          <span className="connection-slots__arrow" aria-hidden><ArrowRight size={18} /></span>
          <ConnectionSlot side="target" connection={target} flash={filled === "target"} onClear={() => setSelected(current => ({ ...current, target: null }))} />
        </section>

        <SavedConnectionsPanel source={asInput(source)} target={asInput(target)}
          onSource={connection => pick("source", connection)} onTarget={connection => pick("target", connection)}
          onDelete={connection => setSelected(current => ({
            source: current.source === connection.id ? null : current.source,
            target: current.target === connection.id ? null : current.target,
          }))} />
      </div>
      <footer className="connections-page__bar">
        <div className="connections-page__pair">
          {source ? <span className="pair-pill pair-pill--source">Source: {source.label}</span> : <span className="pair-pill">No source</span>}
          <ArrowRight size={15} aria-hidden />
          {target ? <span className="pair-pill pair-pill--target">Target: {target.label}</span> : <span className="pair-pill">No target</span>}
          {!(source && target) && <span className="connections-page__hint">Choose a source and a target to continue</span>}
        </div>
        <button type="button" className="btn btn--ghost btn--sm" onClick={() => setSelected({ source: null, target: null })}>Clear</button>
        <button type="button" className="btn btn--primary" aria-disabled={!(source && target)} onClick={proceed}><ArrowRight size={16} />Continue to Run validation</button>
      </footer>
    </>
  );
}

function ConnectionSlot({ side, connection, flash, onClear }: { side: Side; connection?: SavedConnection; flash: boolean; onClear: () => void }) {
  const title = side === "source" ? "Source" : "Target";
  if (!connection) {
    return <article className={`connection-slot connection-slot--${side} is-empty`}>
      <span className="connection-slot__empty-icon">{side === "source" ? <ArrowDownLeft size={20} /> : <ArrowUpRight size={20} />}</span>
      <p className="connection-slot__eyebrow">{title}</p>
      <h3>No {side} selected</h3>
      <p className="connection-slot__hint">Click <b>{title}</b> on a connection below and its details are filled in here.{side === "target" ? " Only Azure PostgreSQL and Azure MySQL can be targets." : ""}</p>
    </article>;
  }
  const entra = connection.auth_method === "entra";
  const rows: [string, string][] = [
    ["Database type", connectionEngineNames[connection.type]],
    ["Host", connection.host],
    ["Port", connection.port ? String(connection.port) : "Default"],
    [connection.type === "oracle" ? "Service name" : "Database", connection.database || connection.service || "Not specified"],
    [entra ? "Account" : "Username", connection.username],
    ["Authentication", entra ? "Microsoft Entra ID" : "Username & password"],
    ["TLS", connection.ssl ? "Enabled" : "Disabled"],
  ];
  return <article className={`connection-slot connection-slot--${side}${flash ? " is-filled" : ""}`} key={connection.id}>
    <header>
      <span className={`conn-card__icon conn-card__icon--${connection.platform}`}><DatabaseIcon size={18} /></span>
      <div><p className="connection-slot__eyebrow">{title}</p><h3>{connection.label}</h3></div>
      <button type="button" className="btn btn--ghost btn--sm" onClick={onClear} aria-label={`Clear ${side}`}><X size={15} />Clear</button>
    </header>
    <dl>{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <p className="connection-slot__note">{entra ? <ShieldCheck size={14} /> : <KeyRound size={14} />}{entra ? "Signs in with Microsoft Entra ID on the Run validation page." : "The password is entered on the Run validation page. It's never saved."}</p>
  </article>;
}
