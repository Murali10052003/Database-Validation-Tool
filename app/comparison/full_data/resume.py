"""Pure helpers of resuming a full data run: value codec, plan hash and checkpoint records.

A resumable unit is one key range ("partition") of one table. When a range completes, its
counters, sample keys, mismatch file and the first changed rows (kept for the column drill-down)
are written to the catalog. A later run reuses the completed ranges and compares the rest again.

Only keys, counts and column names are stored: never row values. This module does no I/O; the
catalog and the validator move the records around.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.comparison.full_data.drilldown import NULL_IN_SOURCE, NULL_IN_TARGET

# Bump when what a checkpoint holds, or how the plan is hashed, changes: old checkpoints are then
# refused instead of misread.
CHECKPOINT_VERSION = 1

# The row of a table that is not a range: whatever the table-level drill-down produced.
TABLE_META = -1


class UnencodableValue(TypeError):
    """A key value of a type the checkpoint codec does not know (the range is not checkpointed)."""


def encode_value(value: Any) -> Any:
    """A JSON-safe form of one key value that :func:`decode_value` turns back exactly."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return {"b": value}
    if isinstance(value, int):
        return {"i": str(value)}
    if isinstance(value, Decimal):
        return {"d": str(value)}
    if isinstance(value, float):
        return {"f": repr(value)}
    if isinstance(value, datetime):  # before date: a datetime is a date
        return {"dt": value.isoformat()}
    if isinstance(value, date):
        return {"da": value.isoformat()}
    if isinstance(value, time):
        return {"t": value.isoformat()}
    if isinstance(value, timedelta):
        return {"td": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"x": bytes(value).hex()}
    if isinstance(value, UUID):
        return {"u": str(value)}
    raise UnencodableValue(type(value).__name__)


def decode_value(encoded: Any) -> Any:
    if encoded is None or isinstance(encoded, str):
        return encoded
    ((tag, payload),) = encoded.items()
    match tag:
        case "b":
            return bool(payload)
        case "i":
            return int(payload)
        case "d":
            return Decimal(payload)
        case "f":
            return float(payload)
        case "dt":
            return datetime.fromisoformat(payload)
        case "da":
            return date.fromisoformat(payload)
        case "t":
            return time.fromisoformat(payload)
        case "td":
            return timedelta(days=payload[0], seconds=payload[1], microseconds=payload[2])
        case "x":
            return bytes.fromhex(payload)
        case "u":
            return UUID(payload)
    raise ValueError(f"unknown checkpoint value tag {tag!r}")


def encode_tuple(values: tuple | None) -> list[Any] | None:
    return None if values is None else [encode_value(v) for v in values]


def decode_tuple(encoded: list[Any] | None) -> tuple | None:
    return None if encoded is None else tuple(decode_value(v) for v in encoded)


# What changes the result of a comparison: a checkpoint taken under other values is not reusable.
_CONFIG_FIELDS = ("max_rows_per_table", "exclude_lob_columns", "empty_string_is_null",
                  "timestamp_precision", "fixed_string_rtrim", "unicode_nfc")


def config_subset(full_compare: Any) -> dict[str, Any]:
    """The settings of ``full_compare`` (a config object or its dict) that decide the result."""
    get = full_compare.get if isinstance(full_compare, dict) else (
        lambda name, default=None: getattr(full_compare, name, default))
    subset = {name: get(name) for name in _CONFIG_FIELDS}
    # The tables allowed to run without a key index decide which tables are compared at all. Only
    # a non-empty list is part of the subset, so checkpoints saved before it existed stay valid.
    allowed = sorted({str(name).casefold() for name in get("allow_unindexed_tables") or []})
    if allowed:
        subset["allow_unindexed_tables"] = allowed
    return subset


def config_hash(full_compare: Any) -> str:
    return _sha({"v": CHECKPOINT_VERSION, "config": config_subset(full_compare)})


def plan_hash(*, full_compare: Any, source_table: str, target_table: str,
              source_key: list[str], target_key: list[str], source_columns: list[str],
              target_columns: list[str], omitted: list[str], encoding_version: str,
              rules: dict[str, Any], boundaries: list[tuple[tuple | None, tuple | None]]) -> str:
    """SHA-256 over everything that decides what a table's ranges would compare and how."""
    return _sha({
        "v": CHECKPOINT_VERSION, "config": config_subset(full_compare),
        "source": source_table, "target": target_table,
        "key": [source_key, target_key], "columns": [source_columns, target_columns],
        "omitted": sorted(omitted), "encoding": encoding_version, "rules": rules,
        "ranges": [[encode_tuple(low), encode_tuple(high)] for low, high in boundaries],
    })


