import { useEffect, useRef, useState } from "react";
import { ArrowDownLeft, ArrowUpRight, Check, Info, Pencil, Plus, Search, Trash2, X } from "lucide-react";
import type { ConnectionInput } from "../../api/types";
import { SOURCE_DB_TYPES, TARGET_DB_TYPES } from "../../data/dbTypes";
import { connectionStorageError, importLegacyConnections, legacyConnections, refreshConnections, deleteConnection, saveConnection, useSavedConnections, type SavedConnection } from "../../data/savedConnections";
import { useToast } from "../../state/ToastContext";
import { DatabaseIcon } from "../ui/icons";
import { ConnectionForm } from "./ConnectionForm";
import { connectionEngineNames, matchesConnection, visibleConnections } from "./savedConnectionModel";
import "../../styles/connections.css";

type Modal = { kind: "add" } | { kind: "details" | "rename" | "edit" | "delete"; connection: SavedConnection };
interface Props {
  source: Partial<ConnectionInput>;
  target: Partial<ConnectionInput>;
  // Called for every Source/Target click, including on the selected one, so the page can toggle.
  onSource: (connection: SavedConnection) => void;
  onTarget: (connection: SavedConnection) => void;
  onDelete: (connection: SavedConnection) => void;
}
const ignoreChange = () => {};
export const canBeTarget = (connection: SavedConnection) => TARGET_DB_TYPES.some(def => def.value === connection.type);

