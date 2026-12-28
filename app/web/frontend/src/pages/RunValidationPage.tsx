import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  ArrowDownLeft, ArrowLeft, ArrowRight, ArrowUpRight, Check, CircleCheck, CircleDashed, CircleX, Info, ListChecks, LoaderCircle,
  Lock, LockOpen, Pencil, Plug, ScanSearch, Settings2, SlidersHorizontal, TriangleAlert, X, type LucideIcon,
} from "lucide-react";
import type {
  ConnectionInput,
  DatabaseOption,
  EstimateResponse,
  KeyCheckTable,
  MigrationRequest,
  PlanProgress,
  PlanResponse,
  TestConnectionResponse,
  ValidationProfileName,
  ValidationCheck,
} from "../api/types";
import { api, ApiError } from "../api/client";
import { authorizeConnection, forgetAccount, initializeEntra, signedInAccount } from "../auth/entra";
import { SOURCE_DB_TYPES, TARGET_DB_TYPES } from "../data/dbTypes";
import { connectionsLoaded, useSavedConnections, type SavedConnection } from "../data/savedConnections";
import { SavedConnectionsPanel, canBeTarget } from "../components/validation/SavedConnectionsPanel";
import { connectionEngineNames, matchesConnection } from "../components/validation/savedConnectionModel";
import { hasSourceTables, isEmptySourceDiscoveryError, isOwnAddress, linkSearch, parseLink, pickDecision, runBadge, stepTone, stepUnlocked, unmatchedSourceTables, workflowStage, serverKey, awaitingDatabase, type Side, type StepId, type StepTone } from "../components/validation/workflowModel";
import { Button } from "../components/ui/Button";
import { Badge } from "../components/ui/Badge";
import { ConfirmDialog, type ConfirmContent } from "../components/ui/ConfirmDialog";
import { ConnectionForm } from "../components/validation/ConnectionForm";
import { DiscoveryPanel } from "../components/validation/DiscoveryPanel";
import { DiscoveryProgress } from "../components/validation/DiscoveryProgress";
import { SchemaMappingPanel } from "../components/validation/SchemaMappingPanel";
import { SchemaScopePanel } from "../components/validation/SchemaScopePanel";
import { ObjectScopePanel } from "../components/validation/ObjectScopePanel";
import { includedTables } from "../components/validation/scopeReview";
import { InventoryBrowser } from "../components/validation/InventoryBrowser";
import { ProfileSelector } from "../components/validation/ProfileSelector";
import { EstimateSection } from "../components/validation/EstimateSection";
import { KeyCheckDialog } from "../components/validation/KeyCheckDialog";
import { grandTotalLine, needsKeyDialog, toggleAllowed } from "../components/validation/fullDataProgress";
import { DEFAULT_WORKER_SETTINGS, FULL_DATA_PAIR_REASON, RESUME_LABEL, canResumeRun, fullDataPairNotice, fullDataPairSupported, reviewSummary, runFields, selectionIsValid, selectionSummary, workerSettingsOf, type WorkerSettings } from "../components/validation/fullDataMode";
import { metadataMode, offeredChecks, parseObjects, planScope, presetChecks, schemaMapping, scopeReady, suggestTargetSchemas } from "../components/validation/validationSelection";
import { CANCEL_RUN_LABEL } from "../components/validation/runProgressModel";
import { PlayIcon } from "../components/ui/icons";
import { useToast } from "../state/ToastContext";
import { useActivity } from "../state/ActivityContext";
import { useSettings } from "../state/SettingsContext";
import { useWorkflowStatus } from "../state/WorkflowStatusContext";
import { useActiveRun } from "../state/ActiveRunContext";
import "../styles/run-workflow.css";

type ConnTab = "saved" | "details";
interface Notice { id: number; tone: "info" | "warning" | "danger"; title: string; text: string; side?: Side }
interface MappingState {
  schemaMap: Record<string, string>; tableMap: Record<string, string>; columnMap: Record<string, string>;
  typeOverrides: Record<string, string>; included: string; excluded: string; allObjects: boolean;
}

const STEP_TITLES: Record<StepId, string> = { connections: "Connections", discovery: "Discovery & scope", review: "Review & validate" };
const TONE_LABEL: Record<StepTone, string> = { done: "Completed", progress: "In progress", warn: "Unsaved changes", locked: "Locked", ready: "Ready" };
const EMPTY_SOURCE_TITLE = "No source objects or tables were discovered";
const EMPTY_SOURCE_GUIDANCE = "Check the source schema selection and read permissions, then run discovery again.";
let noticeId = 1;

// The last address this page wrote, kept per browser tab, tells a refresh from a link sent by someone.
const OWN_ADDRESS_KEY = "mv.run.address";
const readOwnAddress = () => { try { return sessionStorage.getItem(OWN_ADDRESS_KEY); } catch { return null; } };
const writeOwnAddress = (value: string) => { try { sessionStorage.setItem(OWN_ADDRESS_KEY, value); } catch { /* storage unavailable: the notice may show again */ } };
const navigationType = () => (performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined)?.type ?? null;

