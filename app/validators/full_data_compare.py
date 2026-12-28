"""Full data validation: every row of every eligible table, matched by key, compared by hash.

Runs only in ``mode="full_data"`` (never through a profile or a selected check). For each table:
resolve the key and the comparable columns, stream both sides in key order concurrently
(bounded queues, bounded memory), hash the non-key columns (FDV-ENC), merge-join on the key and
log the mismatched keys. Row values are never written to results, events, logs or files: only
keys, kinds, counts and column names.

All SQL lives in the adapters; the comparison logic lives in ``app.comparison.full_data``.

Performance note: by default rows are encoded (keys normalised, columns hashed) on the event loop
(about 87k rows/s on one core, roughly 115 ms per 10k-row batch per side), which blocks the loop
for that long. With ``parallel.hash_processes`` that work moves to a process pool and the readers
keep fetching while earlier batches are being encoded (see ``_hash_pool``).
Each table uses one strategy (``parallel.strategy``): ``single_pair`` (one connection pair, CPU
work spread over processes) or ``key_ranges`` (ranges in parallel on pooled connection pairs).
A table whose non-key columns are all omitted is still compared by key presence.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters._errors import retryable
from app.adapters._key_stream import ColumnTypeInfo, KeyInterval
from app.comparison.full_data import (
    ENCODING_VERSION,
    VALUE_DIFFERS,
    ColumnSpec,
    EncodingRules,
    EtaEstimator,
    KeyedMerger,
    KeyNormalizer,
    KeyProblem,
    KeyTypeMismatch,
    KeyValueError,
    MergeCounts,
    MergeKind,
    MismatchLimits,
    MismatchLog,
    OrderViolation,
    PartitionPlan,
    PartitionRange,
    TableMismatchBudget,
    UnsupportedValueError,
    build_hashers,
    build_problem_rows,
    classify_differences,
    combine_kinds,
    compare_keys,
    dedupe_notes,
    first_failure,
    fit_memory,
    key_kind,
    key_to_json,
    merge_sample_keys,
    resolve_key,
    sum_counts,
)
from app.comparison.full_data.keys import KeyChoice
from app.comparison.full_data.partition_plan import single_range
from app.comparison.full_data.resume import (
    TABLE_META,
    PartitionCheckpoint,
    plan_hash,
    reusable,
)
from app.core.config import FullCompareConfig, get_settings
from app.core.enums import LogicalType, Severity, ValidationCategory, ValidationStatus
from app.core.exceptions import NotSupportedError
from app.core.progress import run_cancellations, run_progress, run_progress_key
from app.models.result import (
    CheckCoverage,
    FullCompareDetail,
    OmittedColumn,
    PartitionDetail,
    ValidationResult,
)
from app.models.table import TableModel
from app.validators._connection_pool import PoolAcquireTimeout
from app.validators._hash_pool import HashProcessPool, InFlight, InlineEncoder
from app.validators._key_health import (
    UNINDEXED_FALLBACK,
    is_allowed,
    key_health,
    run_note,
    skipped_message,
)
from app.validators._mismatch_files import (
    FileSink,
    free_disk_mb,
    mismatch_root,
    partition_file,
)
from app.validators._partition_planning import plan_table_partitions
from app.validators._target_lookup import TargetLookup
from app.validators.base import ValidationContext, Validator

# One progress event per table at most this often (seconds); tests lower it.
PROGRESS_INTERVAL_SECONDS = 5.0
# Smaller tables are not remembered as throughput: their time is mostly start-up latency.
MIN_ROWS_FOR_THROUGHPUT = 10_000

_END = object()
_STREAMING_LOBS = {"clob", "blob", "bfile", "long", "long_raw"}


class StallTimeout(Exception):
    """A stream did not deliver its next batch within the allowed time."""

    def __init__(self, side: str, seconds: float, first: bool) -> None:
        kind = "first batch" if first else "next batch"
        super().__init__(f"the {side} stream delivered no {kind} within {seconds:g}s")
        self.side = side


@dataclass
class _Failure:
    error: BaseException


@dataclass
class _Plan:
    schema: str
    table: TableModel
    target_schema: str
    target_name: str
    key: KeyChoice
    source_columns: list[str]
    target_columns: list[str]
    omitted: list[OmittedColumn]
    source_specs: list[ColumnSpec]
    target_specs: list[ColumnSpec]
    key_rtrim: list[bool]
    notes: list[str] = field(default_factory=list)
    # How the key can be split into ranges, and whether a text key is blank-padded.
    key_kinds: tuple[str, ...] = ()
    key_fixed_text: bool = False
    # Facts worth showing in the detail that never downgrade a clean PASS (a missing index).
    info_notes: list[str] = field(default_factory=list)


@dataclass
class _Codec:
    """What turns raw stream rows into ``(key, hash)``: built once per table."""

    source_hasher: Any
    target_hasher: Any
    normalizer: KeyNormalizer
    width: int


@dataclass
class _Outcome:
    counts: MergeCounts
    failure: str | None = None
    error: str | None = None
    order_violation: bool = False
    cancelled: bool = False
    row_cap_hit: bool = False
    last_source_key: Any = None
    cap_key: Any = None
    # The first changed rows' (key, source raw key, target raw key), kept for the drill-down only;
    # every changed key is already in the mismatch file.
    pending_changed: list = field(default_factory=list)
    column_counts: dict[str, int] = field(default_factory=dict)
    # Column -> {"null_in_target": rows, "null_in_source": rows} among the drilled rows.
    null_differences: dict[str, dict[str, int]] = field(default_factory=dict)
    drilled: int = 0
    # (key, differing columns, NULL-related kinds per column) of the changed rows the drill-down
    # looked at, in key order; columns are empty when the drill-down could not run, and the kinds
    # (third item) may be missing. Keys and column names only.
    changed_rows: list = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # The exception behind a failure, kept only to classify it (retry or not); never serialised.
    exc: BaseException | None = field(default=None, repr=False)


@dataclass
class _Range:
    """One key range of a table: its own outcome, mismatch log and file."""

    no: int
    interval: PartitionRange
    outcome: _Outcome
    log: MismatchLog | None
    relative_file: str | None
    attempts: int = 0
    # pending | running | completed | failed | cancelled
    status: str = "pending"
    # Taken from the checkpoints of the run being resumed: not streamed again.
    restored: bool = False


class _Live:
    """Counters summed over the ranges of a table: what the progress snapshot reports."""

    def __init__(self, runs: list[_Range]) -> None:
        self._runs = runs

    @property
    def source_rows(self) -> int:
        return sum(run.outcome.counts.source_rows for run in self._runs)

    @property
    def mismatches(self) -> int:
        return sum(run.outcome.counts.mismatches for run in self._runs)


@dataclass
class _Table:
    """What the ranges of one table share while it is compared."""

    ctx: ValidationContext
    config: FullCompareConfig
    plan: _Plan
    codec: _Codec
    rules: EncodingRules
    budget: TableMismatchBudget
    eta: EtaEstimator
    progress: _Progress
    fqn: str
    # The two sides' encoders (key normalisation + hashing): inline or in the process pool.
    encoders: tuple[Any, Any]
    batch_size: int
    est_rows: int | None
    # Batches per side that may be in the process pool at once (1 = inline).
    in_flight: int = 1
    runs: list[_Range] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    owners: dict[tuple, MismatchLog | None] = field(default_factory=dict)
    # Resume: the table's plan hash, rows that came from reused ranges (not read again) and
    # whether a checkpoint write has already failed (reported once).
    plan_hash: str = ""
    restored_rows: int = 0
    checkpoint_failed: bool = False

    def live(self) -> _Live:
        return _Live(self.runs)

    def partition_progress(self) -> tuple[int, int]:
        done = sum(1 for run in self.runs if run.status in {"completed", "failed", "cancelled"})
        return done, max(len(self.runs), 1)

    def log_for(self, key: tuple) -> MismatchLog | None:
        """The log of the range a drilled key belongs to."""
        return self.owners.get(key)


@dataclass
class _Progress:
    """Throttled progress events and the live snapshot of one run."""

    ctx: ValidationContext
    tables: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_emit: dict[str, float] = field(default_factory=dict)

    def tick(self, table: str, eta: EtaEstimator, counts: Any, *,
             state: str = "running", force: bool = False,
             partitions: tuple[int, int] | None = None) -> None:
        """``counts`` needs ``source_rows`` and ``mismatches`` (a MergeCounts or a live sum)."""
        now = time.monotonic()
        eta.update(counts.source_rows, now)
        if not force and now - self.last_emit.get(table, -1e9) < PROGRESS_INTERVAL_SECONDS:
            return
        self.last_emit[table] = now
        done, total = partitions or (1 if state != "running" else 0, 1)
        snapshot = {
            "state": state, "rows_done": counts.source_rows, "est_rows": eta.est_rows,
            "rows_per_sec": _rounded(eta.rows_per_sec), "eta_seconds": _rounded(eta.eta_seconds()),
            "partitions_done": done, "partitions_total": total,
            "mismatches": counts.mismatches,
        }
        self.tables[table] = snapshot
        _emit("info", "full_data_compare", "full_compare_progress", table=table,
              **{key: value for key, value in snapshot.items() if key != "state"
                 and value is not None})
        self._publish()

    def queue(self, tables: list[str]) -> None:
        """List every table up front, so the progress shows the whole run, not only the started."""
        for table in tables:
            self.tables[table] = _idle_snapshot("pending")
            _emit("info", "full_data_compare", "full_compare_table_queued", table=table)
        self._publish()

    def settle(self, table: str, status: ValidationStatus) -> None:
        """A table that ended without ever starting (skipped, unsupported, planning error)."""
        if self.tables.get(table, {}).get("state") != "pending":
            return
        failed = status == ValidationStatus.ERROR
        self.tables[table] = _idle_snapshot("failed" if failed else "skipped")
        if failed:
            _emit("warning", "full_data_compare", "full_compare_table_finished", table=table,
                  status=status.value, mismatches=0)
        else:
            _emit("info", "full_data_compare", "full_compare_table_skipped", table=table)
        self._publish()

    def cancel_all(self) -> list[str]:
        """The user cancelled the run: every table not finished is cancelled; returns the tables
        that had not even started (they get no comparison result of their own)."""
        unstarted = []
        for table, snapshot in self.tables.items():
            if snapshot["state"] in {"completed", "failed", "skipped", "cancelled"}:
                continue
            if snapshot["state"] == "pending":
                unstarted.append(table)
            self.tables[table] = {**snapshot, "state": "cancelled"}
            _emit("warning", "full_data_compare", "full_compare_table_finished", table=table,
                  status="CANCELLED", mismatches=snapshot.get("mismatches", 0))
        self._publish()
        return unstarted

    def _publish(self) -> None:
        if self.ctx.run_id:
            run_progress.publish(run_progress_key(self.ctx.run_id), {
                "state": "running", "stage": "full_data_compare", "tables": dict(self.tables)})


def _idle_snapshot(state: str) -> dict[str, Any]:
    return {"state": state, "rows_done": 0, "est_rows": None, "rows_per_sec": None,
            "eta_seconds": None, "partitions_done": 0, "partitions_total": 1, "mismatches": 0}


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


class FullDataCompareValidator(Validator):
    name = "full_data_compare"
    category = ValidationCategory.FULL_DATA

    # Set per run by ``validate``: the pool of extra pairs, whether tables share it, the process
    # pool for hashing and the lock that serialises use of the main pair.
    _pool: Any = None
    _tables_in_pool: bool = False
    _hash_pool: Any = None
    _main_lock: asyncio.Lock

    async def validate(self, ctx: ValidationContext) -> list[ValidationResult]:
        if ctx.source_model is None or ctx.target_model is None:
            return []
        config = ctx.config.validation.full_compare
        lookup = TargetLookup(ctx.mapping, ctx.target_model)
        progress = _Progress(ctx)
        results = ctx.result_buffer()
        self._main_lock = asyncio.Lock()  # the main pair serves one coroutine at a time
        self._pool = await self._open_pool(ctx, config)
        capacity = self._pool.capacity if self._pool is not None else 0
        # Tables run at the same time only when pooled pairs can serve them (the main pair is one).
        concurrent = min(config.parallel.max_parallel_tables, capacity) if capacity >= 1 else 1
        self._tables_in_pool = concurrent > 1
        self._hash_pool = None  # created when the first table big enough for it is compared
        tables = [(schema.name, table) for schema in ctx.source_model.schemas
                  if not ctx.mapping.is_excluded_schema(schema.name)
                  for table in schema.tables
                  if not ctx.mapping.is_excluded_table(schema.name, table.name)]
        progress.queue([f"{schema_name}.{table.name}" for schema_name, table in tables])

        async def compare(schema_name: str, table: TableModel) -> ValidationResult:
            result = await self._compare_table(ctx, config, schema_name, table, lookup, progress)
            progress.settle(f"{schema_name}.{table.name}", result.status)
            return result

        try:
            if concurrent <= 1:
                for schema_name, table in tables:
                    results.append(await compare(schema_name, table))
                return results
            gate = asyncio.Semaphore(concurrent)
            outputs: dict[int, ValidationResult] = {}

            async def one(index: int, schema_name: str, table: TableModel) -> None:
                async with gate:
                    result = await compare(schema_name, table)
                    results.append(result)  # persisted as soon as the table finishes
                    outputs[index] = result

            jobs = [asyncio.create_task(one(i, s, t)) for i, (s, t) in enumerate(tables)]
            try:
                await asyncio.gather(*jobs)
            except BaseException:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                raise
            return [outputs[i] for i in range(len(tables)) if i in outputs]
        except asyncio.CancelledError:
            if run_cancellations.requested(ctx.run_id):
                self._record_unstarted(ctx, progress)
            raise
        finally:
            pool, self._hash_pool = self._hash_pool, None
            if pool is not None:  # also on cancellation: no worker process outlives the run
                await pool.aclose()

    def _record_unstarted(self, ctx: ValidationContext, progress: _Progress) -> None:
        """A cancelled run still reports every table: the ones never reached are SKIPPED."""
        for table in progress.cancel_all():
            ctx.record_result(_result(
                f"{self.name}:{table}", table, table, ValidationStatus.SKIPPED, Severity.INFO,
                message="Not compared: the run was cancelled before this table started"))

    @staticmethod
    async def _open_pool(ctx: ValidationContext, config: FullCompareConfig):
        """The run's connection-pair pool, or ``None`` when parallelism is off or unavailable.

        With the ``single_pair`` strategy a table never needs a second pair, so the pool exists
        only when several tables run at the same time.
        """
        parallel = config.parallel
        if not parallel.enabled:
            return None
        if parallel.strategy == "single_pair" and parallel.max_parallel_tables <= 1:
            return None
        try:
            pool = await ctx.get_connection_pool()
        except Exception:  # no pool: every table is compared on the main pair
            return None
        return pool if pool.capacity >= 1 else None

    # -- one table --------------------------------------------------------------------

    async def _compare_table(
        self, ctx: ValidationContext, config: FullCompareConfig, schema: str, table: TableModel,
        lookup: TargetLookup, progress: _Progress,
    ) -> ValidationResult:
        source_fqn = f"{schema}.{table.name}"
        check_id = f"{self.name}:{source_fqn}"
        target = lookup.table(schema, table.name)
        if target is None:
            return _result(check_id, source_fqn, source_fqn, ValidationStatus.SKIPPED,
                           Severity.INFO, message="target table not found")
        target_schema, target_name, target_model = target
        target_fqn = f"{target_schema}.{target_name}"
        for adapter in (ctx.source_adapter, ctx.target_adapter):
            if not adapter.capabilities().ordered_key_streaming:
                return _result(check_id, source_fqn, target_fqn, ValidationStatus.NOT_SUPPORTED,
                               Severity.MEDIUM,
                               message="a database in this pair cannot stream rows in key order")

        started = time.perf_counter()
        rules = _encoding_rules(config)
        saved: dict[int, PartitionCheckpoint] = {}
        # Planning reads use the main pair, which serves one table at a time.
        async with self._main_lock:
            try:
                plan = await self._plan(ctx, config, schema, table, lookup, target_schema,
                                        target_name, target_model)
            except NotImplementedError:
                return _result(check_id, source_fqn, target_fqn, ValidationStatus.NOT_SUPPORTED,
                               Severity.MEDIUM, message="a database in this pair cannot describe "
                               "its column types for a full data comparison")
            except Exception as exc:
                return _result(check_id, source_fqn, target_fqn, ValidationStatus.ERROR,
                               Severity.HIGH, error=_describe(exc))
            if isinstance(plan, str):
                return _result(check_id, source_fqn, target_fqn, ValidationStatus.NOT_SUPPORTED,
                               Severity.MEDIUM, message=plan)
            est_rows = await self._estimate_rows(
                ctx, schema, table.name, target_schema, target_name)
            health = await key_health(ctx, plan, est_rows, config.unindexed_block_rows)
            if health.level == "blocked" and not is_allowed(
                    config.allow_unindexed_tables, health.table):
                _emit("warning", self.name, "full_compare_table_blocked", table=source_fqn,
                      reason="unindexed_key", est_rows=est_rows)
                return _result(check_id, source_fqn, target_fqn, ValidationStatus.SKIPPED,
                               Severity.MEDIUM, message=skipped_message(health))
            if health.unindexed:
                plan.info_notes.append(run_note(health))
            saved = self._saved_checkpoints(ctx, source_fqn)
            if saved:  # a resumed run keeps the ranges of the run it continues
                split, fallback = self._split_from_checkpoints(config, saved)
            elif health.unindexed:  # one scan and one sort, not one per range
                split, fallback = single_range(UNINDEXED_FALLBACK), UNINDEXED_FALLBACK
            else:
                split, fallback = await self._split(ctx, config, plan, est_rows)

        table_hash = _table_plan_hash(config, plan, rules, split.ranges)
        if any(cp.plan_hash != table_hash for cp in saved.values()):
            return _result(
                check_id, source_fqn, target_fqn, ValidationStatus.ERROR, Severity.HIGH,
                error="resume refused: the comparison plan of this table (settings, mapping, "
                      "columns, encoding or key ranges) changed since the run being resumed; "
                      "run it again from the start")
        source_hasher, target_hasher = build_hashers(plan.source_specs, plan.target_specs, rules)
        codec = _Codec(source_hasher, target_hasher, KeyNormalizer(plan.key_rtrim, rules),
                       len(plan.key.source_columns))
        encoders, in_flight = self._encoders_for(config, plan, rules, codec, est_rows)
        single_pair = config.parallel.strategy == "single_pair"
        memory = fit_memory(1 if single_pair else split.workers, config.batch_size,
                            config.queue_batches, config.parallel.memory_budget_mb,
                            in_flight=in_flight)
        t = _Table(
            ctx=ctx, config=config, plan=plan, codec=codec, rules=rules,
            budget=TableMismatchBudget(MismatchLimits(
                max_keys_per_table=config.max_mismatch_keys_per_table,
                min_free_disk_mb=config.min_free_disk_mb,
                sample_keys_per_kind=config.sample_keys_per_kind)),
            eta=EtaEstimator(est_rows), progress=progress, fqn=source_fqn, encoders=encoders,
            batch_size=memory.batch_size, est_rows=est_rows, plan_hash=table_hash,
            in_flight=in_flight)
        # single_pair: the ranges of one table run one after another, on a single pair.
        workers = (1 if single_pair or len(split.ranges) <= 1
                   else min(memory.workers, len(split.ranges)))
        if single_pair:
            use_pool = self._pool is not None and self._tables_in_pool
        else:
            use_pool = self._pool is not None and (len(split.ranges) > 1 or self._tables_in_pool)
        if memory.reduced and len(split.ranges) > 1:
            t.notes.append(f"memory budget: {memory.workers} worker(s), batches of "
                           f"{memory.batch_size:,} rows (about {memory.projected_mb:,.0f} MB)")
        agg = _Outcome(MergeCounts())
        try:
            try:
                await self._compare_ranges(t, split.ranges, workers, use_pool, saved)
                agg = self._aggregate(t)
                meta = saved.get(TABLE_META)
                if meta is not None and meta.status == "completed" and all(
                        run.restored for run in t.runs):
                    # The earlier run finished this table, drill-down included: reuse its result.
                    agg.pending_changed = []
                    agg.column_counts, agg.drilled = dict(meta.column_counts), meta.drilled
                    agg.null_differences = {c: dict(k) for c, k in meta.null_differences.items()}
                    agg.changed_rows = list(meta.changed_rows)
                    agg.notes = dedupe_notes([*agg.notes, *meta.notes])
                else:
                    before = list(agg.notes)
                    async with self._main_lock:
                        await self._drill_down(ctx, config, plan, codec, agg, None,
                                               log_for=t.log_for)
                    if agg.failure is None:
                        self._save_table(t, agg, [n for n in agg.notes if n not in before])
            except asyncio.CancelledError:
                agg = self._aggregate(t)
                agg.cancelled, agg.failure = True, "cancelled"
                partial = self._finish(t, agg, started, check_id, source_fqn, target_fqn,
                                       workers, fallback)
                self._close_logs(t)
                ctx.record_result(partial)  # survives the cancellation that is propagating
                raise
        finally:
            self._close_logs(t)
        result = self._finish(t, agg, started, check_id, source_fqn, target_fqn, workers, fallback)
        progress.tick(source_fqn, t.eta, t.live(), force=True, partitions=t.partition_progress(),
                      state="completed" if agg.failure is None else "failed")
        self._report_throughput(ctx, result, agg)
        emit_level = "info" if result.status == ValidationStatus.PASS else "warning"
        _emit(emit_level, self.name, "full_compare_table_finished", table=source_fqn,
              status=result.status.value, mismatches=agg.counts.mismatches)
        return result

    async def _split(self, ctx: ValidationContext, config: FullCompareConfig, plan: _Plan,
                     est_rows: int | None) -> tuple[PartitionPlan, str | None]:
        """The key ranges of the table, and why it stays whole when it does."""
        whole = single_range(None)
        parallel = config.parallel
        single_pair = parallel.strategy == "single_pair"
        if not parallel.enabled:
            return whole, "parallel comparison is disabled"
        if not single_pair and self._pool is None:
            return whole, "no spare connections for parallel workers"
        if config.max_rows_per_table:
            return whole, "a row limit compares a key-ordered prefix, so one worker is used"
        if single_pair:
            # The ranges run one after another on one pair: they need no spare connections, only
            # a key that an index can serve range by range.
            split = await plan_table_partitions(
                ctx, plan, est_rows, parallel.max_parallel_partitions)
            if not split.partitionable:
                return split, split.reason
            return PartitionPlan(1, split.ranges, split.reason, split.method), None
        assert self._pool is not None
        split = await plan_table_partitions(ctx, plan, est_rows, self._pool.capacity)
        if not split.partitionable:
            return split, split.reason
        try:  # make sure extra connections can really be opened before committing to the split
            async with self._pool.lease():
                pass
        except Exception as exc:
            return whole, f"could not open extra connections ({_describe(exc)})"
        return split, None

    def _encoders_for(
        self, config: FullCompareConfig, plan: _Plan, rules: EncodingRules, codec: _Codec,
        est_rows: int | None,
    ) -> tuple[tuple[Any, Any], int]:
        """The encoders of a table's two sides and how many batches per side may be in flight.

        The process pool is used only for tables the statistics show to be big enough
        (``min_rows_for_hash_pool``); it is created for the first such table and shared by the
        rest of the run. Everything else is encoded on the event loop.
        """
        parallel = config.parallel
        inline = (InlineEncoder(codec.source_hasher, codec.normalizer, codec.width),
                  InlineEncoder(codec.target_hasher, codec.normalizer, codec.width))
        processes = parallel.resolved_hash_processes()
        if processes <= 0 or est_rows is None or est_rows < parallel.min_rows_for_hash_pool:
            return inline, 1
        if self._hash_pool is None:
            self._hash_pool = HashProcessPool(processes)
        encoders = self._hash_pool.encoders(
            plan.source_specs, plan.target_specs, rules, codec.width, plan.key_rtrim, inline)
        return encoders, parallel.resolved_in_flight()

    @staticmethod
    def _report_throughput(ctx: ValidationContext, result: ValidationResult,
                           outcome: _Outcome) -> None:
        """Hand the measured rate to the catalog (only for tables big enough to be meaningful)."""
        detail = result.full_compare
        if (ctx.throughput_sink is None or detail is None or outcome.failure is not None
                or not detail.rows_per_sec or detail.source_rows < MIN_ROWS_FOR_THROUGHPUT):
            return
        with contextlib.suppress(Exception):  # remembering a rate must never fail a table
            ctx.throughput_sink(detail.workers, detail.rows_per_sec)

    async def plan_table(self, ctx: ValidationContext, schema: str,
                         table: TableModel) -> _Plan | str:
        """The comparison plan of one table, or the reason it cannot be compared.

        Used by the pre-run estimate so it applies the very same key and column rules as a run.
        """
        lookup = TargetLookup(ctx.mapping, ctx.target_model)
        target = lookup.table(schema, table.name)
        if target is None:
            return "target table not found"
        for adapter in (ctx.source_adapter, ctx.target_adapter):
            if not adapter.capabilities().ordered_key_streaming:
                return "a database in this pair cannot stream rows in key order"
        target_schema, target_name, target_model = target
        try:
            return await self._plan(ctx, ctx.config.validation.full_compare, schema, table,
                                    lookup, target_schema, target_name, target_model)
        except NotImplementedError:
            return "a database in this pair cannot describe its column types"

    async def _plan(
        self, ctx: ValidationContext, config: FullCompareConfig, schema: str, table: TableModel,
        lookup: TargetLookup, target_schema: str, target_name: str, target_model: TableModel,
    ) -> _Plan | str:
        """The key and the comparable columns, or the reason the table cannot be compared."""

        def map_column(name: str) -> str | None:
            if ctx.mapping.is_excluded_column(schema, table.name, name):
                return None
            return lookup.column(schema, table.name, name, target_model)

        key = resolve_key(table, map_column)
        if isinstance(key, KeyProblem):
            return f"{key.detail}; add a primary key or a unique key, or use the checksum check"
        source_info = {i.name: i for i in
                       await ctx.source_adapter.get_column_type_info(schema, table.name)}
        target_info = {i.name: i for i in
                       await ctx.target_adapter.get_column_type_info(target_schema, target_name)}
        key_columns = set(key.source_columns)
        for source_name, target_key in zip(key.source_columns, key.target_columns, strict=True):
            for info in (source_info.get(source_name), target_info.get(target_key)):
                if info is None or not info.orderable:
                    kind = "unknown" if info is None else info.native_type
                    return f"key column {source_name} ({kind}) cannot be ordered"

        source_columns: list[str] = []
        target_columns: list[str] = []
        source_specs: list[ColumnSpec] = []
        target_specs: list[ColumnSpec] = []
        omitted: list[OmittedColumn] = []
        for column in table.columns:
            if column.name in key_columns or ctx.mapping.is_excluded_column(
                    schema, table.name, column.name):
                continue
            target_column = lookup.column(schema, table.name, column.name, target_model)
            reason = None
            source, other = source_info.get(column.name), None
            if target_column is None:
                reason = "column missing in the target"
            else:
                other = target_info.get(target_column)
                reason = _omission_reason(source, other)
            if reason is not None:
                omitted.append(OmittedColumn(name=column.name, reason=reason))
                continue
            source_columns.append(column.name)
            target_columns.append(target_column)
            source_specs.append(_spec(source))
            target_specs.append(_spec(other))
        key_rtrim = [
            source_info[s].is_fixed_width or target_info[t].is_fixed_width
            for s, t in zip(key.source_columns, key.target_columns, strict=True)]
        kinds = tuple(
            combine_kinds(
                key_kind(source_info[s].logical_type, source_info[s].is_text),
                key_kind(target_info[t].logical_type, target_info[t].is_text))
            for s, t in zip(key.source_columns, key.target_columns, strict=True))
        fixed_text = any(
            rtrim and kind == "text" for rtrim, kind in zip(key_rtrim, kinds, strict=True))
        return _Plan(schema, table, target_schema, target_name, key, source_columns,
                     target_columns, omitted, source_specs, target_specs, key_rtrim,
                     await _ordering_notes(ctx, schema, table.name, key, target_schema,
                                           target_name), kinds, fixed_text)

    # -- streaming and merging --------------------------------------------------------

    async def _run(
        self, ctx: ValidationContext, config: FullCompareConfig, plan: _Plan,
        codec: _Codec, log: MismatchLog, tick: Callable[[MergeCounts], None],
        outcome: _Outcome, *, source_adapter: Any = None, target_adapter: Any = None,
        key_range: KeyInterval | None = None, batch_size: int | None = None,
        encoders: tuple[Any, Any] | None = None, in_flight: int = 1,
    ) -> None:
        """Stream, encode and merge one key range (or the whole table) of both databases.

        Never raises for a comparison failure: it records it in ``outcome`` (and keeps the
        exception there so a retry policy can classify it). ``source_adapter`` / ``target_adapter``
        default to the main pair; the parallel scheduler passes a leased pair.
        """
        width = codec.width
        source_encoder, target_encoder = encoders or (
            InlineEncoder(codec.source_hasher, codec.normalizer, width),
            InlineEncoder(codec.target_hasher, codec.normalizer, width))
        # The first changed rows keep their raw keys in memory, for the drill-down only.
        drill_limit = config.drill_down_limit if plan.source_columns else 0
        queues = {side: asyncio.Queue(maxsize=config.queue_batches)
                  for side in ("source", "target")}
        producers = {
            "source": asyncio.create_task(_produce(
                "source", source_adapter or ctx.source_adapter, queues["source"], plan.schema,
                plan.table.name, list(plan.key.source_columns), plan.source_columns,
                source_encoder, width, config, drill_limit > 0, key_range=key_range,
                batch_size=batch_size, in_flight=in_flight)),
            "target": asyncio.create_task(_produce(
                "target", target_adapter or ctx.target_adapter, queues["target"],
                plan.target_schema, plan.target_name, list(plan.key.target_columns),
                plan.target_columns, target_encoder, width, config, drill_limit > 0,
                key_range=key_range, batch_size=batch_size, in_flight=in_flight)),
        }
        merger = KeyedMerger()
        outcome.counts = merger.counts  # live counters, also when the run is cancelled
        cap = config.max_rows_per_table
        # One get-task per starved side; a task that is still waiting stays for the next loop.
        waiting: dict[str, asyncio.Task] = {}
        try:
            while not merger.finished:
                for side in sorted(merger.starved()):
                    if side not in waiting:
                        waiting[side] = asyncio.create_task(queues[side].get())
                await asyncio.wait(waiting.values(), return_when=asyncio.FIRST_COMPLETED)
                arrived = {side: waiting.pop(side).result()
                           for side in sorted(waiting) if waiting[side].done()}
                # A failed side is seen at once, not when the other side finally delivers.
                for item in arrived.values():
                    if isinstance(item, _Failure):
                        raise item.error
                for side, item in arrived.items():
                    for event in _consume(merger, side, item, cap, outcome, producers):
                        log.record(event.kind, event.key)  # written at once, in key order
                        if (event.kind is MergeKind.CHANGED
                                and len(outcome.pending_changed) < drill_limit):
                            outcome.pending_changed.append(
                                (event.key, event.source_ref, event.target_ref))
                    log.flush_if_dirty()  # records written so far survive a crash
                    tick(merger.counts)
                await asyncio.sleep(0)
        except OrderViolation as exc:
            outcome.order_violation = True
            _fail(outcome, "order_violation", str(exc), exc)
        except KeyTypeMismatch as exc:
            _fail(outcome, "key_type_mismatch", str(exc), exc)
        except StallTimeout as exc:
            _fail(outcome, "stall_timeout", str(exc), exc)
        except (KeyValueError, UnsupportedValueError) as exc:
            _fail(outcome, "unsupported_value", _describe(exc), exc)
        except NotSupportedError as exc:
            _fail(outcome, "not_supported", str(exc), exc)
        except Exception as exc:
            _fail(outcome, "error", _describe(exc), exc)
        finally:
            for task in (*waiting.values(), *producers.values()):
                task.cancel()
            await asyncio.gather(*waiting.values(), *producers.values(), return_exceptions=True)

    # -- key ranges -------------------------------------------------------------------

    def _make_range(self, t: _Table, no: int, interval: PartitionRange) -> _Range:
        sink, relative = self._sink(t.ctx, t.plan.schema, t.plan.table.name, no)
        log = MismatchLog(
            partition=no, budget=t.budget, sink=sink,
            free_disk_mb=(lambda s=sink: free_disk_mb(s.path)) if sink is not None else None)
        return _Range(no, interval, _Outcome(MergeCounts()), log, relative)

    async def _compare_ranges(self, t: _Table, ranges: tuple[PartitionRange, ...], workers: int,
                              use_pool: bool,
                              saved: dict[int, PartitionCheckpoint] | None = None) -> None:
        """Compare every range: one on the main pair, or many on leased pairs in parallel.

        Ranges the run being resumed already completed are restored from its checkpoints and not
        streamed again.
        """
        done = reusable(saved or {})
        t.runs = [self._restore_range(t, no, interval, done[no]) if no in done
                  else self._make_range(t, no, interval) for no, interval in enumerate(ranges)]
        self._save_checkpoints(t, t.runs)  # the plan (and what is reused) survives a crash
        pending = [run for run in t.runs if run.status != "completed"]
        if not pending:
            return
        if not use_pool:
            for run in pending:  # not split (or no spare pairs): one range after the other
                run.attempts, run.status = 1, "running"
                await self._execute_range(t, run, None)
                run.status = "completed" if run.outcome.failure is None else "failed"
                self._save_checkpoints(t, [run])
                if run.status == "failed":
                    break
            return
        gate = asyncio.Semaphore(max(workers, 1))  # at most `workers` ranges of this table at once

        async def job(run: _Range) -> None:
            async with gate:
                await self._run_in_pool(t, run, self._pool)

        tasks = [asyncio.create_task(job(run)) for run in pending]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _execute_range(self, t: _Table, run: _Range, pair: Any) -> None:
        """Stream and merge one range on ``pair`` (``None`` = the main pair)."""
        low, high = run.interval.low, run.interval.high
        key_range = None if low is None and high is None else KeyInterval(low, high)

        def tick(_counts: MergeCounts) -> None:
            t.progress.tick(t.fqn, t.eta, t.live(), partitions=t.partition_progress())

        await self._run(
            t.ctx, t.config, t.plan, t.codec, run.log, tick, run.outcome,
            source_adapter=pair.source if pair is not None else None,
            target_adapter=pair.target if pair is not None else None,
            key_range=key_range, batch_size=t.batch_size, encoders=t.encoders,
            in_flight=t.in_flight)

    async def _run_in_pool(self, t: _Table, run: _Range, pool: Any) -> None:
        """One range on a leased pair, retried on a fresh pair after a transient failure.

        A connection loss or timeout discards the pair and (up to ``retry_failed_partition``
        times) retries the range from scratch: the failed attempt's counters, keys and file are
        thrown away, so nothing is counted twice. SQL errors and order violations are not retried.
        """
        retries = t.config.parallel.retry_failed_partition
        while True:
            run.attempts += 1
            run.status = "running"
            try:
                async with pool.lease() as pair:
                    await self._execute_range(t, run, pair)
                    if run.outcome.failure is not None and _transient(run.outcome.exc):
                        pool.invalidate(pair)  # a connection-level error: replace the pair
            except PoolAcquireTimeout:
                run.attempts -= 1  # waiting for a free pair is not an attempt; keep waiting
                continue
            except asyncio.CancelledError:
                run.status = "cancelled"
                run.outcome.cancelled, run.outcome.failure = True, "cancelled"
                raise
            except Exception as exc:  # no pair could be opened (or the pool closed)
                _fail(run.outcome, "error", _describe(exc), exc)
            if run.outcome.failure is None:
                run.status = "completed"
                self._save_checkpoints(t, [run])
                return
            if _transient(run.outcome.exc) and run.attempts <= retries:
                _emit("warning", self.name, "full_compare_partition_retry", table=t.fqn,
                      partition=run.no, attempt=run.attempts)
                self._discard_attempt(t, run)
                continue
            run.status = "failed"
            self._save_checkpoints(t, [run])
            _emit("error", self.name, "full_compare_partition_failed", table=t.fqn,
                  partition=run.no, attempt=run.attempts)
            return

    def _discard_attempt(self, t: _Table, run: _Range) -> None:
        """Forget a failed attempt (counters, keys, file) before the range is tried again."""
        if run.log is not None:
            run.log.discard()
        fresh = self._make_range(t, run.no, run.interval)
        run.log, run.relative_file, run.outcome = fresh.log, fresh.relative_file, fresh.outcome

    @staticmethod
    def _close_logs(t: _Table) -> None:
        for run in t.runs:
            if run.log is not None:
                run.log.close()

    def _aggregate(self, t: _Table) -> _Outcome:
        """The table's outcome from its ranges: summed counters, first failure, merged notes."""
        runs = t.runs
        for run in runs:
            if run.status == "running":  # interrupted while running
                run.status = "cancelled"
        if (any(getattr(encoder, "fell_back", False) for encoder in t.encoders)
                and HASH_FALLBACK_NOTE not in t.notes):
            t.notes.append(HASH_FALLBACK_NOTE)
        agg = _Outcome(sum_counts(run.outcome.counts for run in runs))
        agg.failure, agg.error = first_failure(
            [(run.outcome.failure, run.outcome.error) for run in runs])
        agg.exc = next((run.outcome.exc for run in runs if run.outcome.exc is not None), None)
        agg.order_violation = any(run.outcome.order_violation for run in runs)
        agg.cancelled = any(run.status == "cancelled" for run in runs)
        agg.row_cap_hit = any(run.outcome.row_cap_hit for run in runs)
        agg.notes = dedupe_notes([*t.notes, *(note for run in runs for note in run.outcome.notes)])
        # The first changed rows of the table in key order (ranges are ordered), for the drill-down.
        limit = t.config.drill_down_limit if t.plan.source_columns else 0
        for run in runs:
            for item in run.outcome.pending_changed:
                if len(agg.pending_changed) < limit:
                    agg.pending_changed.append(item)
                    t.owners[item[0]] = run.log
        return agg

    # -- resume -------------------------------------------------------------------------

    @staticmethod
    def _saved_checkpoints(ctx: ValidationContext, fqn: str) -> dict[int, PartitionCheckpoint]:
        """The checkpoints of the run being resumed for this table (empty when unusable)."""
        rows = (ctx.resume_checkpoints or {}).get(fqn)
        if not rows:
            return {}
        try:
            saved = {no: PartitionCheckpoint.from_row(row) for no, row in rows.items()}
        except Exception:  # written by another version: the table is compared from scratch
            return {}
        numbers = sorted(no for no in saved if no != TABLE_META)
        return saved if numbers and numbers == list(range(len(numbers))) else {}

    def _split_from_checkpoints(
        self, config: FullCompareConfig, saved: dict[int, PartitionCheckpoint],
    ) -> tuple[PartitionPlan, str | None]:
        """The key ranges of the run being resumed (never re-planned: sampling is random)."""
        numbers = sorted(no for no in saved if no != TABLE_META)
        ranges = tuple(PartitionRange(saved[no].low, saved[no].high) for no in numbers)
        capacity = self._pool.capacity if self._pool is not None else 0
        workers = 1 if config.parallel.strategy == "single_pair" else max(
            1, min(len(ranges), capacity, config.parallel.max_parallel_partitions))
        return PartitionPlan(workers=workers, ranges=ranges), None

    def _restore_range(self, t: _Table, no: int, interval: PartitionRange,
                       cp: PartitionCheckpoint) -> _Range:
        """A range that an earlier run completed: counters, samples and file are taken over."""
        sink = (FileSink(mismatch_root(get_settings()) / Path(cp.mismatch_file))
                if cp.mismatch_file else None)
        log = MismatchLog(
            partition=no, budget=t.budget, sink=sink,
            free_disk_mb=(lambda s=sink: free_disk_mb(s.path)) if sink is not None else None)
        log.keys_written = cp.keys_written
        log.column_records_written = cp.column_records_written
        log.samples = {kind: [list(key) for key in keys] for kind, keys in cp.samples.items()}
        t.budget.keys_written += cp.keys_written
        if cp.keys_truncated:
            t.budget.stop(cp.truncation_reason or "max_keys")
        outcome = _Outcome(MergeCounts(**cp.counts), row_cap_hit=cp.row_cap_hit,
                           notes=list(cp.notes), pending_changed=list(cp.pending_changed))
        if cp.pending_lost:
            outcome.notes.append("column drill-down covers fewer changed rows than usual: some "
                                 "were not kept across the resume")
        t.restored_rows += outcome.counts.source_rows
        return _Range(no, interval, outcome, log, cp.mismatch_file, attempts=cp.attempts,
                      status="completed", restored=True)

    @staticmethod
    def _checkpoint_of(t: _Table, run: _Range) -> PartitionCheckpoint:
        status = run.status if run.status in {"completed", "failed"} else "pending"
        cp = PartitionCheckpoint(
            partition_no=run.no, low=run.interval.low, high=run.interval.high, status=status,
            plan_hash=t.plan_hash)
        if status == "completed":
            cp.counts = run.outcome.counts.as_dict()
            cp.row_cap_hit, cp.notes = run.outcome.row_cap_hit, list(run.outcome.notes)
            cp.attempts, cp.mismatch_file = max(run.attempts, 1), run.relative_file
            cp.pending_changed = list(run.outcome.pending_changed)
            if run.log is not None:
                cp.keys_written = run.log.keys_written
                cp.column_records_written = run.log.column_records_written
                cp.samples = {kind: list(keys) for kind, keys in run.log.samples.items()}
            cp.keys_truncated = t.budget.keys_truncated
            cp.truncation_reason = t.budget.truncation_reason
        return cp

    def _save_checkpoints(self, t: _Table, runs: list[_Range],
                          extra: list[PartitionCheckpoint] | None = None) -> None:
        """Store the checkpoints of ``runs`` (one transaction); never fails the comparison."""
        sink = t.ctx.checkpoint_sink
        if sink is None:
            return
        try:
            for run in runs:
                if run.status == "completed" and run.log is not None:
                    run.log.flush()  # the file is durable before its checkpoint says so
            sink(t.fqn, [self._checkpoint_of(t, run).to_row() for run in runs]
                 + [cp.to_row() for cp in extra or []])
        except Exception:
            if not t.checkpoint_failed:
                t.checkpoint_failed = True
                _emit("warning", self.name, "full_compare_checkpoint_failed", table=t.fqn)

    def _save_table(self, t: _Table, agg: _Outcome, drill_notes: list[str]) -> None:
        """After the drill-down: every range again (their files grew) plus the table's result."""
        meta = PartitionCheckpoint(
            partition_no=TABLE_META, status="completed", plan_hash=t.plan_hash,
            notes=drill_notes, column_counts=dict(agg.column_counts), drilled=agg.drilled,
            null_differences={c: dict(k) for c, k in agg.null_differences.items()},
            changed_rows=list(agg.changed_rows))
        self._save_checkpoints(t, t.runs, [meta])

    # -- column drill-down --------------------------------------------------------------

    async def _drill_down(
        self, ctx: ValidationContext, config: FullCompareConfig, plan: _Plan, codec: _Codec,
        outcome: _Outcome, log: MismatchLog | None, *,
        log_for: Callable[[tuple], MismatchLog | None] | None = None,
    ) -> None:
        """Name the differing columns of the first changed rows (names only, never values).

        Every changed key is already in the mismatch file; this only appends one
        ``changed_columns`` record per drilled key (to the log of the range the key belongs to
        when ``log_for`` is given). Each side is looked up with its own raw key
        values (what the driver delivered: padding, type and all), and returned rows are matched
        by normalised key. Each column is compared with the encoder the row hash used. The
        drill-down is advisory: if it cannot run, a note says why and the table result is
        unaffected.
        """
        pending, outcome.pending_changed = outcome.pending_changed, []
        if not pending:
            return
        keys = [key for key, _source_ref, _target_ref in pending]
        if outcome.failure is not None:
            outcome.changed_rows = [(key_to_json(key), []) for key in keys]
            return
        try:
            source_rows = await _fetch_by_keys(
                ctx.source_adapter, plan.schema, plan.table.name, plan.key.source_columns,
                plan.source_columns, [source for _k, source, _t in pending], keys, codec, config)
            target_rows = await _fetch_by_keys(
                ctx.target_adapter, plan.target_schema, plan.target_name,
                plan.key.target_columns, plan.target_columns,
                [target for _k, _s, target in pending], keys, codec, config)
        except NotImplementedError:
            outcome.changed_rows = [(key_to_json(key), []) for key in keys]
            outcome.notes.append("column drill-down is not supported by this database pair")
            return
        except Exception as exc:
            outcome.changed_rows = [(key_to_json(key), []) for key in keys]
            outcome.notes.append(f"column drill-down failed ({_describe(exc)})")
            return
        equal = 0
        for key in keys:
            left, right = source_rows.get(key), target_rows.get(key)
            if left is None or right is None:
                # the row vanished since it was streamed: nothing to name
                outcome.changed_rows.append((key_to_json(key), []))
                continue
            classified = classify_differences(
                codec.source_hasher, codec.target_hasher, left, right)
            names = [name for name, _kind in classified]
            target_log = log_for(key) if log_for is not None else log
            if target_log is not None:
                target_log.record_columns(key, names)
            if not names:
                equal += 1  # it matched when read again: not a drilled difference
                continue
            outcome.drilled += 1
            kinds = {name: kind for name, kind in classified if kind != VALUE_DIFFERS}
            outcome.changed_rows.append((key_to_json(key), list(names), kinds))
            for name, kind in classified:
                outcome.column_counts[name] = outcome.column_counts.get(name, 0) + 1
                if kind != VALUE_DIFFERS:
                    per_kind = outcome.null_differences.setdefault(name, {})
                    per_kind[kind] = per_kind.get(kind, 0) + 1
        if equal:
            outcome.notes.append(
                f"{equal} changed row(s) were equal when re-read (concurrent writes?)")

    # -- results ----------------------------------------------------------------------

    def _sink(self, ctx: ValidationContext, schema: str, table: str, partition: int = 0
              ) -> tuple[FileSink | None, str | None]:
        if not ctx.run_id:
            return None, None
        relative = partition_file(ctx.run_id, schema, table, partition)
        return FileSink(mismatch_root(get_settings()) / Path(relative)), relative

    async def _estimate_rows(self, ctx: ValidationContext, schema: str, table: str,
                             target_schema: str, target_name: str) -> int | None:
        estimates: list[int] = []
        for adapter, s, t in ((ctx.source_adapter, schema, table),
                              (ctx.target_adapter, target_schema, target_name)):
            with contextlib.suppress(Exception):
                value = await adapter.get_row_count_estimate(s, t)
                if value is not None and value >= 0:
                    estimates.append(value)
        return max(estimates) if estimates else None

    def _finish(
        self, t: _Table, outcome: _Outcome, started: float, check_id: str, source_fqn: str,
        target_fqn: str, workers: int, fallback: str | None,
    ) -> ValidationResult:
        plan, config, rules, budget = t.plan, t.config, t.rules, t.budget
        est_rows = t.est_rows
        counts = outcome.counts
        elapsed = time.perf_counter() - started
        failed = outcome.failure is not None
        complete = not failed and not outcome.row_cap_hit
        status = _status(counts, failed, bool(plan.omitted), outcome.row_cap_hit)
        if plan.notes and status == ValidationStatus.PASS:
            status = ValidationStatus.WARNING
        verified = counts.matched + counts.changed + counts.missing_in_target
        ranges = [run for run in t.runs]
        files = [run.relative_file for run in ranges if run.relative_file and run.log is not None
                 and (run.log.keys_written or run.log.column_records_written)]
        samples = merge_sample_keys(
            [run.log.samples for run in ranges if run.log is not None], config.sample_keys_per_kind)
        changed = outcome.changed_rows or [
            (key_to_json(key), []) for key, _source_ref, _target_ref in outcome.pending_changed]
        if not changed and config.drill_down_limit == 0:
            changed = [(key, []) for key in samples.get("changed", [])]
        detail = FullCompareDetail(
            key_columns=list(plan.key.source_columns), key_kind=plan.key.kind,
            compared_columns=list(plan.source_columns), omitted_columns=list(plan.omitted),
            encoding_version=ENCODING_VERSION, normalisation=rules.as_dict(),
            **counts.as_dict(),
            sample_keys=samples,
            problem_rows=build_problem_rows(changed, samples),
            problem_rows_total=counts.mismatches,
            keys_written=budget.keys_written,
            keys_truncated=budget.keys_truncated,
            keys_truncation_reason=budget.truncation_reason,
            mismatch_files=files,
            complete=complete, rows_verified=verified, est_rows=est_rows,
            row_cap_hit=outcome.row_cap_hit, order_violation=outcome.order_violation,
            cancelled=outcome.cancelled, failure=outcome.failure,
            notes=[*plan.notes, *plan.info_notes, *outcome.notes],
            changed_column_counts=dict(sorted(outcome.column_counts.items())),
            null_differences={c: dict(sorted(k.items()))
                              for c, k in sorted(outcome.null_differences.items())},
            drill_down_rows=outcome.drilled, workers=workers,
            partitions=[PartitionDetail(
                no=run.no, low=_bound(run.interval.low), high=_bound(run.interval.high),
                status=_range_status(run),
                rows=run.outcome.counts.source_rows, matched=run.outcome.counts.matched,
                mismatches=run.outcome.counts.mismatches, attempts=max(run.attempts, 1),
                error=run.outcome.failure, reused=run.restored) for run in ranges],
            fallback_reason=fallback,
            snapshot_consistent=False, duration_ms=int(elapsed * 1000),
            # Rows taken over from an earlier run were not read now: they do not count as speed.
            rows_per_sec=(round((counts.source_rows - t.restored_rows) / elapsed, 1)
                          if elapsed > 0 else None),
            resumed=t.ctx.resume_checkpoints is not None,
            resume_count=t.ctx.resume_count,
        )
        coverage = CheckCoverage(
            mode="full_keyed", source_rows_fetched=counts.source_rows,
            target_rows_fetched=counts.target_rows, rows_compared=counts.matched + counts.changed,
            source_rows_hashed=counts.source_rows, target_rows_hashed=counts.target_rows,
            limit=config.max_rows_per_table or None, capped=outcome.row_cap_hit,
            source_complete=complete, target_complete=complete,
            source_columns=list(plan.source_columns), target_columns=list(plan.target_columns),
            omitted_source_columns=[column.name for column in plan.omitted],
            source_order=list(plan.key.source_columns),
            target_order=list(plan.key.target_columns), snapshot_consistent=False,
            checksum_format=ENCODING_VERSION)
        return ValidationResult(
            check_id=check_id, category=ValidationCategory.FULL_DATA, object_type="TABLE",
            source_object=source_fqn, target_object=target_fqn, status=status,
            severity=_severity(status), source_value=counts.source_rows,
            target_value=counts.target_rows, differences=_differences(counts),
            error=outcome.error if status == ValidationStatus.ERROR else None,
            message=_message(counts, outcome, plan, complete,
                             (sum(1 for run in ranges if run.status in {"failed", "cancelled"}),
                              len(ranges))), coverage=coverage,
            full_compare=detail,
            validation_scope="Every row compared by key with SHA-256 over the non-key columns; "
                             "the source was not snapshot-isolated",
        )