// Saved connections as a searchable table with Source / Target buttons, plus the add, edit,
// rename, details and delete dialogs. Used by Run validation (Step 1) and the Connections page.
export function SavedConnectionsPanel({ source, target, onSource, onTarget, onDelete }: Props) {
  const saved = useSavedConnections();
  const { push } = useToast();
  const [query, setQuery] = useState("");
  const [engine, setEngine] = useState("all");
  const [modal, setModal] = useState<Modal | null>(null);
  const [label, setLabel] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const addButton = useRef<HTMLButtonElement>(null);
  const visible = visibleConnections(saved, query, engine);

  useEffect(() => {
    if (modal && !dialog.current?.open) dialog.current?.showModal();
    if (!modal && dialog.current?.open) dialog.current.close();
  }, [modal]);

  function added() {
    setModal(null);
    setQuery("");
    setEngine("all");
  }

  return (
    <section className="connections connections--table" aria-label="Saved connections">
      {connectionStorageError() && <p role="alert">{connectionStorageError()} <button className="btn btn--secondary btn--sm" type="button" onClick={() => void refreshConnections()}>Retry</button></p>}
      {!!legacyConnections().length && <button className="btn btn--secondary btn--sm" type="button" onClick={async () => { try { await importLegacyConnections(); push("Browser profiles imported; browser copies retained", "success"); } catch (reason) { push(String(reason), "error"); } }}>Import browser connections</button>}
      <div className="connections__filters">
        <label className="connections__search"><Search size={16} /><input className="input" type="search" aria-label="Search saved connections" placeholder="Search name, host, database or user" value={query} onChange={event => setQuery(event.target.value)} /></label>
        <select className="input select" aria-label="Filter database engine" value={engine} onChange={event => setEngine(event.target.value)}><option value="all">All engines</option>{SOURCE_DB_TYPES.map(def => <option key={def.value} value={def.value}>{connectionEngineNames[def.value]}</option>)}</select>
        <span className="connections__result" role="status">Showing {visible.length} of {saved.length}</span>
        <button ref={addButton} className="btn btn--primary btn--sm" type="button" onClick={() => { setLabel(""); setModal({ kind: "add" }); }}><Plus size={16} />Add connection</button>
      </div>
      <div className="connections__table-wrap">
        <table className="connections__table">
          <thead><tr><th>Connection</th><th className="connections__wide">Host &amp; database</th><th className="connections__wide">Sign-in</th><th className="connections__use">Use as</th><th><span className="sr-only">Actions</span></th></tr></thead>
          <tbody>
            {visible.map(connection => {
              const isSource = matchesConnection(connection, source);
              const isTarget = matchesConnection(connection, target);
              const supportsTarget = canBeTarget(connection);
              const name = connectionEngineNames[connection.type];
              return <tr key={connection.id} className={isSource ? "is-source" : isTarget ? "is-target" : undefined}>
                <td><div className="connections__name"><span className={`conn-card__icon conn-card__icon--${connection.platform}`}><DatabaseIcon size={18} /></span><div><strong>{connection.label}</strong><span>{name}</span></div></div></td>
                <td className="connections__wide"><span className="connections__mono">{connection.host}{connection.port ? `:${connection.port}` : ""}</span><span className="connections__sub">{connection.type === "oracle" ? "Service" : "Database"} {connection.database || connection.service || "not specified"}</span></td>
                <td className="connections__wide">{connection.username}<span className="connections__sub">{connection.auth_method === "entra" ? "Microsoft Entra ID" : "Username & password"}{connection.ssl ? " · TLS" : ""}</span></td>
                <td className="connections__use"><div className="role-buttons" role="group" aria-label={`Use ${connection.label} as`}>
                  <button type="button" className="role-btn role-btn--source" aria-pressed={isSource} onClick={() => onSource(connection)}>{isSource ? <Check size={14} /> : <ArrowDownLeft size={14} />}Source</button>
                  <button type="button" className="role-btn role-btn--target" aria-pressed={isTarget} aria-disabled={!supportsTarget || undefined}
                    title={supportsTarget ? undefined : `${name} can only be used as a source`}
                    onClick={() => supportsTarget ? onTarget(connection) : push(`${connection.label} is ${name}, which can only be a source. Targets must be Azure PostgreSQL or Azure MySQL.`, "warning")}>
                    {isTarget ? <Check size={14} /> : <ArrowUpRight size={14} />}Target</button>
                </div></td>
                <td className="connections__actions">
                  <button type="button" className="connections-icon" title="Edit connection" aria-label={`Edit ${connection.label}`} onClick={() => { setLabel(connection.label); setModal({ kind: "edit", connection }); }}><Pencil size={16} /></button>
                  <button type="button" className="connections-icon" title="Connection details" aria-label={`Details for ${connection.label}`} onClick={() => setModal({ kind: "details", connection })}><Info size={17} /></button>
                  <button type="button" className="connections-icon" title="Delete connection" aria-label={`Delete ${connection.label}`} onClick={() => setModal({ kind: "delete", connection })}><Trash2 size={16} /></button>
                </td>
              </tr>;
            })}
          </tbody>
        </table>
        {!visible.length && <p className="connections__empty">{saved.length ? "No connections match your search." : "No saved connections yet. Add one to get started."}</p>}
      </div>
      <dialog ref={dialog} className="connections-dialog" aria-labelledby="connection-dialog-title" onCancel={() => setModal(null)} onClose={() => setModal(null)}>
        <header className="connections__head"><h2 id="connection-dialog-title">{modal?.kind === "add" ? "Add connection" : modal?.kind === "edit" ? "Edit connection" : modal?.kind === "delete" ? "Delete connection?" : modal?.kind === "rename" ? "Rename connection" : "Connection details"}</h2><button type="button" className="connections-icon" title="Close dialog" aria-label="Close dialog" onClick={() => setModal(null)}><X size={18} /></button></header>
        {modal?.kind === "edit" && <>
          <label className="field"><span className="field__label">Display name</span><input className="input" maxLength={40} value={label} onChange={event => setLabel(event.target.value)} /></label>
          <ConnectionForm key={modal.connection.id} title="Connection" dbTypes={SOURCE_DB_TYPES} check={null} onChange={ignoreChange} metadataOnly savedLabel={label} editingId={modal.connection.id} load={{ conn: modal.connection, nonce: 1 }} onSaved={connection => {
            if (matchesConnection(modal.connection, source)) onSource(connection);
            if (matchesConnection(modal.connection, target)) {
              if (TARGET_DB_TYPES.some(def => def.value === connection.type)) onTarget(connection);
              else onDelete(modal.connection);
            }
            added();
          }} />
        </>}
        {modal?.kind === "add" && <>
          <label className="field"><span className="field__label">Display name (optional)</span><input className="input" maxLength={40} value={label} onChange={event => setLabel(event.target.value)} /></label>
          <ConnectionForm title="Connection" dbTypes={SOURCE_DB_TYPES} check={null} onChange={ignoreChange} metadataOnly savedLabel={label} onSaved={added} />
        </>}
        {modal?.kind === "details" && <>
          <dl className="connections-dialog__details">{Object.entries({ Name: modal.connection.label, Engine: connectionEngineNames[modal.connection.type], Host: modal.connection.host, Port: modal.connection.port ?? "Default", Database: modal.connection.database || modal.connection.service || "Not specified", Account: modal.connection.username, Authentication: modal.connection.auth_method === "entra" ? "Entra ID" : "Password", TLS: modal.connection.ssl ? "Enabled" : "Disabled" }).map(([title, value]) => <div key={title}><dt>{title}</dt><dd>{value}</dd></div>)}</dl>
          <div className="connections-dialog__actions"><button type="button" className="btn btn--secondary btn--sm" onClick={() => { setLabel(modal.connection.label); setModal({ ...modal, kind: "rename" }); }}><Pencil size={16} />Rename</button></div>
        </>}
        {modal?.kind === "rename" && <form onSubmit={async event => { event.preventDefault(); if (!label.trim()) return; try { await saveConnection({ ...modal.connection, label: label.trim() }); setModal(null); push("Connection renamed", "success"); } catch (reason) { push(String(reason), "error"); } }}>
          <label className="field"><span className="field__label">Display name</span><input className="input" required maxLength={40} value={label} onChange={event => setLabel(event.target.value)} /></label>
          <div className="connections-dialog__actions"><button type="submit" className="btn btn--primary btn--sm" disabled={!label.trim()}>Save name</button></div>
        </form>}
        {modal?.kind === "delete" && <>
          <p>Delete the saved {connectionEngineNames[modal.connection.type]} profile for <strong>{modal.connection.host}</strong>?</p>
          {(matchesConnection(modal.connection, source) || matchesConnection(modal.connection, target)) && <p>The selected connection form will be cleared.</p>}
          <p>The database will not be deleted.</p>
          <div className="connections-dialog__actions"><button type="button" className="btn btn--secondary btn--sm" autoFocus onClick={() => setModal(null)}>Cancel</button><button type="button" className="btn btn--danger btn--sm" onClick={async () => { try { await deleteConnection(modal.connection.id); onDelete(modal.connection); setModal(null); addButton.current?.focus(); push("Saved connection deleted", "success"); } catch (reason) { push(String(reason), "error"); } }}><Trash2 size={16} />Delete connection</button></div>
        </>}
      </dialog>
    </section>
  );
}