def _sha(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class PartitionCheckpoint:
    """What a completed range leaves behind: enough to reuse it without streaming it again."""

    partition_no: int
    low: tuple | None = None
    high: tuple | None = None
    status: str = "pending"  # pending | completed | failed
    counts: dict[str, int] = field(default_factory=dict)
    row_cap_hit: bool = False
    notes: list[str] = field(default_factory=list)
    attempts: int = 1
    keys_written: int = 0
    column_records_written: int = 0
    keys_truncated: bool = False
    truncation_reason: str | None = None
    # kind -> first keys (JSON-ready, as the mismatch log renders them)
    samples: dict[str, list[list[Any]]] = field(default_factory=dict)
    # (normalised key, source raw key, target raw key) of the first changed rows
    pending_changed: list[tuple] = field(default_factory=list)
    # True when some changed rows could not be kept for the drill-down
    pending_lost: bool = False
    mismatch_file: str | None = None
    plan_hash: str = ""
    # Table-level meta row only: the drill-down result.
    column_counts: dict[str, int] = field(default_factory=dict)
    drilled: int = 0
    # Table meta row only: column -> {"null_in_target"/"null_in_source": rows} of the drilled rows.
    null_differences: dict[str, dict[str, int]] = field(default_factory=dict)
    # Table-level meta row only: (key, differing columns, NULL kinds per column) of the drilled
    # changed rows, key order. Rows saved before the kinds existed have two items.
    changed_rows: list[tuple[Any, ...]] = field(default_factory=list)

    def to_row(self) -> dict[str, Any]:
        """The catalog row (strings and numbers only)."""
        pending: list[Any] = []
        lost = self.pending_lost
        for key, source, target in self.pending_changed:
            try:
                pending.append([encode_tuple(key), encode_tuple(source), encode_tuple(target)])
            except UnencodableValue:
                lost = True
        counters = {
            "version": CHECKPOINT_VERSION, "counts": self.counts, "row_cap_hit": self.row_cap_hit,
            "notes": self.notes, "attempts": self.attempts, "keys_written": self.keys_written,
            "column_records_written": self.column_records_written,
            "keys_truncated": self.keys_truncated, "truncation_reason": self.truncation_reason,
            "samples": self.samples, "pending_changed": pending, "pending_lost": lost,
            "column_counts": self.column_counts, "drilled": self.drilled,
            "null_differences": self.null_differences,
            "changed_rows": self.changed_rows,
        }
        return {
            "partition_no": self.partition_no, "low": json.dumps(encode_tuple(self.low)),
            "high": json.dumps(encode_tuple(self.high)), "status": self.status,
            "counters_json": json.dumps(counters, separators=(",", ":")), "last_key": None,
            "mismatch_file": self.mismatch_file, "plan_hash": self.plan_hash,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> PartitionCheckpoint:
        counters = json.loads(row["counters_json"] or "{}")
        if counters.get("version") != CHECKPOINT_VERSION and row["status"] == "completed":
            raise ValueError("checkpoint written by a different version")
        pending = [(decode_tuple(k), decode_tuple(s), decode_tuple(t))
                   for k, s, t in counters.get("pending_changed", [])]
        return cls(
            partition_no=row["partition_no"], low=decode_tuple(json.loads(row["low"])),
            high=decode_tuple(json.loads(row["high"])), status=row["status"],
            counts=counters.get("counts", {}), row_cap_hit=counters.get("row_cap_hit", False),
            notes=counters.get("notes", []), attempts=counters.get("attempts", 1),
            keys_written=counters.get("keys_written", 0),
            column_records_written=counters.get("column_records_written", 0),
            keys_truncated=counters.get("keys_truncated", False),
            truncation_reason=counters.get("truncation_reason"),
            samples=counters.get("samples", {}), pending_changed=pending,
            pending_lost=counters.get("pending_lost", False),
            mismatch_file=row.get("mismatch_file"), plan_hash=row.get("plan_hash", ""),
            column_counts=counters.get("column_counts", {}), drilled=counters.get("drilled", 0),
            null_differences=counters.get("null_differences", {}),
            changed_rows=[_changed_row(entry) for entry in counters.get("changed_rows", [])])


_NULL_KINDS = frozenset({NULL_IN_TARGET, NULL_IN_SOURCE})


def _changed_row(entry: list[Any]) -> tuple[Any, ...]:
    """``(key, columns)`` or ``(key, columns, null kinds)``; a third item that is not a NULL-kind
    map (checkpoints of older versions carried other labels there) is dropped."""
    key, columns, *rest = entry
    kinds = rest[0] if rest and isinstance(rest[0], dict) else {}
    kinds = {name: kind for name, kind in kinds.items() if kind in _NULL_KINDS}
    return (key, columns, kinds) if kinds else (key, columns)


def reusable(rows: dict[int, PartitionCheckpoint]) -> dict[int, PartitionCheckpoint]:
    """The completed ranges of a table (the table meta row is not a range)."""
    return {no: cp for no, cp in rows.items() if no != TABLE_META and cp.status == "completed"}