# -- helpers --------------------------------------------------------------------------------


NATIONAL_CHARSET_NOTE = "text key sorted via national charset; no index-ordered scan"
HASH_FALLBACK_NOTE = "hashing fell back to a single core"


def _encoding_rules(config: FullCompareConfig) -> EncodingRules:
    return EncodingRules(
        empty_string_is_null=config.empty_string_is_null,
        timestamp_precision=config.timestamp_precision,
        fixed_string_rtrim=config.fixed_string_rtrim, unicode_nfc=config.unicode_nfc)


def _table_plan_hash(config: FullCompareConfig, plan: _Plan, rules: EncodingRules,
                     ranges: tuple[PartitionRange, ...]) -> str:
    """What a table's checkpoints are valid for: settings, mapping, columns, encoding, ranges."""
    return plan_hash(
        full_compare=config, source_table=f"{plan.schema}.{plan.table.name}",
        target_table=f"{plan.target_schema}.{plan.target_name}",
        source_key=list(plan.key.source_columns), target_key=list(plan.key.target_columns),
        source_columns=list(plan.source_columns), target_columns=list(plan.target_columns),
        omitted=[column.name for column in plan.omitted], encoding_version=ENCODING_VERSION,
        rules=rules.as_dict(), boundaries=[(r.low, r.high) for r in ranges])


