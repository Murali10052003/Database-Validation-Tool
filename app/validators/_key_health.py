"""Key health of a table for the full data comparison: is its key served by an index?

Reading a table ``ORDER BY key`` is cheap when a usable index serves the key and expensive when
none does: the database reads the whole table and sorts it (CPU, TEMP space, a long wait). A table
whose key has no usable index in either database is therefore:

* ``ok`` when both sides are indexed (any size);
* ``warning`` when a side is not indexed and the table has at most ``unindexed_block_rows`` rows:
  it runs, and the result says why it may be slow;
* ``blocked`` when a side is not indexed and the table is bigger (or its size is unknown): it is
  not compared unless the user allows it (``allow_unindexed_tables``).

The probes read catalog metadata only; no table data is touched. A probe that fails counts as
"indexed" (unknown never blocks). Messages carry table names, key column names, engine names and
row counts only, never values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from app.core.enums import DatabaseType

Level = Literal["ok", "warning", "blocked"]

_ENGINE_NAMES = {
    DatabaseType.ORACLE: "Oracle",
    DatabaseType.AZURE_POSTGRESQL: "PostgreSQL",
}

ALLOW_HINT = "Allow it to compare with a full-table sort."


@dataclass(frozen=True)
class KeyHealth:
    table: str
    key_columns: tuple[str, ...]
    indexed_source: bool
    indexed_target: bool
    est_rows: int | None
    level: Level
    # Plain-language reason (``None`` when ok), without the "Not compared:" or similar prefix.
    reason: str | None = None
    # Engine names of the sides without a usable index, source first.
    unindexed_in: tuple[str, ...] = ()

    @property
    def unindexed(self) -> bool:
        return self.level != "ok"


def engine_names(source_type: Any, target_type: Any) -> tuple[str, str]:
    """Display names of the two engines; ``source`` / ``target`` when both are the same."""
    names = tuple(_ENGINE_NAMES.get(kind, getattr(kind, "value", str(kind)))
                  for kind in (source_type, target_type))
    return names if names[0] != names[1] else ("source", "target")  # type: ignore[return-value]


def assess_key(
    table: str, key_columns: tuple[str, ...], indexed_source: bool, indexed_target: bool,
    est_rows: int | None, threshold: int, names: tuple[str, str],
) -> KeyHealth:
    """Classify one table from the two index probes and its row estimate (pure)."""
    missing = tuple(name for name, indexed in zip(names, (indexed_source, indexed_target),
                                                  strict=True) if not indexed)
    if not missing:
        return KeyHealth(table, key_columns, indexed_source, indexed_target, est_rows, "ok")
    sides = " and ".join(missing)
    if est_rows is None:
        level: Level = "blocked"
        reason = f"the number of rows is unknown and the key has no index in {sides}"
    elif est_rows > threshold:
        level = "blocked"
        reason = f"over {threshold:,} rows and the key has no index in {sides}"
    else:
        level = "warning"
        reason = f"the key has no index in {sides}"
    return KeyHealth(table, key_columns, indexed_source, indexed_target, est_rows, level, reason,
                     missing)


async def probe_key_indexed(ctx: Any, plan: Any) -> tuple[bool, bool]:
    """Whether a usable index serves the key on the source and on the target (metadata only)."""
    verdicts: list[bool] = []
    for adapter, schema, table, columns in (
        (ctx.source_adapter, plan.schema, plan.table.name, list(plan.key.source_columns)),
        (ctx.target_adapter, plan.target_schema, plan.target_name,
         list(plan.key.target_columns)),
    ):
        try:
            verdicts.append(bool(await adapter.is_key_indexed(schema, table, columns)))
        except Exception:  # an advisory probe never blocks: unknown counts as indexed
            verdicts.append(True)
    return verdicts[0], verdicts[1]


async def key_health(ctx: Any, plan: Any, est_rows: int | None, threshold: int) -> KeyHealth:
    indexed_source, indexed_target = await probe_key_indexed(ctx, plan)
    return assess_key(
        f"{plan.schema}.{plan.table.name}", tuple(plan.key.source_columns), indexed_source,
        indexed_target, est_rows, threshold, engine_names(ctx.source_type, ctx.target_type))


def is_allowed(allowed: list[str], table: str) -> bool:
    """Whether ``SCHEMA.TABLE`` is on the allow list (case-insensitive)."""
    return table.casefold() in {name.casefold() for name in allowed}


# -- wording --------------------------------------------------------------------------------


def skipped_message(health: KeyHealth) -> str:
    return f"Not compared: {health.reason}. {ALLOW_HINT}"


def run_note(health: KeyHealth) -> str:
    """The note on the result of a table that runs although its key has no usable index."""
    columns = ", ".join(health.key_columns)
    verb = "has" if len(health.key_columns) == 1 else "have"
    sides = " and ".join(health.unindexed_in)
    return (f"{columns} {verb} no usable index in {sides}; the database read the whole table and "
            "sorted it. This can be slow and needs TEMP space.")


UNINDEXED_FALLBACK = "the key has no usable index, so the table is read as one scan and sorted"


def estimate_message(health: KeyHealth, allowed: bool) -> str:
    """The pre-run warning of one table: blocked, or allowed/small and just slow."""
    if health.level == "blocked" and not allowed:
        return f"Blocked: {health.reason}. It is not compared unless you allow a full-table sort."
    sides = " and ".join(health.unindexed_in)
    return f"No index on the key in {sides}, so it takes longer than usual."
