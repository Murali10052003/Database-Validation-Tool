# Implementation Workflow and Extending to a New Database

1. Install Python and frontend dependencies.
2. Configure database access and explicit schema mappings.
3. Test connections, discover objects and review mappings.
4. Run a clean baseline with Full, then run deliberate mismatch fixtures in
  isolated databases. Never mutate production data to test the validator.
5. Review individual checks and incomplete/unsupported statuses, not only totals.
6. Configure persistent host report/log storage before container deployment.
7. Run datatype certification for each required version pair and retain evidence.

Limits: object presence/signature checks do not prove view/routine/trigger behavior;
there is no shared source/target snapshot, job-resume service or automatic data
repair. A completed run can have a FAIL outcome. See
[report semantics](../documentation/reports-and-logs.md) for status and storage details.

# Extending to a New Database

1. Create `app/adapters/<db>/` implementing `DatabaseAdapter` (all DB-specific SQL
   lives here).
2. Declare its `DatabaseCapabilities`.
3. Add a type-mapping YAML under `config/type_mappings/`.
4. Register a lazy loader in `app/adapters/factory.py`.

The engine, comparison and validators require no changes.