async def measure_rows_per_sec(ctx: ValidationContext, plan: _Plan, seconds: float) -> float | None:
    """Calibrate: run the real stream+hash pipeline on one table for ``seconds``.

    Both sides are streamed, normalised and hashed in lock step (like the merge consumes them),
    the rows are discarded and nothing is written. The start-up of the first batch (the database
    may sort first) is excluded. Returns ``None`` if too little data arrived to measure.
    """
    config = ctx.config.validation.full_compare
    rules = _encoding_rules(config)
    source_hasher, target_hasher = build_hashers(plan.source_specs, plan.target_specs, rules)
    normalizer = KeyNormalizer(plan.key_rtrim, rules)
    width = len(plan.key.source_columns)
    queues = {side: asyncio.Queue(maxsize=config.queue_batches) for side in ("source", "target")}
    producers = [
        asyncio.create_task(_produce(
            "source", ctx.source_adapter, queues["source"], plan.schema, plan.table.name,
            list(plan.key.source_columns), plan.source_columns,
            InlineEncoder(source_hasher, normalizer, width), width, config, False)),
        asyncio.create_task(_produce(
            "target", ctx.target_adapter, queues["target"], plan.target_schema, plan.target_name,
            list(plan.key.target_columns), plan.target_columns,
            InlineEncoder(target_hasher, normalizer, width), width, config, False)),
    ]
    rows = 0
    started: float | None = None
    deadline = time.monotonic() + max(seconds, 0.0) + (config.first_batch_timeout_seconds or 0)
    try:
        while True:
            source, target = await asyncio.wait_for(
                asyncio.gather(queues["source"].get(), queues["target"].get()),
                max(deadline - time.monotonic(), 0.001))
            for item in (source, target):
                if isinstance(item, _Failure):
                    raise item.error
            if source is _END or target is _END:
                break
            now = time.monotonic()
            if started is None:  # the first batch only starts the clock
                started = now
                deadline = now + seconds
                continue
            rows += len(source[0])
            if now >= deadline:
                break
    except TimeoutError:  # the first batch never came: nothing to measure
        pass
    finally:
        for task in producers:
            task.cancel()
        await asyncio.gather(*producers, return_exceptions=True)
    if started is None or rows <= 0:
        return None
    elapsed = time.monotonic() - started
    return rows / elapsed if elapsed > 0 else None


