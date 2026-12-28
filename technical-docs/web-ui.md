# Web UI

The frontend is React 18 + TypeScript + Vite, backed by FastAPI. The sidebar groups
Dashboard, Run validation and Connections under *Workspace*, and Reports and Logs
under *Results*; there is no separate Settings page. It can be collapsed to an icon rail
(remembered per browser), shows the current Run validation step or discovery percentage
and the number of saved connections, and reports whether the API is reachable.
Native dropdown menus follow the selected light or dark theme, using the theme's
surface and text colors so options remain readable.

Run validation is three step cards — **1 Connections**, **2 Discovery & scope**,
**3 Review & validate** — with a tile per step showing its status (in progress,
running, unsaved changes, completed or locked). A step unlocks only when the previous
one passes, and the **Run** button appears only in **Review & validate**
after discovery finishes and finds at least one source table.
Pop-ups warn when something was missed: untested connections, discovery not run or
still running, changing a connection after discovery, and a
final confirmation before the run starts. The connection fields adapt to the selected
engine. Workflow:

1. **Connect** — the **Saved connections** tab lists every saved connection with
   **Source** and **Target** buttons (click a selected one again to clear it; only
   Azure PostgreSQL and Azure MySQL can be targets, and source and target must differ).
   Picking one fills in the **Connection details** tab, where you enter any password
   and **Test connection** for each side. Source and target cards use subtle teal
   and blue gradients respectively. Connection input fields show a single thin
   gradient border on focus (teal-to-cyan for source, blue-to-violet for target),
   without a second outline or outer glow, in both light and dark themes.
   When the source or target is Azure PostgreSQL, its **Database** field is hidden until
   the test passes (the sign-in uses the saved connection's database, or `postgres`). It
   then lists every database on the server (templates and Azure system databases left
   out; databases the login can't connect to are disabled). That side's other fields are
   locked and **Continue to discovery** stays locked until a database is picked;
   picking a different one tests the connection again. **Edit connection** unlocks the
   fields. If a test fails because of the database, or the databases can't be listed,
   the field appears as a text box instead.
   Passwords are never saved. The separate
   **Connections** page offers the same table with add, edit, rename and delete, plus
   a **Continue to Run validation** button.
   The page address carries the saved connection ids and the current step only (for
   example `#/run?source=<id>&target=<id>&step=connections`), so it can be bookmarked
   or shared; opening it fills in those connections, which must be tested again. A
   deleted connection or a step that is not unlocked yet is reported on the page.
2. **Choose schemas, then Discover & match** — after both connections pass testing,
   use **Load schemas** on each side and select the source and target schemas to
   discover (at least one on each side). For long schema lists, use the search box,
   **Select all shown / Invert / Clear**, or a wildcard pattern or list such as
   `HR*, SALES`; the **Selected** pane lists the current choices with a remove button.
   Engine-owned system schemas (for example Oracle `SYS` or PostgreSQL `pg_catalog`)
   are hidden until **Show system schemas** is ticked, and the target side offers the
   schemas whose names match your source selection. Only the selected schemas are read: the
   catalog query itself is restricted to them, and discovery collects schema and table
   names only, so Discover & match no longer reads columns, constraints, indexes or
   other objects. Schemas and tables are **auto-matched** (exact then
   case-insensitive); unmatched/ambiguous items are shown for review. Manual
   schema/table mapping is an optional override, never required. Source and target
   selections are independent (for example `MIGRATION_TEST` to `migration_test`), and
   changing a selection discards the current discovery result.
   If no source tables are found (including when no source schemas are visible),
   discovery immediately opens an error dialog and **Review & validate** remains locked.
   Other discovery failures, including unreadable or inaccessible schemas, also open
   an error dialog after **Discover & match**. The dialog shows selected schemas and a
   short next step. Empty-source errors use a concise summary; other failures show
   the server error. Full error details remain in the activity log.
   **Review schemas** returns to Discovery & scope without clearing the selection.
   Selecting **Continue to review** or the locked review tile also explains why in a
   warning dialog. Check the source schema selection and read permissions, then discover
   again. The API, saved-inventory plans, validation runs and estimates enforce
   the same gate.
   Tables with zero rows are valid discovery results; an empty target remains
   allowed so missing target objects can be reported by validation.
   While it runs, a progress bar shows the current stage (reading source, reading
   target, matching and saving), the schema being read and an overall percentage. The
   UI polls `GET /api/plan/progress/{id}` using the `progress_id` query parameter it
   sends to `POST /api/plan`; progress is held in memory only and is optional for API
   callers. **Cancel** calls `POST /api/plan/progress/{id}/cancel`: discovery stops at
   its next checkpoint (between schemas or tables, not mid-query), closes its database
   connections, and `POST /api/plan` answers 409. Leaving the page while discovery runs
   asks first and then cancels it.
   Because this inventory holds names only, validation runs in full-discovery mode and
   collects the metadata the selected checks need, limited to the selected schemas.
   Saved inventories are labelled "names only"; **Refresh** and **Reuse** are available
   only for inventories that already contain full metadata.
   **Object scope** lists the discovered tables grouped by source schema, so large
   schemas stay manageable:
   - Summary tiles count *Matched*, *Needs review*, *Source only*, *Target only* and
     *Excluded* tables; click a tile to filter (Target only opens a list).
   - Sort table pairs within each source schema by source or displayed target name,
     ascending or descending. Rows without a target appear last when sorting by target.
   - Each schema is a collapsible group with a tri-state checkbox, a status bar and
     25 rows at a time (**Show 25 more** / **Show all**). Search, status and schema
     filters narrow what is shown.
   - *Needs review* rows carry a likely target found among the unmapped target tables
     (by name similarity, shown as a percentage): **Accept** it or **Change** it.
     *Source only* rows offer a field limited to unmapped target tables. Manual
     mappings are labelled *Manual* and can be reset.
   - Unticking a table adds it to the excluded objects (excluded names always win),
     so selecting "all but a few" does not rewrite the included list.
   - Mapping and scope edits are tracked. **Continue to review** or the review tile
     saves them automatically before opening Step 3; if saving fails, the user remains
     in Discovery & scope and can retry. The *Unsaved changes* bar also offers Discard.
3. **Review & validate** — choose the checks (Quick / Standard / custom; Structure and Data
   groups) including the optional **Full data comparison**, optionally press **Estimate time**
   (one estimate for every ticked check), set an optional migration name, and check the run summary and
   pre-flight checklist (connections, discovery, saved mapping, unmatched source tables,
   selected checks). **Run** and **Resume** are unavailable while an estimate is running;
   they become available again when it completes or fails.
4. **Run validation** — confirm the run, then review categorized, filterable results
   with HTML, Excel, CSV (zip) and JSON download. The run continues in the background: the
   progress window can be minimized, and while a run is active (and for a minute after it ends) a
   tab in the bottom-left corner of every page, including Dashboard, Reports and Logs, reopens it.
   Starting a run shows no "accepted" toast; a toast reports the outcome when it finishes.

```powershell
# Terminal 1: backend
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# Terminal 2: frontend
npm.cmd --prefix app/web/frontend ci
npm.cmd --prefix app/web/frontend run dev
```

Open http://localhost:5173. Vite proxies `/api` to port 8000. Use `npm` instead of
`npm.cmd` on Linux/macOS. For a single-server setup, run
`npm.cmd --prefix app/web/frontend run build`, then `migration-validator-web` and
open http://127.0.0.1:8000. The build updates the backend's static frontend assets;
rebuild after UI changes. `MV_WEB_HOST` / `MV_WEB_PORT` configure that server command.

This is a trusted-environment tool: API/report endpoints do not implement user
authentication. Use an authenticated reverse proxy and appropriate network access
controls before deployment. Reports may contain sample values and error details;
sanitized execution logs are not a replacement for report access controls.

The JSON API is available under `/api` (`GET /api/health`, `GET /api/supported`,
`POST /api/test-connection`, `POST /api/databases` (databases on an Azure PostgreSQL
server), `POST /api/schemas` (lightweight schema-name listing for
one connection), `POST /api/discover`, `POST /api/plan` (discover +
auto-match; `GET /api/plan/progress/{id}` reports and `POST /api/plan/progress/{id}/cancel`
stops a running one), `POST /api/validate`, `GET /api/reports/{migration_id}` (the report as the
screen reads it), and the same id with `.html`, `.csv`, `.csv.zip`, `.xlsx`, `.json` or
`.technical.json` for the exports described in [Reports and exports](reports-and-exports.md);
`GET /api/report-schema.json` is the JSON Schema of `report.json`).

`POST /api/plan` and the validation requests accept optional, independent
`source_schemas` and `target_schemas` lists. When either is supplied, only those
schemas are discovered, only schema/table names are collected, and the response has
`metadata_complete: false` with the discovered `source_scope`/`target_scope`. A requested
schema that is not visible returns 400, and an explicitly empty list returns 422
(it is never treated as "all schemas"). Omitting both keeps the previous behaviour:
every visible schema is discovered with full metadata. A full-mode validation whose
mapping is empty uses the same scope instead of scanning the whole database. Scope is
kept separate from the schema mapping, which still means source schema → target schema.

> On Windows the DB endpoints run each request's async work on a dedicated
> `SelectorEventLoop` inside FastAPI's threadpool, because psycopg's async
> client cannot use uvicorn's default `ProactorEventLoop`.