export function RunValidationPage() {
  const { push } = useToast();
  const { log } = useActivity();
  const { settings } = useSettings();
  const { setRunBadge, setLeaveGuard } = useWorkflowStatus();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const initialParams = useRef(params);
  const saved = useSavedConnections();
  const [connTab, setConnTab] = useState<ConnTab>("details");
  const [notices, setNotices] = useState<Notice[]>([]);
  // The "connections not tested" warning stays hidden until the user tries to continue.
  const [gateTried, setGateTried] = useState(false);
  const [confirm, setConfirm] = useState<ConfirmContent | null>(null);
  // Tables the user agreed to compare although their key has no index, and the pre-run key check dialog.
  const [allowUnindexed, setAllowUnindexed] = useState<string[]>([]);
  const [keyDialog, setKeyDialog] = useState<KeyCheckTable[] | null>(null);
  const [savedMappingKey, setSavedMappingKey] = useState<string | null>(null);
  const savedMappingValues = useRef<MappingState | null>(null);
  const savingMapping = useRef(false);
  const [connectionsUnlocked, setConnectionsUnlocked] = useState(false);
  const discoveryId = useRef<string | null>(null);
  const linkApplied = useRef(false);

  const [source, setSource] = useState<Partial<ConnectionInput>>({});
  const [target, setTarget] = useState<Partial<ConnectionInput>>({});
  const [sourceLoad, setSourceLoad] = useState<{ conn: SavedConnection; nonce: number } | null>(null);
  const [targetLoad, setTargetLoad] = useState<{ conn: SavedConnection; nonce: number } | null>(null);
  const [checks, setChecks] = useState<Partial<TestConnectionResponse>>({});
  // Databases of each tested PostgreSQL server, shown only while that form still points at it.
  const [databaseLists, setDatabaseLists] = useState<Partial<Record<Side, { server: string; databases: DatabaseOption[]; picked?: string }>>>({});
  const retestSide = useRef<Side | null>(null);
  const [plan, setPlan] = useState<PlanResponse | null>(null);
  const [emptySourceDiscovery, setEmptySourceDiscovery] = useState(false);
  const discoverySections = useRef<HTMLFieldSetElement>(null);
  const [loadedPlanVersion, setLoadedPlanVersion] = useState(0);

  useEffect(() => {
    if (loadedPlanVersion > 0) {
      discoverySections.current?.querySelectorAll("details").forEach(section => {
        section.open = true;
      });
    }
  }, [loadedPlanVersion]);
  const [schemaMap, setSchemaMap] = useState<Record<string, string>>({});
  const [tableMap, setTableMap] = useState<Record<string, string>>({});
  const [columnMap, setColumnMap] = useState<Record<string, string>>({});
  const [typeOverrides, setTypeOverrides] = useState<Record<string, string>>({});
  const [profile, setProfile] = useState<ValidationProfileName>(settings.validationMode);
  const [selectedChecks, setSelectedChecks] = useState<ValidationCheck[]>(() => presetChecks(settings.validationMode));
  // The full data comparison is one of the checks: when on, the run also compares every row.
  const [rowComparison, setRowComparison] = useState(false);
  const fullData = rowComparison;
  const [estimate, setEstimate] = useState<EstimateResponse | null>(null);
  const [estimateError, setEstimateError] = useState("");
  const [name, setName] = useState("Ad-hoc migration");
  const [included, setIncluded] = useState("");
  const [excluded, setExcluded] = useState("");
  const [allObjects, setAllObjects] = useState(true);
  const [discoveryMode, setDiscoveryMode] = useState<"full" | "refresh" | "reuse">("full");
  const [mappingVersion, setMappingVersion] = useState<string | null>(null);
  const [sourceSchemas, setSourceSchemas] = useState<string[]>([]);
  const [targetSchemas, setTargetSchemas] = useState<string[]>([]);
  const [sourceAvailable, setSourceAvailable] = useState<string[] | null>(null);
  const [targetAvailable, setTargetAvailable] = useState<string[] | null>(null);
  const [step, setStep] = useState<StepId>("connections");
  const { progress, report, runId, runEndState, runFullData, cancelling, estimating, estimateValidation, start: startRun_, openResults, askCancel, setResume } = useActiveRun();
  const [workers, setWorkers] = useState<WorkerSettings>(DEFAULT_WORKER_SETTINGS);

  const [busy, setBusy] = useState<null | "test-source" | "test-target" | "schemas-source" | "schemas-target" | "discover" | "mapping" | "validate">(null);
  const [discoveryProgress, setDiscoveryProgress] = useState<PlanProgress | null>(null);

  const clearPlan = useCallback(() => {
    setPlan(null);
    setEmptySourceDiscovery(false);
    setSchemaMap({});
    setTableMap({});
    setColumnMap({});
    setTypeOverrides({});
    setIncluded("");
    setExcluded("");
    setAllObjects(true);
    setDiscoveryMode("full");
    setMappingVersion(null);
    setSavedMappingKey(null);
    savedMappingValues.current = null;
  }, []);
  const invalidate = useCallback(() => {
    clearPlan();
    setSourceSchemas([]);
    setTargetSchemas([]);
    setSourceAvailable(null);
    setTargetAvailable(null);
  }, [clearPlan]);
  const onSource = useCallback((connection: Partial<ConnectionInput>) => { setSource(connection); setChecks(current => ({...current, source: undefined})); invalidate(); }, [invalidate]);
  const onTarget = useCallback((connection: Partial<ConnectionInput>) => { setTarget(connection); setChecks(current => ({...current, target: undefined})); invalidate(); }, [invalidate]);
  useEffect(() => { void initializeEntra(); }, []);
  const onSchemaMap = useCallback((m: Record<string, string>) => setSchemaMap(m), []);

  const [sourceReset, setSourceReset] = useState(0);
  const [targetReset, setTargetReset] = useState(0);
  const clearSource = () => { setSourceLoad(null); setSourceReset(value => value + 1); onSource({}); };
  const clearTarget = () => { setTargetLoad(null); setTargetReset(value => value + 1); onTarget({}); };
  const loadNonce = useRef(0);
  // Fills a side's connection form from a saved connection (the form then reports the change).
  const loadSaved = (side: Side, conn: SavedConnection) =>
    (side === "source" ? setSourceLoad : setTargetLoad)({ conn, nonce: ++loadNonce.current });

  const basePayload = (): MigrationRequest => ({
    source,
    target,
    profile,
    discovery_mode: discoveryMode,
    source_inventory_id: plan?.source_inventory_id,
    target_inventory_id: plan?.target_inventory_id,
    mapping_version_id: mappingVersion,
    source_schemas: sourceSchemas.length ? sourceSchemas : undefined,
    target_schemas: targetSchemas.length ? targetSchemas : undefined,
  });

  const mappingPayload = () => ({schemas: schemaMap, tables: tableMap, columns: columnMap, type_overrides: typeOverrides, included_objects: allObjects ? [] : parseObjects(included), excluded_objects: parseObjects(excluded)});
  const showDiscoveryError = (message: string, emptySource = false) => setConfirm({
    tone: "danger",
    title: emptySource ? "No source tables found" : "Discovery failed",
    lead: emptySource
      ? "The selected source schemas may be empty or unreadable."
      : undefined,
    body: <>
      {!emptySource && <p>{message}</p>}
      <dl>
        <dt>Source schemas</dt><dd>{sourceSchemas.join(", ") || "Not selected"}</dd>
        <dt>Target schemas</dt><dd>{targetSchemas.join(", ") || "Not selected"}</dd>
      </dl>
      <p>Choose readable schemas or ask your database administrator for read access, then retry.</p>
    </>,
    actions: [{ label: "Review schemas", variant: "primary", onClick: () => setStep("discovery") }],
  });
  const reportEmptySource = (message = `${EMPTY_SOURCE_TITLE}. ${EMPTY_SOURCE_GUIDANCE}`) => {
    setEmptySourceDiscovery(true);
    showDiscoveryError(message, true);
    log("error", "discover", message);
  };
  const loadPlan = (data: PlanResponse, payload?: MigrationRequest) => {
    if (!hasSourceTables(data)) {
      clearPlan();
      setStep("discovery");
      reportEmptySource();
      return false;
    }
    setEmptySourceDiscovery(false);
    setLoadedPlanVersion(version => version + 1);
    const mapping = payload?.mapping || data.saved_mapping;
    setPlan(data);
    setSchemaMap(schemaMapping(data, mapping?.schemas));
    setTableMap(mapping?.tables || {});
    setColumnMap(mapping?.columns || {});
    setTypeOverrides(mapping?.type_overrides || {});
    setIncluded((mapping?.included_objects || []).join(", "));
    setExcluded((mapping?.excluded_objects || []).join(", "));
    setAllObjects(!mapping?.included_objects?.length);
    setMappingVersion(payload?.mapping_version_id || data.mapping_version_id || null);
    const scope = planScope(data);
    setSourceSchemas(scope.source);
    setTargetSchemas(scope.target);
    setDiscoveryMode(metadataMode(data));
    if (payload?.mode === "full_data") {
      setRowComparison(true);
      setSelectedChecks([]);
      setProfile("custom");
      setWorkers(workerSettingsOf({ mode: "full_data", full_compare: payload.full_compare }));
    } else if (payload?.selected_checks) {
      setRowComparison(payload.include_row_comparison === true);
      setSelectedChecks(offeredChecks(payload.selected_checks));
      // The Full preset is no longer offered: a run saved with it reopens as a custom selection.
      setProfile(payload.profile === "full" ? "custom" : payload.profile);
      if (payload.include_row_comparison) setWorkers(workerSettingsOf({ mode: "standard", full_compare: payload.full_compare }));
    }
    setStep("discovery");
    return true;
  };

  async function run<T>(kind: "test-source" | "test-target" | "schemas-source" | "schemas-target" | "discover" | "mapping" | "validate", fn: () => Promise<T>) {
    setBusy(kind);
    try {
      return await fn();
    } catch (err) {
      const message = err instanceof ApiError ? err.message : String(err);
      push(message, "error");
      log("error", "run", message);
      throw err;
    } finally {
      setBusy(null);
    }
  }

  // interactive = false re-tests with the account already signed in (no sign-in popup).
  const testConnection = (side: "source" | "target", interactive = true) =>
    run(`test-${side}`, async () => {
      const connection = side === "source" ? source : target;
      setChecks(current => ({ ...current, [side]: undefined }));
      if (!connection.host || !connection.username) throw new Error("Enter the database host and username before testing.");
      try {
        const authorized = await authorizeConnection(connection, interactive);
        const result = await api.testSingleConnection(authorized);
        // Listed before the result is applied, so Continue never unlocks ahead of the dropdown.
        if (result.success && connection.type === "azure_postgresql" && databaseLists[side]?.server !== serverKey(connection)) {
          try {
            const { databases } = await api.listDatabases(authorized);
            setDatabaseLists(current => ({ ...current, [side]: { server: serverKey(connection), databases } }));
          } catch (error) {
            push(`Connected, but the databases couldn't be listed: ${error instanceof Error ? error.message : error}`, "warning");
          }
        }
        setChecks(current => ({ ...current, [side]: result }));
        push(`${side === "source" ? "Source" : "Target"} connection test complete`, result.success ? "success" : "error");
        log(result.success ? "success" : "warning", "connect", `${side}: ${result.success ? "OK" : "FAIL"}`);
      } catch (error) {
        if (connection.type) setChecks(current => ({ ...current, [side]: {
          success: false, database_type: connection.type!, error: error instanceof Error ? error.message : "Connection test failed.",
        } }));
        throw error;
      }
    }).catch(() => {});

  // A database picked from the dropdown is a new connection: test it straight away.
  useEffect(() => {
    const side = retestSide.current;
    if (!side) return;
    retestSide.current = null;
    void testConnection(side, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, target]);

  const pickDatabase = (side: Side, name: string) => {
    setDatabaseLists(current => current[side] ? { ...current, [side]: { ...current[side]!, picked: name } } : current);
    // The same database is already tested; another one is a new connection to test.
    retestSide.current = name !== (side === "source" ? source : target).database ? side : null;
  };
  const forgetDatabases = (side: Side) => setDatabaseLists(current => ({ ...current, [side]: undefined }));

  // Unlocks the fields again; the next test lists the databases afresh.
  const editConnection = (side: Side) => {
    forgetDatabases(side);
    setChecks(current => ({ ...current, [side]: undefined }));
    invalidate();
  };

  const disconnectAccount = (side: "source" | "target") => {
    forgetAccount(side === "source" ? source : target);
    forgetDatabases(side);
    setChecks(current => ({ ...current, [side]: undefined }));
    invalidate();
  };

  const databaseProps = (side: Side) => {
    const list = databaseLists[side];
    return {
      databases: list && list.server === serverKey(side === "source" ? source : target) ? list.databases : undefined,
      pickedDatabase: list?.picked,
      onDatabasePicked: (name: string) => pickDatabase(side, name),
      onEdit: () => editConnection(side),
    };
  };

  const loadSchemas = (side: "source" | "target") =>
    run(`schemas-${side}`, async () => {
      const connection = side === "source" ? source : target;
      if (!connection.host || !connection.username) throw new Error("Enter the database host and username before loading schemas.");
      const result = await api.listSchemas(await authorizeConnection(connection));
      (side === "source" ? setSourceAvailable : setTargetAvailable)(result.schemas);
      push(`${result.schemas.length} ${side} schemas available`, "success");
      log("success", "discover", `${side}: ${result.schemas.length} schemas listed`);
    }).catch(() => {});

  const changeScope = (side: "source" | "target", selected: string[]) => {
    (side === "source" ? setSourceSchemas : setTargetSchemas)(selected);
    clearPlan();
  };

  const discover = () =>
    run("discover", async () => {
      if (!scopeReady(sourceSchemas, targetSchemas)) throw new Error("Select at least one source schema and one target schema before Discover & match.");
      clearPlan();
      const progressId = crypto.randomUUID().replace(/-/g, "");
      discoveryId.current = progressId;
      let active = true;
      setDiscoveryProgress({ state: "running", percent: 0, stage: "Starting discovery" });
      const timer = window.setInterval(() => {
        api.planProgress(progressId).then(snapshot => { if (active && snapshot.state === "running") setDiscoveryProgress(snapshot); }).catch(() => {});
      }, 700);
      try {
        const data = await api.plan({ ...basePayload(), mapping: {} }, progressId);
        if (!loadPlan(data)) return;
        push("Discovery complete. Continue to review when you're ready.", "success");
        log("success", "discover", `${data.source.tables} source · ${data.target.tables} target tables · ${data.schema_matches.length} schema matches`);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          push("Discovery cancelled", "warning");
          log("warning", "discover", "Discovery cancelled by the user");
          return;
        }
        if (err instanceof ApiError && isEmptySourceDiscoveryError(err)) {
          reportEmptySource(err.message);
          return;
        }
        showDiscoveryError(err instanceof Error ? err.message : String(err));
        throw err;
      } finally {
        active = false;
        discoveryId.current = null;
        window.clearInterval(timer);
        setDiscoveryProgress(null);
      }
    }).catch(() => {});

  const cancelDiscovery = async () => {
    const id = discoveryId.current;
    if (!id) return;
    setDiscoveryProgress(current => current ? { ...current, stage: "Cancelling…" } : current);
    await api.cancelPlan(id).catch(() => {});
  };

  // The mapping as submitted with a run (and with an estimate): trimmed table names, object scope.
  const runMapping = () => ({ ...mappingPayload(), tables: Object.fromEntries(Object.entries(tableMap).map(([key, value]) => [key, value.trim()])), included_objects: allObjects ? [] : parseObjects(included), excluded_objects: parseObjects(excluded) });

  // Any change to the selection or the run settings makes an earlier estimate stale.
  useEffect(() => { setEstimate(null); setEstimateError(""); setAllowUnindexed([]); }, [rowComparison, selectedChecks, plan, schemaMap, tableMap, included, excluded, allObjects, workers, sourceSchemas, targetSchemas]);

  const estimateRun = async () => {
    setEstimateError("");
    try {
      setEstimate(await estimateValidation({ name: name.trim() || "Ad-hoc migration", ...basePayload(), ...runFields(rowComparison, profile, selectedChecks, workers), mapping: runMapping() }));
    } catch (err) {
      setEstimate(null);
      setEstimateError(err instanceof ApiError ? err.message : "The estimate could not be computed.");
    }
  };

  const runPayload = (allow: string[] = allowUnindexed) => ({
    name: name.trim() || "Ad-hoc migration",
    ...basePayload(),
    ...runFields(fullData, profile, selectedChecks, workers, allow),
    mapping: runMapping(),
  });

  // Starts a background run (new or resumed); the app-wide run tracker follows it, also on other pages.
  // A refused resume keeps the previous run (and its Resume button) instead of replacing it.
  const launch = (full: boolean, submit: (executionId: string) => Promise<{ run_id: string }>, resumeOf?: { runId: string; state: string | null }) =>
    run("validate", () => startRun_(full, submit, resumeOf)).catch(() => {});

  const startNow = (allow: string[]) => launch(fullData, (executionId) => api.submitValidation(runPayload(allow), executionId));
  // A run that compares every row and was not estimated first checks the keys (metadata only) before
  // it starts: a dialog appears only if some table has a key without an index. A failed check does
  // not stop the run: the server enforces the rule anyway.
  const validate = async () => {
    if (fullData && !estimate) {
      const checked = await run("validate", () => api.keyCheck({ name: name.trim() || "Ad-hoc migration", ...basePayload(), ...runFields(rowComparison, profile, selectedChecks, workers), mapping: runMapping() })).catch(() => null);
      if (checked && needsKeyDialog(checked.tables)) return setKeyDialog(checked.tables);
    }
    return startNow(allowUnindexed);
  };

  const proceedAfterKeyCheck = (allow: string[]) => {
    setKeyDialog(null);
    setAllowUnindexed(allow);
    void startNow(allow);
  };

  const resumeInterrupted = () => {
    const previous = runId;
    if (!previous) return Promise.resolve();
    const payload = { name: name.trim() || "Ad-hoc migration", ...basePayload(), ...runFields(true, profile, selectedChecks, workers, allowUnindexed), mapping: runMapping() };
    return launch(true, (executionId) => api.resumeRun(previous, payload, executionId), { runId: previous, state: runEndState });
  };

  const awaitingSides = (["source", "target"] as const).filter(side => !!checks[side]?.success && awaitingDatabase(databaseLists[side] ?? null, side === "source" ? source : target));
  const connected = !!checks.source?.success && !!checks.target?.success && !awaitingSides.length;
  const onlyDatabaseMissing = !!checks.source?.success && !!checks.target?.success && !!awaitingSides.length;
  const databasePrompt = `Select a ${awaitingSides.join(" and ")} database`;
  const discovered = hasSourceTables(plan);
  const canDiscover = connected && scopeReady(sourceSchemas, targetSchemas);
  const hasObjects = allObjects || parseObjects(included).length > 0;
  const hasMappedSchemas = Object.values(schemaMap).some(target => target.trim());
  const pairBlocked = fullData && !fullDataPairSupported(source.type, target.type);
  // Changing the connections to an unsupported pair switches the full data comparison off.
  useEffect(() => { if (pairBlocked) setRowComparison(false); }, [pairBlocked]);
  const canValidate = connected && discovered && hasMappedSchemas && hasObjects && selectionIsValid(fullData, selectedChecks.length) && !pairBlocked && !busy && !progress.running && !estimating;
  const canResume = canResumeRun({ fullData: runFullData, runId, running: progress.running, runState: runEndState }) && connected && discovered && !busy && !estimating && fullDataPairSupported(source.type, target.type);
  // The shared progress window offers Resume only while this page, which holds the passwords, is open.
  const resumeRef = useRef(resumeInterrupted);
  resumeRef.current = resumeInterrupted;
  useEffect(() => {
    setResume(canResume ? () => { void resumeRef.current(); } : null);
    return () => setResume(null);
  }, [canResume, setResume]);
  const describeConnection = (connection: Partial<ConnectionInput>) => connection.host ? `${connection.type ? connectionEngineNames[connection.type] : ""} / ${connection.database || connection.service || connection.host}` : "Not configured";
  const selectedTables = useMemo(() => plan ? includedTables(plan, {
    all: allObjects, included: parseObjects(included), excluded: parseObjects(excluded),
  }, schemaMap) : [], [plan, allObjects, included, excluded, schemaMap]);
  const excludedCount = parseObjects(excluded).length;
  const scopeSummary = allObjects
    ? (excludedCount ? `All objects except ${excludedCount}` : "All objects")
    : `${parseObjects(included).length} included objects${excludedCount ? `, ${excludedCount} excluded` : ""}`;
  const schemaScopeLabel = (names: string[]) => names.length ? names.join(", ") : "Not selected";

  // Unsaved mapping changes: compared with the mapping as discovered or last saved.
  const mappingState = (): MappingState => ({ schemaMap, tableMap, columnMap, typeOverrides, included, excluded, allObjects });
  const mappingKey = JSON.stringify(mappingState());
  useEffect(() => {
    if (!loadedPlanVersion) return;
    setSavedMappingKey(mappingKey);
    savedMappingValues.current = mappingState();
    setConnectionsUnlocked(false);
    // Snapshot once per loaded plan, after its mapping state has rendered.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadedPlanVersion]);
  const mappingDirty = !!plan && savedMappingKey !== null && mappingKey !== savedMappingKey;
  const discovering = busy === "discover";
  const percent = discoveryProgress?.percent != null ? Math.round(discoveryProgress.percent) : 0;
  const stage = workflowStage({ connected, discovering, hasPlan: discovered, mappingDirty });
  const runReady = stepUnlocked("review", stage);
  const reviewBlockedByEmptySource = stage === 2 && emptySourceDiscovery;
  const unmatched = plan ? unmatchedSourceTables(plan.schema_matches) : 0;
  const connectionsLocked = !!plan && !connectionsUnlocked;
  const sourceId = saved.find(connection => matchesConnection(connection, source))?.id ?? null;
  const targetId = saved.find(connection => matchesConnection(connection, target))?.id ?? null;
  const percentRef = useRef(0);
  percentRef.current = percent;

  const sideStatus = (side: Side) => {
    const connection = side === "source" ? source : target;
    const check = checks[side];
    return !connection.host ? "not set" : check?.success ? "passed" : check ? "failed" : "not tested";
  };
  const connStatus = `Source ${sideStatus("source")} · target ${sideStatus("target")}`;

  // A link (or the Connections page) pre-fills saved connections by id once the catalog is loaded.
  useEffect(() => {
    if (linkApplied.current || !connectionsLoaded()) return;
    linkApplied.current = true;
    const link = parseLink(initialParams.current, saved.map(connection => connection.id));
    const found = (id: string) => saved.find(connection => connection.id === id)!;
    if (link.source) loadSaved("source", found(link.source));
    if (link.target) loadSaved("target", found(link.target));
    const next: Notice[] = [];
    const own = isOwnAddress(initialParams.current.toString(), readOwnAddress(), navigationType());
    const loaded = (["source", "target"] as const).filter(side => link[side]).map(side => `${found(link[side]!).label} (${side})`);
    if (loaded.length && (link.fromConnections || !own)) next.push(link.fromConnections
      ? { id: noticeId++, tone: "info", title: "Filled in from Saved connections", text: `${loaded.join(" and ")} were filled in. Enter any passwords, then test both connections to unlock discovery.` }
      : { id: noticeId++, tone: "info", title: "Opened from a shared link", text: `Loaded ${loaded.join(" and ")}. Connections from a link always need to be tested again, and passwords must be re-entered.` });
    for (const side of link.missing) next.push({ id: noticeId++, side, tone: "danger", title: `The ${side} connection in this link no longer exists`, text: "It was deleted or isn't shared with you. Choose another saved connection or enter the details." });
    if (link.lockedStep && !own) next.push({ id: noticeId++, tone: "warning", title: `Opened Step 1 instead of ${STEP_TITLES[link.lockedStep]}`, text: "The link asked for a later step, but it isn't unlocked yet. Complete the earlier steps to continue." });
    setNotices(next);
    if (link.source || link.target) setConnTab(link.source && link.target ? "details" : "saved");
  }, [saved]);

  // The address holds saved connection ids and the step only, so it can be bookmarked or shared.
  useEffect(() => {
    if (!linkApplied.current) return;
    const next = linkSearch(sourceId, targetId, step);
    writeOwnAddress(next);
    if (next !== params.toString()) setParams(new URLSearchParams(next), { replace: true });
  }, [sourceId, targetId, step, params, setParams]);

  useEffect(() => { setRunBadge(runBadge(stage, discoveryProgress?.percent ?? null, progress.running)); }, [stage, discoveryProgress?.percent, progress.running, setRunBadge]);
  useEffect(() => () => setRunBadge(null), [setRunBadge]);

  // Leaving the page (or reloading) while discovery runs asks first and then cancels it.
  useEffect(() => {
    if (!discovering) return;
    setLeaveGuard(to => {
      if (to === "/run") return false;
      setConfirm({
        tone: "warning", title: "Leave while discovery is running?", lead: "Leaving this page cancels discovery.",
        body: <p>Discovery is {percentRef.current}% complete. If you leave now you'll need to start it again.</p>,
        actions: [
          { label: "Leave and cancel", variant: "danger", onClick: () => { void cancelDiscovery(); navigate(to); } },
          { label: "Stay on page", variant: "primary", onClick: () => {} },
        ],
      });
      return true;
    });
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => { setLeaveGuard(null); window.removeEventListener("beforeunload", warn); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [discovering]);

  const saveMapping = () => run("mapping", async () => {
    const key = mappingKey;
    const values = mappingState();
    const payload = { ...basePayload(), mapping: mappingPayload() };
    const version = await api.saveMapping(payload);
    const updated = await api.inventoryPlan(payload);
    setPlan(updated);
    setMappingVersion(version.id);
    setSavedMappingKey(key);
    savedMappingValues.current = values;
    push("Mapping and scope saved", "success");
    return true;
  }).catch(() => false);

  const discardMapping = () => {
    const values = savedMappingValues.current;
    if (!values) return;
    setSchemaMap(values.schemaMap); setTableMap(values.tableMap); setColumnMap(values.columnMap);
    setTypeOverrides(values.typeOverrides); setIncluded(values.included); setExcluded(values.excluded); setAllObjects(values.allObjects);
    push("Mapping changes discarded", "info");
  };

  // ------------------------------------------------------------------ pop-ups
  const changeConnectionConfirm = (apply: () => void): ConfirmContent => ({
    tone: "danger",
    title: discovering ? "Change connection while discovery runs?" : "Change connection after discovery?",
    lead: discovering ? "Discovery will be cancelled." : "Discovery results and mappings belong to the current connections.",
    body: <p>Changing a connection clears discovered objects, schema mapping and object scope. You'll need to test the connection and run discovery again.</p>,
    actions: [
      { label: "Keep current connection", onClick: () => {} },
      { label: "Change and clear results", variant: "danger", onClick: () => { if (discovering) void cancelDiscovery(); apply(); } },
    ],
  });

  const runConfirm = (): ConfirmContent => ({
    tone: "info", title: "Start validation?", lead: "The run continues in the background. You can follow its progress here.",
    body: <>
      <dl>
        <dt>Source</dt><dd>{describeConnection(source)}</dd>
        <dt>Target</dt><dd>{describeConnection(target)}</dd>
        <dt>Schemas</dt><dd>{schemaScopeLabel(sourceSchemas)} → {schemaScopeLabel(targetSchemas)}</dd>
        <dt>Objects</dt><dd>{scopeSummary}</dd>
        <dt>Checks</dt><dd>{selectionSummary(fullData, selectedChecks.length)}</dd>
      </dl>
      {unmatched > 0 && <ul><li><TriangleAlert size={16} className="text-warning" />{unmatched} source {unmatched === 1 ? "table has" : "tables have"} no target and will be reported as missing</li></ul>}
    </>,
    actions: [
      { label: "Cancel", onClick: () => {} },
      { label: "Start validation", variant: "primary", onClick: validate },
    ],
  });

  const goTo = (next: StepId) => {
    if (savingMapping.current) return;
    if (next === step) return;
    if (!stepUnlocked(next, stage)) {
      if (next === "review" && reviewBlockedByEmptySource) return setConfirm({
        tone: "warning", title: EMPTY_SOURCE_TITLE, lead: "Review & validate stays locked until discovery finds at least one source table.",
        body: <p>{EMPTY_SOURCE_GUIDANCE}</p>,
        actions: [{ label: "Back to discovery", variant: "primary", onClick: () => setStep("discovery") }],
      });
      if (stage === 1 && onlyDatabaseMissing) return push(`${databasePrompt} to continue.`, "warning");
      if (stage === 1) return setConfirm({
        tone: "warning", title: "Test both connections first", lead: "Discovery reads from both databases, so both connections need to pass a test.",
        body: <ul>{(["source", "target"] as const).map(side => <li key={side}>{checks[side]?.success ? <CircleCheck size={16} className="text-success" /> : <CircleDashed size={16} className="text-warning" />}{side === "source" ? "Source" : "Target"} · {describeConnection(side === "source" ? source : target)} — {sideStatus(side)}</li>)}</ul>,
        actions: [{ label: "Stay here", onClick: () => {} }, { label: "Go to connection details", variant: "primary", onClick: () => { setStep("connections"); setConnTab("details"); } }],
      });
      if (stage === 3) return setConfirm({
        tone: "info", title: "Discovery is still running", lead: `${percent}% complete.`,
        body: <p>Wait for discovery to finish. You'll get a notification when you can continue to review.</p>,
        actions: [{ label: "OK", variant: "primary", onClick: () => {} }],
      });
      return setConfirm({
        tone: "warning", title: "Run discovery first", lead: "Review & validate needs the discovered objects and mappings.",
        body: <p>{canDiscover ? "Click Discover & match to read the selected schemas." : "Select at least one source and one target schema, then click Discover & match."} You can continue to review once discovery finishes.</p>,
        actions: canDiscover
          ? [{ label: "Not now", onClick: () => setStep("discovery") }, { label: "Discover & match", variant: "primary", onClick: () => { setStep("discovery"); discover(); } }]
          : [{ label: "Choose schemas", variant: "primary", onClick: () => setStep("discovery") }],
      });
    }
    if (next === "review" && mappingDirty) {
      savingMapping.current = true;
      void saveMapping().then(ok => { if (ok) setStep("review"); }).finally(() => { savingMapping.current = false; });
      return;
    }
    setStep(next);
  };

  const startRun = () => {
    if (step !== "review") return;
    if (mappingDirty) {
      setStep("discovery");
      return push("Continue to review to save your mapping and scope changes.", "warning");
    }
    if (!canValidate) {
      return push(!selectionIsValid(fullData, selectedChecks.length) ? "Select at least one check." : !hasObjects || !hasMappedSchemas ? "Map at least one schema and include at least one object." : "Validation can't start right now.", "warning");
    }
    setConfirm(runConfirm());
  };

  const pickSaved = (side: Side, conn: SavedConnection) => {
    const decision = pickDecision(side, conn.id, { source: sourceId, target: targetId }, canBeTarget(conn));
    if (decision.action === "reject") return push(`${conn.label} is already the ${side === "source" ? "target" : "source"}. Source and target must be different connections.`, "warning");
    const previous = saved.find(connection => connection.id === (side === "source" ? sourceId : targetId));
    const apply = () => {
      setNotices(list => list.filter(notice => notice.side !== side));
      setStep("connections");
      if (decision.action === "clear") {
        (side === "source" ? clearSource : clearTarget)();
        return push(`${conn.label} removed as ${side}.`, "info");
      }
      loadSaved(side, conn);
      push(previous ? `${side === "source" ? "Source" : "Target"} changed from ${previous.label} to ${conn.label}.` : `${conn.label} is now the ${side}.`, "info");
      const otherSet = side === "source" ? !!target.host : !!source.host;
      if (otherSet) push("Source and target selected. Open Connection details to enter passwords and test them.", "info");
    };
    if (plan || discovering) return setConfirm(changeConnectionConfirm(apply));
    apply();
  };

  // ------------------------------------------------------------------ view
  const tile = (id: StepId): { tone: StepTone; label: string; desc: string; percent: number } => {
    const tone = stepTone(id, stage);
    if (id === "connections") {
      const passed = (checks.source?.success ? 50 : 0) + (checks.target?.success ? 50 : 0);
      return { tone, label: TONE_LABEL[tone], desc: stage === 1 ? connStatus : `${describeConnection(source)} → ${describeConnection(target)}`, percent: stage === 1 ? passed : 100 };
    }
    if (id === "discovery") {
      if (stage === 1) return { tone, label: "Locked", desc: "Unlocks when both connections pass", percent: 0 };
      if (stage === 2) return { tone, label: reviewBlockedByEmptySource ? "No source tables" : "Not started", desc: reviewBlockedByEmptySource ? "Select a source schema with visible tables" : canDiscover ? "Ready to discover the selected schemas" : "Select schemas and run discovery", percent: canDiscover ? 10 : 0 };
      if (stage === 3) return { tone, label: `Running · ${percent}%`, desc: discoveryProgress?.stage || "Discovering objects", percent };
      return { tone, label: TONE_LABEL[tone], desc: `${plan?.source.tables ?? 0} source tables · ${scopeSummary}`, percent: 100 };
    }
    return { tone, label: tone === "locked" ? "Locked" : report ? "Completed" : "Ready", desc: tone === "locked" ? "Unlocks when source tables are discovered" : reviewSummary(fullData, profile, selectedChecks.length), percent: report ? 100 : 0 };
  };

  const statusLine: Record<number, [string, string]> = {
    1: ["Step 1 of 3 · Connections", onlyDatabaseMissing ? `${databasePrompt} to continue` : `${connStatus} · both must pass to continue`],
    2: ["Step 2 of 3 · Discovery & scope", reviewBlockedByEmptySource ? "No source tables found · Review & validate locked" : canDiscover ? `${schemaScopeLabel(sourceSchemas)} → ${schemaScopeLabel(targetSchemas)} · discovery not started` : "Select source and target schemas, then run discovery"],
    3: [`Discovering objects… ${percent}%`, "Continue to review when discovery finishes"],
    4: ["Discovery complete · unsaved mapping changes", "Changes are saved when you continue to review"],
    5: [progress.running ? "Validation running" : "Ready to validate", `${selectionSummary(fullData, selectedChecks.length)} · ${scopeSummary}`],
  };
  const [statusTitle, statusText] = statusLine[stage];
  const missingSides = (["source", "target"] as const).filter(side => !(side === "source" ? source : target).host);
  const untestedSides = (["source", "target"] as const).filter(side => (side === "source" ? source : target).host && !checks[side]?.success);
  const pickedLabel = (side: Side) => saved.find(connection => connection.id === (side === "source" ? sourceId : targetId));

  return (
    <>
      <div className="run-validation run-workflow">
        <div className="workflow-steps">
          <ol className="step-tiles" aria-label="Validation steps">
            {(["connections", "discovery", "review"] as const).map((id, index) => {
              const info = tile(id);
              const opensWarning = id === "review" && reviewBlockedByEmptySource;
              const clickable = opensWarning || stepUnlocked(id, stage);
              return <li key={id} className={info.tone === "done" ? "is-done" : undefined}>
                <button type="button" className={`step-tile step-tile--${info.tone}${step === id ? " is-current" : ""}`} aria-current={step === id ? "step" : undefined}
                  disabled={busy === "mapping"}
                  aria-disabled={!clickable || undefined} aria-haspopup={opensWarning ? "dialog" : undefined}
                  onClick={() => clickable ? goTo(id) : push(`Finish Step ${index} · ${STEP_TITLES[STEP_ORDER_LIST[index - 1]]} to unlock ${STEP_TITLES[id]}.`, "warning")}>
                  <span className="step-tile__top">
                    <span className="step-tile__num">{info.tone === "done" ? <Check size={16} /> : info.tone === "locked" ? <Lock size={15} /> : index + 1}</span>
                    <StepBadge tone={info.tone} label={info.label} spinning={id === "discovery" && stage === 3} />
                  </span>
                  <span className="step-tile__label">Step {index + 1}</span>
                  <span className="step-tile__title">{STEP_TITLES[id]}</span>
                  <span className="step-tile__desc" title={info.desc}>{info.desc}</span>
                  <span className="step-tile__bar"><span style={{ width: `${info.percent}%` }} /></span>
                </button>
              </li>;
            })}
          </ol>

          {/* Step 1 */}
          <StepCard id="connections" current={step} number={1} icon={Plug} title="Connections" tone={tile("connections").tone} label={tile("connections").label}
            description="Choose saved connections or enter the details for the source and target, then test both."
            footer={<>
              <span className="step-card__hint">{stage === 1 ? <><Lock size={15} />{onlyDatabaseMissing ? `${databasePrompt} to unlock discovery` : "Test both connections to unlock discovery"}</> : <><CircleCheck size={15} />Connections verified</>}</span>
              <Button variant="primary" icon={<ArrowRight size={16} />} aria-disabled={stage === 1 || undefined} onClick={() => { if (stage === 1) setGateTried(true); goTo("discovery"); }}>Continue to discovery</Button>
            </>}>
            {notices.map(notice => <Banner key={notice.id} tone={notice.tone} title={notice.title} text={notice.text} onDismiss={() => setNotices(list => list.filter(item => item.id !== notice.id))} />)}
            {stage >= 2
              ? <Banner tone="success" title="Both connections passed" text="Changing a connection after discovery clears the discovered objects and mappings." />
              : gateTried && !onlyDatabaseMissing && <Banner tone="warning"
                  title={missingSides.length ? `Choose a ${missingSides.join(" and ")} connection` : untestedSides.length === 2 ? "Source and target haven't been tested" : `${untestedSides[0] === "source" ? "Source" : "Target"} connection hasn't passed a test`}
                  text={untestedSides.some(side => checks[side] && !checks[side]?.success) ? `${untestedSides.filter(side => checks[side] && !checks[side]?.success).map(side => `${side === "source" ? "Source" : "Target"}: ${checks[side]?.error || "test failed"}`).join(" · ")}` : "Both connections must pass a test before Step 2 unlocks."}
                  actions={<>
                    {missingSides.length > 0 && connTab !== "saved" && <Button variant="secondary" size="sm" icon={<ListChecks size={15} />} onClick={() => setConnTab("saved")}>Browse saved connections</Button>}
                    {connTab === "details" && untestedSides.map(side => <Button key={side} variant="secondary" size="sm" icon={<Plug size={15} />} loading={busy === `test-${side}`} disabled={!!busy} onClick={() => void testConnection(side)}>Test {side}</Button>)}
                  </>} />}

            <div className="conn-tabs">
              <div className="conn-tabs__list" role="tablist" aria-label="Connection setup"
                onKeyDown={event => { if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) { event.preventDefault(); const next = connTab === "saved" ? "details" : "saved"; setConnTab(next); document.getElementById(`conn-tab-${next}`)?.focus(); } }}>
                <button type="button" role="tab" id="conn-tab-details" aria-controls="conn-panel-details" aria-selected={connTab === "details"} tabIndex={connTab === "details" ? 0 : -1} onClick={() => setConnTab("details")}>
                  <SlidersHorizontal size={16} />Connection details
                  <span className="conn-tabs__dots" aria-hidden>{(["source", "target"] as const).map(side => <i key={side} className={checks[side]?.success ? "is-ok" : gateTried && (side === "source" ? source : target).host ? "is-warn" : undefined} />)}</span>
                </button>
                <button type="button" role="tab" id="conn-tab-saved" aria-controls="conn-panel-saved" aria-selected={connTab === "saved"} tabIndex={connTab === "saved" ? 0 : -1} onClick={() => setConnTab("saved")}>
                  <ListChecks size={16} />Saved connections<span className="conn-tabs__count">{saved.length}</span>
                </button>
              </div>

              <div role="tabpanel" id="conn-panel-saved" aria-labelledby="conn-tab-saved" className="conn-tabs__panel" hidden={connTab !== "saved"}>
                <div className="pick-summary">
                  {(["source", "target"] as const).map((side, index) => {
                    const picked = pickedLabel(side);
                    const custom = !picked && !!(side === "source" ? source : target).host;
                    return <div key={side} className="pick-summary__item-wrap">
                      {index === 1 && <span className="pick-summary__arrow" aria-hidden><ArrowRight size={16} /></span>}
                      <div className={`pick-summary__item pick-summary__item--${side}${picked ? " is-filled" : ""}`}>
                        <span className="pick-summary__icon">{side === "source" ? <ArrowDownLeft size={16} /> : <ArrowUpRight size={16} />}</span>
                        <span className="pick-summary__text">
                          <small>{side === "source" ? "Source" : "Target"}</small>
                          <strong>{picked ? picked.label : custom ? "Custom details" : "Not selected"}</strong>
                          <span>{picked ? `${connectionEngineNames[picked.type]} · ${picked.database || picked.service || picked.host}` : custom ? "Entered in Connection details" : `Click ${side === "source" ? "Source" : "Target"} on a row below`}</span>
                        </span>
                        {picked && <button type="button" className="connections-icon" aria-label={`Clear ${side}`} title={`Clear ${side}`} onClick={() => pickSaved(side, picked)}><X size={15} /></button>}
                      </div>
                    </div>;
                  })}
                  <Button variant={source.host && target.host ? "primary" : "secondary"} icon={<ArrowRight size={16} />} onClick={() => setConnTab("details")}>{source.host && target.host ? "Review details & test" : "Connection details"}</Button>
                </div>
                <SavedConnectionsPanel source={source} target={target} onSource={connection => pickSaved("source", connection)} onTarget={connection => pickSaved("target", connection)} onDelete={connection => {
                  if (matchesConnection(connection, source)) clearSource();
                  if (matchesConnection(connection, target)) clearTarget();
                }} />
                <button type="button" className="conn-tabs__manage" onClick={() => navigate(`/connections?${new URLSearchParams([...(sourceId ? [["source", sourceId]] : []), ...(targetId ? [["target", targetId]] : [])])}`)}><Settings2 size={14} />Open the Connections page</button>
              </div>

              <div role="tabpanel" id="conn-panel-details" aria-labelledby="conn-tab-details" className="conn-tabs__panel" hidden={connTab !== "details"}>
                {connectionsLocked && <Banner tone="info" title="Connections are locked after discovery" text="Editing them clears the discovered objects and mappings."
                  actions={<Button variant="secondary" size="sm" icon={<Pencil size={15} />} onClick={() => setConfirm(changeConnectionConfirm(() => setConnectionsUnlocked(true)))}>Edit connections</Button>} />}
                <fieldset disabled={!!busy || connectionsLocked} className="workflow-fields">
                  <div className="grid-2 connection-editors">
                    <ConnectionForm key={`source-${sourceReset}`} title="Source" dbTypes={SOURCE_DB_TYPES} check={checks.source ?? null} onChange={onSource} load={sourceLoad} onTest={() => testConnection("source")} testing={busy === "test-source"} signedInAs={signedInAccount(source)} onDisconnect={() => disconnectAccount("source")} {...databaseProps("source")} />
                    <ConnectionForm key={`target-${targetReset}`} title="Target" dbTypes={TARGET_DB_TYPES} check={checks.target ?? null} onChange={onTarget} load={targetLoad} onTest={() => testConnection("target")} testing={busy === "test-target"} signedInAs={signedInAccount(target)} onDisconnect={() => disconnectAccount("target")} {...databaseProps("target")} />
                  </div>
                </fieldset>
              </div>
            </div>
          </StepCard>

          {/* Step 2 */}
          <StepCard id="discovery" current={step} number={2} icon={ScanSearch} title="Discovery & object scope" tone={tile("discovery").tone} label={tile("discovery").label} spinning={stage === 3}
            description="Pick schemas, discover objects, confirm the mapping and decide what to validate."
            footer={<>
              <Button variant="ghost" icon={<ArrowLeft size={16} />} disabled={busy === "mapping"} onClick={() => setStep("connections")}>Back</Button>
              <span className="step-card__hint">{stage === 2 ? <><Lock size={15} />{reviewBlockedByEmptySource ? "Source tables are required to unlock Review & validate" : "Run discovery to unlock Review & validate"}</> : stage === 3 ? <><LoaderCircle size={15} className="spin" />Waiting for discovery to finish</> : stage === 4 ? <><TriangleAlert size={15} />Changes will be saved when you continue to review</> : stage === 5 ? <><CircleCheck size={15} />Mapping and scope saved</> : null}</span>
            </>}>
            {stage === 3 && <Banner tone="info" title="Discovery is running" text="You can stay on this page or come back to this step later. Continue to review when discovery finishes." />}
            {plan && unmatched > 0 && <Banner tone="warning" title={`${unmatched} source ${unmatched === 1 ? "table needs" : "tables need"} review`} text="They have no matching target table and will be reported as missing in target unless you map or exclude them." />}
            <fieldset disabled={!!busy} className="workflow-fields">
              <section className="step-sub">
                <header className="step-sub__head"><span className="step-sub__letter">A</span><h3>Schema scope</h3><span>Only selected schemas are read</span></header>
                <div className="step-sub__body">
                  <div className="schema-scope-grid">
                    <SchemaScopePanel label="Source" engine={source.type} available={sourceAvailable} selected={sourceSchemas} onChange={selected => changeScope("source", selected)} action={<Button variant="secondary" disabled={!checks.source?.success || !!busy} loading={busy === "schemas-source"} onClick={() => void loadSchemas("source")}>Load schemas</Button>} />
                    <SchemaScopePanel label="Target" engine={target.type} available={targetAvailable} selected={targetSchemas} suggested={suggestTargetSchemas(sourceSchemas, targetAvailable, targetSchemas)} onChange={selected => changeScope("target", selected)} action={<Button variant="secondary" disabled={!checks.target?.success || !!busy} loading={busy === "schemas-target"} onClick={() => void loadSchemas("target")}>Load schemas</Button>} />
                  </div>
                </div>
              </section>
            </fieldset>

            <section className="step-sub">
              <header className="step-sub__head"><span className="step-sub__letter">B</span><h3>Discover &amp; match</h3>{plan && !discovering && <span>{plan.source.tables} source · {plan.target.tables} target tables</span>}</header>
              <div className="step-sub__body">
                {discovering && discoveryProgress
                  ? <div className="discovery-running">
                      <DiscoveryProgress progress={discoveryProgress} />
                      <Button variant="secondary" size="sm" icon={<X size={15} />} onClick={() => setConfirm({
                        tone: "danger", title: "Cancel discovery?", lead: "Progress so far will be discarded.",
                        body: <p>Open database connections are closed. You'll need to run discovery again before you can validate.</p>,
                        actions: [{ label: "Keep running", onClick: () => {} }, { label: "Cancel discovery", variant: "danger", onClick: () => void cancelDiscovery() }],
                      })}>Cancel</Button>
                    </div>
                  : !plan
                    ? <div className="step-empty">
                        <span className="step-empty__icon"><ScanSearch size={22} /></span>
                        <strong role={reviewBlockedByEmptySource ? "alert" : undefined}>{reviewBlockedByEmptySource ? EMPTY_SOURCE_TITLE : connected ? "Discovery hasn't run yet" : "Connections have not passed testing"}</strong>
                        <p>{reviewBlockedByEmptySource ? EMPTY_SOURCE_GUIDANCE : connected ? canDiscover ? "Reads tables and other objects in the selected schemas and matches source to target." : "Select at least one source schema and one target schema to enable discovery." : "Test both connections in Step 1 first."}</p>
                        <Button variant="primary" icon={<ScanSearch size={16} />} disabled={!canDiscover || !!busy} onClick={discover}>Discover &amp; match</Button>
                      </div>
                    : <div className="discovery-done">
                        <div className="discovery-stats">
                          <div><strong>{plan.source.tables}</strong><span>Source tables</span></div>
                          <div><strong>{plan.target.tables}</strong><span>Target tables</span></div>
                          <div className="is-ok"><strong>{Math.max(0, plan.source.tables - unmatched)}</strong><span>Matched</span></div>
                          <div className={unmatched ? "is-warn" : undefined}><strong>{unmatched}</strong><span>Need review</span></div>
                        </div>
                        <Button variant="secondary" icon={<Settings2 size={16} />} disabled={!canDiscover || !!busy} onClick={discover}>Rediscover</Button>
                      </div>}
                <fieldset ref={discoverySections} disabled={!!busy} className="workflow-fields">
                  <InventoryBrowser key={`${source.host}-${source.database}-${source.service}-${source.username}-${target.host}-${target.database}-${target.username}`} request={{...basePayload(), mapping: mappingPayload()}} onLoad={loadPlan} />
                  {plan && <label className="field"><span className="field__label">Metadata mode</span><select className="input" value={discoveryMode} onChange={event => setDiscoveryMode(event.target.value as typeof discoveryMode)}><option value="refresh" disabled={plan.metadata_complete === false}>Refresh selected objects</option><option value="reuse" disabled={plan.metadata_complete === false}>Reuse saved metadata</option><option value="full">Full discovery</option></select></label>}
                  {plan?.metadata_complete === false && <p className="field__hint">Discovery read schema and table names only. Columns, constraints, indexes and other objects are collected when validation runs, limited to the schemas selected above.</p>}
                  {discoveryMode === "reuse" && <p role="alert">Saved metadata may be stale. Schema changes made after discovery will not be detected.</p>}
                  {plan && <details className="workflow-details"><summary>Discovery summary</summary><DiscoveryPanel plan={plan} /></details>}
                </fieldset>
              </div>
            </section>

            <section className={`step-sub${plan ? "" : " is-locked"}`} id="mapping-scope">
              <header className="step-sub__head"><span className="step-sub__letter">C</span><h3>Mapping &amp; object scope</h3>{plan && (mappingDirty ? <Badge tone="warning">Unsaved changes</Badge> : <span className="step-sub__saved"><CircleCheck size={14} />Saved</span>)}</header>
              <div className="step-sub__body">
                {!plan ? <p className="step-locked"><Lock size={15} />Available after discovery finishes</p>
                  : <fieldset disabled={!!busy} className="workflow-fields">
                      <details className="workflow-details" open><summary>Schema mapping</summary><SchemaMappingPanel plan={plan} value={schemaMap} onChange={onSchemaMap} /></details>
                      <ObjectScopePanel plan={plan} all={allObjects} included={included} excluded={excluded} schemas={schemaMap} tables={tableMap} onScope={(all, value) => { setAllObjects(all); setIncluded(value); }} onExcluded={setExcluded} onTables={setTableMap} />
                    </fieldset>}
              </div>
            </section>

            {mappingDirty && <div className="unsaved-bar" role="status">
              <TriangleAlert size={18} />
              <p><strong>Unsaved changes</strong> · Your mapping and scope will be saved when you continue to review.</p>
              <Button variant="ghost" size="sm" disabled={!!busy} onClick={discardMapping}>Discard</Button>
            </div>}
          </StepCard>

          {/* Step 3 */}
          <StepCard id="review" current={step} number={3} icon={ListChecks} title="Review & validate" tone={tile("review").tone} label={tile("review").label}
            description="Choose the checks, estimate the time if you like, review the run, then start validation."
            footer={<>
              <Button variant="ghost" icon={<ArrowLeft size={16} />} onClick={() => setStep("discovery")}>Back</Button>
              <span className="step-card__hint"><Info size={15} />Use <b>Run</b> below when ready</span>
            </>}>
            <fieldset disabled={!!busy} className="workflow-fields">
              {!fullDataPairSupported(source.type, target.type) && (() => {
                const notice = fullDataPairNotice(source.type ? connectionEngineNames[source.type] : "an unknown database", target.type ? connectionEngineNames[target.type] : "an unknown database", fullData);
                return <Banner tone="warning" title={notice.title} text={notice.text} />;
              })()}
              <ProfileSelector value={profile} selected={selectedChecks} onChange={(value, selection) => { setProfile(value); setSelectedChecks(selection); }} rowComparison={rowComparison} onRowComparison={setRowComparison} rowComparisonDisabledReason={fullDataPairSupported(source.type, target.type) ? null : FULL_DATA_PAIR_REASON} />
              <EstimateSection estimate={estimate} estimating={estimating} estimateError={estimateError} canEstimate={connected && !!plan && hasMappedSchemas && hasObjects && !progress.running && selectionIsValid(fullData, selectedChecks.length)} onEstimate={() => void estimateRun()} allowedTables={allowUnindexed} onAllowTable={(table, on) => setAllowUnindexed(current => toggleAllowed(current, table, on))} />
              <div className="review-grid">
                <section className="workflow-review step-sub"><header className="step-sub__head"><h3>Run summary</h3><Button variant="ghost" size="sm" icon={<Pencil size={14} />} onClick={() => setStep("connections")}>Edit</Button></header>
                  <div className="step-sub__body">
                    <label className="field"><span className="field__label">Migration name</span><input className="input" value={name} onChange={event => setName(event.target.value)} /></label>
                    <dl><div><dt>Source</dt><dd>{describeConnection(source)}</dd></div><div><dt>Target</dt><dd>{describeConnection(target)}</dd></div><div><dt>Source schemas</dt><dd>{schemaScopeLabel(sourceSchemas)}</dd></div><div><dt>Target schemas</dt><dd>{schemaScopeLabel(targetSchemas)}</dd></div>
                      <div className="workflow-review__tables"><dt>Included tables ({selectedTables.length})</dt><dd>{selectedTables.length
                        ? <ul className="workflow-review__table-list" aria-label="Included tables" tabIndex={0}>{selectedTables.map(table => <li key={table}>{table}</li>)}</ul>
                        : "None selected"}</dd></div>
                    </dl>
                  </div>
                </section>
                <section className="step-sub"><header className="step-sub__head"><h3>Pre-flight checklist</h3></header>
                  <ul className="preflight step-sub__body">
                    <PreflightItem ok={connected} title="Connections tested" detail={connected ? `${checks.source?.latency_ms ?? "–"} ms · ${checks.target?.latency_ms ?? "–"} ms` : "Test both connections in Step 1"} />
                    <PreflightItem ok={!!plan} title="Discovery complete" detail={plan ? `${plan.source.tables} source tables · ${schemaScopeLabel(sourceSchemas)}` : "Run Discover & match in Step 2"} />
                    <PreflightItem ok={!mappingDirty} title={mappingDirty ? "Mapping changes not saved" : "Mapping & scope saved"} detail={mappingDirty ? "Return to Step 2 and continue to review" : scopeSummary} />
                    <PreflightItem ok={unmatched === 0} title={unmatched ? `${unmatched} source ${unmatched === 1 ? "table" : "tables"} without a target` : "Every source table has a target"} detail={unmatched ? "Reported as missing in target" : "Matched by discovery or mapping"} />
                    <PreflightItem ok={selectionIsValid(fullData, selectedChecks.length)} title="Checks selected" detail={selectionSummary(fullData, selectedChecks.length)} />
                    {fullData && <PreflightItem ok={!pairBlocked} title={pairBlocked ? "Pair not supported by the full data comparison" : "Oracle → PostgreSQL pair"} detail={pairBlocked ? "Untick it or change the connections" : "The full data comparison supports this pair"} />}
                    <PreflightItem ok={!!estimate} title={estimate ? "Time estimated" : "Time not estimated"} detail={estimate ? `About ${grandTotalLine(estimate)} for the selected checks` : "Optional: use Estimate time above"} />
                  </ul>
                </section>
              </div>
            </fieldset>
          </StepCard>
        </div>

        <footer className="workflow-actionbar">
          <div className="workflow-actionbar__status">
            <span className="mini-steps" aria-hidden>{(["connections", "discovery", "review"] as const).map(id => { const tone = stepTone(id, stage); return <i key={id} className={tone === "done" ? "is-done" : tone === "warn" ? "is-warn" : step === id ? "is-current" : undefined} />; })}</span>
            <span className="workflow-actionbar__summary"><strong>{statusTitle}</strong><span>{statusText}</span></span>
          </div>
          <div className="workflow-actionbar__buttons">
            {(progress.running || progress.done) && <Button variant="secondary" onClick={openResults}>{progress.running ? "View progress" : "View last run"}</Button>}
            {progress.running && runId && <Button variant="danger" size="sm" icon={<X size={15} />} disabled={cancelling} onClick={askCancel}>{cancelling ? "Cancelling…" : CANCEL_RUN_LABEL}</Button>}
            {canResume && <Button variant="secondary" icon={<PlayIcon size={16} />} onClick={() => void resumeInterrupted()}>{RESUME_LABEL}</Button>}
            {step === "discovery" && <Button variant={reviewBlockedByEmptySource ? "secondary" : "primary"} icon={<ArrowRight size={16} />} loading={busy === "mapping"} aria-disabled={!runReady && !reviewBlockedByEmptySource || undefined} aria-haspopup={reviewBlockedByEmptySource ? "dialog" : undefined} onClick={() => goTo("review")}>Continue to review</Button>}
            {step === "review" && runReady && <Button variant="primary" className="run-button" icon={<PlayIcon size={16} />} loading={busy === "validate"} disabled={!!busy || progress.running || pairBlocked || estimating} title={estimating ? "Wait for the estimate to finish" : pairBlocked ? "The full data comparison only supports an Oracle source and a PostgreSQL target" : undefined} onClick={startRun}>Run</Button>}
          </div>
        </footer>
      </div>
      <ConfirmDialog content={confirm} onClose={() => setConfirm(null)} />
      <KeyCheckDialog tables={keyDialog} onProceed={proceedAfterKeyCheck} onCancel={() => setKeyDialog(null)} />
    </>
  );
}

const STEP_ORDER_LIST: StepId[] = ["connections", "discovery", "review"];
const BADGE_ICON: Record<StepTone, LucideIcon> = { done: CircleCheck, progress: LoaderCircle, warn: TriangleAlert, locked: Lock, ready: LockOpen };

function StepBadge({ tone, label, spinning = false }: { tone: StepTone; label: string; spinning?: boolean }) {
  const Icon = BADGE_ICON[tone];
  return <span className={`step-badge step-badge--${tone}`}><Icon size={13} className={spinning ? "spin" : undefined} />{label}</span>;
}

function StepCard({ id, current, number, icon: Icon, title, description, tone, label, spinning, footer, children }: {
  id: StepId; current: StepId; number: number; icon: LucideIcon; title: string; description: string; tone: StepTone; label: string; spinning?: boolean; footer: ReactNode; children: ReactNode;
}) {
  // Every step stays mounted (only hidden) so connection forms and mappings keep their state.
  return <section className="step-card" aria-labelledby={`step-card-${id}`} hidden={current !== id}>
    <header className="step-card__head">
      <span className="step-card__icon"><Icon size={20} /></span>
      <div className="step-card__titles"><p>Step {number} of 3</p><h2 id={`step-card-${id}`}>{title}</h2><span>{description}</span></div>
      <StepBadge tone={tone} label={label} spinning={spinning} />
    </header>
    <div className="step-card__body">{children}</div>
    <footer className="step-card__foot">{footer}</footer>
  </section>;
}

function Banner({ tone, title, text, actions, onDismiss }: { tone: "info" | "warning" | "danger" | "success"; title: string; text: string; actions?: ReactNode; onDismiss?: () => void }) {
  const Icon = tone === "success" ? CircleCheck : tone === "danger" ? CircleX : tone === "warning" ? TriangleAlert : Info;
  return <div className={`banner banner--${tone}`} role={tone === "danger" || tone === "warning" ? "alert" : "status"}>
    <Icon size={18} />
    <div className="banner__text"><strong>{title}</strong><p>{text}</p></div>
    {(actions || onDismiss) && <div className="banner__actions">{actions}{onDismiss && <button type="button" className="banner__dismiss" aria-label="Dismiss" onClick={onDismiss}><X size={16} /></button>}</div>}
  </div>;
}

function PreflightItem({ ok, title, detail }: { ok: boolean; title: string; detail: string }) {
  return <li className={ok ? "is-ok" : "is-warn"}>{ok ? <CircleCheck size={16} /> : <TriangleAlert size={16} />}<span><strong>{title}</strong><small>{detail}</small></span></li>;
}