async def _ordering_notes(ctx: ValidationContext, schema: str, table: str, key: KeyChoice,
                          target_schema: str, target_name: str) -> list[str]:
    """Caveats about how the databases had to order the key (never key values)."""
    notes: list[str] = []
    for adapter, s, t, columns in (
        (ctx.source_adapter, schema, table, list(key.source_columns)),
        (ctx.target_adapter, target_schema, target_name, list(key.target_columns)),
    ):
        with contextlib.suppress(Exception):  # an advisory probe must never fail the table
            ordering = await adapter.get_key_ordering(s, t, columns)
            if ordering.reason == "national_charset" and NATIONAL_CHARSET_NOTE not in notes:
                notes.append(NATIONAL_CHARSET_NOTE)
    return notes


def _spec(info: ColumnTypeInfo | None) -> ColumnSpec:
    assert info is not None
    return ColumnSpec(info.name, info.logical_type, fixed_width=info.is_fixed_width,
                      float32=info.is_float32)


def _omission_reason(source: ColumnTypeInfo | None, target: ColumnTypeInfo | None) -> str | None:
    if source is None or target is None:
        return "column type could not be read"
    for info in (source, target):
        if info.lob_kind in _STREAMING_LOBS:
            return f"LOB column excluded ({info.native_type})"
        if info.is_xml:
            return f"XML column excluded ({info.native_type})"
    for info in (source, target):
        if info.logical_type == LogicalType.UNKNOWN:
            return f"unsupported datatype ({info.native_type})"
    return None


