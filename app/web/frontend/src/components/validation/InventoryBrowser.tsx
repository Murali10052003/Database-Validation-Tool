import { useState } from "react";
import { Archive, RefreshCw, RotateCcw, Save } from "lucide-react";
import { api } from "../../api/client";
import type { MigrationRequest, PlanResponse } from "../../api/types";
import { useToast } from "../../state/ToastContext";
import { rerunFields } from "./fullDataMode";

type SearchResult = Awaited<ReturnType<typeof api.inventorySearch>>;

export function InventoryBrowser({ request, onLoad }: {request: MigrationRequest; onLoad: (plan: PlanResponse, request: MigrationRequest) => boolean}) {
  const [data, setData] = useState<SearchResult | null>(null);
  const [mappingId, setMappingId] = useState("");
  const [busy, setBusy] = useState(false);
  const { push } = useToast();
  async function action(work: () => Promise<void>) {
    setBusy(true);
    try { await work(); } catch (reason) { push(String(reason), "error"); }
    finally { setBusy(false); }
  }
  async function load(payload: MigrationRequest) {
    const plan = await api.inventoryPlan(payload);
    if (onLoad(plan, payload)) push("Saved mapping loaded; no database discovery was run", "success");
  }
  return <details className="workflow-details">
    <summary>Saved mappings and previous runs</summary>
    <fieldset disabled={busy} className="workflow-fields">
      <div className="scope-actions">
        <button className="btn btn--secondary btn--sm" type="button" onClick={() => void action(async () => {
          const found = await api.inventorySearch(request); setData(found);
          setMappingId(found.mappings[0]?.id || "");
        })}><RefreshCw size={15} />Find saved mappings</button>
        <button className="btn btn--secondary btn--sm" type="button" onClick={() => void action(async () => { const result = await api.backupCatalog(); push(`Catalog backup created: ${result.filename}`, "success"); })}><Save size={15} />Back up catalog</button>
      </div>
      {data && <>
        <div className="scope-fields">
          <label className="field"><span className="field__label">Mapping version</span><select className="input" value={mappingId} onChange={event => setMappingId(event.target.value)}><option value="">Select mapping version</option>{data.mappings.map(item => <option key={item.id} value={item.id}>{new Date(item.created_at).toLocaleString()} / {item.id.slice(0, 8)}</option>)}</select><span className="field__hint">Each mapping version includes its matching source and target inventories.</span></label>
        </div>
        <button className="btn btn--secondary btn--sm" type="button" disabled={!mappingId} onClick={() => void action(async () => {
          const mapping = data.mappings.find(item => item.id === mappingId);
          if (!mapping) throw new Error("The selected mapping version is no longer available.");
          await load({...request, source_inventory_id: mapping.source_inventory, target_inventory_id: mapping.target_inventory, mapping_version_id: mapping.id, mapping: mapping.payload, discovery_mode: "refresh"});
        })}><Archive size={15} />Load selected mapping</button>
        {!data.mappings.length ? <p>No saved mapping versions for these connections.</p> : null}
        {data.runs.map(run => <div className="workflow-section-heading" key={run.id}>
          <span>{run.report?.migration_name || run.id.slice(0, 12)} / {run.status} / {new Date(run.created_at).toLocaleString()}</span>
          <div className="scope-actions">{([false, true] as const).map(failedOnly => <button key={String(failedOnly)} className="btn btn--secondary btn--sm" type="button" disabled={!run.configuration.source_inventory_id || !run.configuration.target_inventory_id} onClick={() => void action(async () => {
            let included = run.configuration.mapping.included_objects || [];
            if (failedOnly) {
              included = [...new Set((run.report?.results || []).filter(result => ["FAIL", "ERROR"].includes(result.status)).map(result => result.source_object?.split(".").slice(0, 2).join(".")).filter((name): name is string => !!name))];
              if (!included.length) throw new Error("No source objects can be inferred from these failures. Use selected-object rerun.");
            }
            await load({...request, source_inventory_id: run.configuration.source_inventory_id, target_inventory_id: run.configuration.target_inventory_id, ...rerunFields(run.configuration.validation), mapping: {...run.configuration.mapping, included_objects: included}, discovery_mode: "refresh"});
          })}><RotateCcw size={15} />{failedOnly ? "Rerun failed objects" : "Rerun selected objects"}</button>)}</div>
        </div>)}
      </>}
    </fieldset>
  </details>;
}