async def _next(iterator: AsyncIterator[list[tuple]], seconds: float, side: str, first: bool):
    if not seconds:
        return await iterator.__anext__()
    try:
        return await asyncio.wait_for(iterator.__anext__(), seconds)
    except TimeoutError:
        raise StallTimeout(side, seconds, first) from None


async def _batches(
    side: str, adapter: Any, schema: str, table: str, key_columns: list[str], columns: list[str],
    config: FullCompareConfig, key_range: KeyInterval | None, batch_size: int | None,
) -> AsyncIterator[list[tuple]]:
    """The raw batches of one side (optionally one key range), with the stall timeouts.

    The timeouts apply to fetching only; the cursor is closed when the generator is closed.
    """
    extra = {} if key_range is None else {"key_range": key_range}
    stream = adapter.stream_rows_by_key(
        schema, table, key_columns, [*key_columns, *columns],
        batch_size=batch_size or config.batch_size, **extra)
    async with contextlib.aclosing(stream) as batches:
        iterator = batches.__aiter__()
        first = True
        while True:
            seconds = config.first_batch_timeout_seconds if first else (
                config.stall_timeout_seconds)
            try:
                batch = await _next(iterator, seconds, side, first)
            except StopAsyncIteration:
                return
            first = False
            yield batch


async def _produce(
    side: str, adapter: Any, queue: asyncio.Queue, schema: str, table: str, key_columns: list[str],
    columns: list[str], encoder: Any, width: int, config: FullCompareConfig, keep_raw: bool, *,
    key_range: KeyInterval | None = None, batch_size: int | None = None, in_flight: int = 1,
) -> None:
    """Stream one side (optionally one key range), encode it, and hand batches to the merge.

    Batches are ``(rows, raw_keys)``: ``rows`` are ``(normalised key, hash)`` and ``raw_keys`` are
    the driver's own key tuples (kept only when a drill-down may need to look the rows up again,
    otherwise ``None``).

    An inline encoder works on the event loop, one batch at a time. A pool encoder lets up to
    ``in_flight`` batches be encoded at once while reading continues; results reach the queue in
    fetch order. Memory per side is at most ``(in_flight + queue_batches)`` batches plus the one
    being read.
    """
    batches = _batches(side, adapter, schema, table, key_columns, columns, config, key_range,
                       batch_size)
    if encoder.pooled:
        await _produce_pooled(batches, queue, encoder, width, keep_raw, in_flight)
        return
    try:
        async with contextlib.aclosing(batches) as source:
            async for batch in source:
                keys, hashes = encoder.encode(batch)
                raw = [tuple(row[:width]) for row in batch] if keep_raw else None
                await queue.put((list(zip(keys, hashes, strict=True)), raw))
        await queue.put(_END)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        await queue.put(_Failure(exc))


async def _produce_pooled(
    batches: AsyncIterator[list[tuple]], queue: asyncio.Queue, encoder: Any, width: int,
    keep_raw: bool, in_flight: int,
) -> None:
    """A reader submits batches to the process pool; a deliverer queues results in fetch order."""
    flight = InFlight(in_flight)

    async def read() -> None:
        try:
            async with contextlib.aclosing(batches) as source:
                while True:
                    await flight.wait_for_room()  # backpressure: the oldest batch must finish
                    try:
                        batch = await source.__anext__()
                    except StopAsyncIteration:
                        break
                    raw = [tuple(row[:width]) for row in batch] if keep_raw else None
                    flight.add((encoder.submit(batch), raw))
            flight.add(_END, marker=True)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # delivered after the batches fetched before it
            flight.add(_Failure(exc), marker=True)

    async def deliver() -> None:
        try:
            while True:
                marker, item = await flight.oldest()
                if marker:
                    await queue.put(item)
                    flight.pop()
                    return
                task, raw = item
                keys, hashes = await task
                await queue.put((list(zip(keys, hashes, strict=True)), raw))
                flight.pop()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            reader.cancel()
            await queue.put(_Failure(exc))

    reader = asyncio.create_task(read())
    deliverer = asyncio.create_task(deliver())
    try:
        await deliverer
    finally:
        stray = [task for task, _raw in flight.pending()]
        for task in (reader, deliverer, *stray):
            task.cancel()
        await asyncio.gather(reader, deliverer, *stray, return_exceptions=True)


def _consume(merger: KeyedMerger, side: str, item: object, cap: int, outcome: _Outcome,
             producers: dict[str, asyncio.Task]) -> list:
    """Feed one queue item to the merge, applying the per-table row cap in key order."""
    if item is _END:
        return merger.end(side)  # type: ignore[arg-type]
    rows, refs = item  # type: ignore[misc]
    if side == "source":
        if cap:
            done = merger.counts.source_rows
            if done >= cap:  # rows exist beyond the cap: it really cut the table short
                return _cut_source(merger, outcome, producers)
            if done + len(rows) > cap:
                keep = cap - done
                rows = rows[:keep]
                refs = refs[:keep] if refs is not None else None
                events = merger.push("source", rows, refs)
                outcome.last_source_key = rows[-1][0]
                return events + _cut_source(merger, outcome, producers)
        events = merger.push("source", rows, refs)
        if rows:
            outcome.last_source_key = rows[-1][0]
        return events
    if outcome.cap_key is not None:  # target rows past the verified source prefix are ignored
        keep = len(rows)
        for index, row in enumerate(rows):
            if compare_keys(row[0], outcome.cap_key) > 0:
                keep = index
                break
        events = merger.push("target", rows[:keep], refs[:keep] if refs is not None else None)
        if keep < len(rows):
            producers["target"].cancel()
            events += merger.end("target")
        return events
    return merger.push("target", rows, refs)


def _cut_source(merger: KeyedMerger, outcome: _Outcome,
                producers: dict[str, asyncio.Task]) -> list:
    """The row cap ended the source early: compare only the target prefix up to its last key."""
    outcome.row_cap_hit = True
    outcome.cap_key = outcome.last_source_key
    producers["source"].cancel()
    merger.discard_beyond("target", outcome.cap_key)
    return merger.end("source")


async def _fetch_by_keys(
    adapter: Any, schema: str, table: str, key_columns: tuple[str, ...], columns: list[str],
    lookup_keys: list[tuple], normalized_keys: list[tuple], codec: _Codec,
    config: FullCompareConfig,
) -> dict[tuple, tuple]:
    """Compared-column values of the rows behind ``lookup_keys``, keyed by normalised key.

    ``lookup_keys`` are this side's raw driver key values (what the database compares against
    its own column, padding and type included); returned rows are matched by *normalised* key.
    ``normalized_keys`` are the keys the caller expects, so rows for anything else are ignored.
    """
    selected = [*key_columns, *columns]
    fetch = adapter.fetch_rows_by_keys(schema, table, list(key_columns), selected, lookup_keys)
    rows = await asyncio.wait_for(fetch, config.stall_timeout_seconds or None)
    wanted = set(normalized_keys)
    found: dict[tuple, tuple] = {}
    for row in rows:
        key = codec.normalizer(row[:codec.width])
        if key in wanted:
            found.setdefault(key, tuple(row[codec.width:]))
    return found


def _transient(exc: BaseException | None) -> bool:
    """Whether a failed range can succeed on a fresh pair (connection loss, timeout, stall)."""
    return exc is not None and (isinstance(exc, StallTimeout) or retryable(exc))


def _bound(value: tuple | None) -> list[Any] | None:
    return None if value is None else key_to_json(value)


def _range_status(run: _Range) -> str:
    if run.status in {"pending", "running", "completed", "failed", "cancelled"}:
        return run.status
    return "failed"


def _fail(outcome: _Outcome, failure: str, error: str, exc: BaseException | None = None) -> None:
    outcome.failure, outcome.error, outcome.exc = failure, error, exc


def _describe(exc: BaseException) -> str:
    """Exception class plus a database error code; driver text can echo row values.

    A PostgreSQL driver exposes the SQLSTATE as ``.sqlstate`` (its message does not contain
    it), possibly on a wrapped cause, so the exception chain is searched for one; otherwise
    the shared ORA-/SQLSTATE text matcher is used.
    """
    from app.services.run_log_service import error_code  # lazy: services import the engine

    seen: set[int] = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        code = getattr(error, "sqlstate", None)
        if isinstance(code, str) and len(code) == 5:
            return f"{type(exc).__name__}: SQLSTATE {code}"
        error = error.__cause__ or error.__context__
    return f"{type(exc).__name__}: {error_code(exc)}"


def _emit(level: str, stage: str, event: str, **details: Any) -> None:
    from app.services.run_log_service import emit  # lazy: services import the engine

    emit(level, stage, event, **details)


def _status(counts: MergeCounts, failed: bool, omitted: bool, row_cap_hit: bool
            ) -> ValidationStatus:
    if counts.mismatches:
        return ValidationStatus.FAIL
    if failed:
        return ValidationStatus.ERROR
    if omitted or row_cap_hit:
        return ValidationStatus.WARNING
    return ValidationStatus.PASS


def _severity(status: ValidationStatus) -> Severity:
    return {
        ValidationStatus.PASS: Severity.INFO, ValidationStatus.WARNING: Severity.MEDIUM,
        ValidationStatus.FAIL: Severity.HIGH, ValidationStatus.ERROR: Severity.HIGH,
    }.get(status, Severity.MEDIUM)


def _differences(counts: MergeCounts) -> list[str]:
    parts = [
        (counts.changed, "changed"), (counts.missing_in_target, "missing in target"),
        (counts.extra_in_target, "extra in target"),
        (counts.duplicate_source_keys, "duplicate rows for a source key"),
        (counts.duplicate_target_keys, "duplicate rows for a target key")]
    return [f"{count:,} {label}" for count, label in parts if count]


def _message(counts: MergeCounts, outcome: _Outcome, plan: _Plan, complete: bool,
             ranges: tuple[int, int] | None = None) -> str:
    key_only = not plan.source_columns and bool(plan.omitted)
    key_only_note = f"only key presence compared; {len(plan.omitted)} column(s) omitted"
    differences = _differences(counts)
    notes = [*plan.notes, *outcome.notes]
    if key_only and not differences and not outcome.failure and not outcome.row_cap_hit:
        return "; ".join([key_only_note, *notes])
    text = " · ".join(differences) or "all rows match"
    text += f" of {counts.source_rows:,} source rows"
    if outcome.row_cap_hit:
        text += " (row cap reached; remaining rows not compared)"
    if outcome.failure:
        text += f" — incomplete: {outcome.failure.replace('_', ' ')}"
        if ranges is not None and ranges[1] > 1 and ranges[0]:
            text += f" ({ranges[0]} of {ranges[1]} ranges did not finish)"
    if key_only:
        text += f"; {key_only_note}"
    elif plan.omitted:
        text += f"; {len(plan.omitted)} column(s) omitted"
    for note in notes:
        text += f"; {note}"
    return text


def _result(check_id: str, source: str, target: str, status: ValidationStatus,
            severity: Severity, **kwargs: Any) -> ValidationResult:
    return ValidationResult(
        check_id=check_id, category=ValidationCategory.FULL_DATA, object_type="TABLE",
        source_object=source, target_object=target, status=status, severity=severity, **kwargs)
