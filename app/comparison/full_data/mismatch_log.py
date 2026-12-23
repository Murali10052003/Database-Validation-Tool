"""JSONL log of mismatched keys, one record per mismatched row.

Records are ``{"kind", "key", "partition"}``, written the moment a mismatch is found, so the
file is in key order and survives a crash. After the column drill-down, one extra record per
drilled changed key is appended: ``{"kind": "changed_columns", "key", "partition",
"differing_columns"}`` (names only). A reader joins ``changed`` and ``changed_columns`` by key.
Row values are never written: only keys, kinds, counts and column names.
Counters are kept elsewhere and are never capped; this log only decides how many *keys* are
persisted. The package is I/O-free, so the destination is an injected :class:`MismatchSink`
(a file per table partition, supplied by the validator) and free disk space is an injected
callable.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from app.comparison.full_data.keyed_merge import MergeKind
from app.comparison.full_data.keys import NormalizedKey


class MismatchSink(Protocol):
    def write(self, line: str) -> None:
        """Append one JSONL line (without the newline)."""

    def flush(self) -> int:
        """Make everything durable and return the size in bytes (a resume offset)."""

    def close(self) -> None: ...


@dataclass(frozen=True)
class MismatchLimits:
    # 0 = unlimited. Applies to keys persisted per table across all of its partitions.
    max_keys_per_table: int = 10_000_000
    # 0 disables the guard.
    min_free_disk_mb: int = 1024
    sample_keys_per_kind: int = 20
    # The free-space probe costs a syscall; ask on the first write and every N writes.
    disk_check_every: int = 1000


_JSON_SAFE_INT = 2**53 - 1


def key_to_json(key: NormalizedKey) -> list[Any]:
    """A JSON-safe rendering of a normalised key (keys only; never row values).

    Integers beyond +/-(2**53-1) and every non-integral decimal become strings, because JSON
    readers commonly hold numbers as doubles and would silently round a 38-digit key.
    """
    rendered: list[Any] = []
    for element in key:
        if isinstance(element, Decimal):
            if element == int(element):
                whole = int(element)
                rendered.append(whole if abs(whole) <= _JSON_SAFE_INT else str(whole))
            else:
                rendered.append(str(element))
        elif isinstance(element, int) and not isinstance(element, bool):
            rendered.append(element if abs(element) <= _JSON_SAFE_INT else str(element))
        elif isinstance(element, datetime):
            rendered.append(element.isoformat())
        elif isinstance(element, (bytes, bytearray)):
            rendered.append("0x" + bytes(element).hex())
        else:
            rendered.append(element)
    return rendered


class TableMismatchBudget:
    """How many keys a table may still persist, shared by all of its partitions."""

    def __init__(self, limits: MismatchLimits) -> None:
        self.limits = limits
        self.keys_written = 0
        self.keys_truncated = False
        self.truncation_reason: str | None = None

    def stop(self, reason: str) -> None:
        self.keys_truncated = True
        self.truncation_reason = self.truncation_reason or reason

    def release(self, count: int) -> None:
        """Give back keys a discarded (retried) partition attempt had written.

        The truncation flags stay: another partition may already have dropped keys while the
        discarded attempt held the budget, so ``keys_truncated`` is a safe over-statement.
        """
        self.keys_written = max(self.keys_written - count, 0)

    @property
    def exhausted(self) -> bool:
        cap = self.limits.max_keys_per_table
        return self.truncation_reason == "low_disk" or (cap > 0 and self.keys_written >= cap)


class MismatchLog:
    """Mismatch records of one partition of one table."""

    def __init__(
        self,
        *,
        partition: int,
        budget: TableMismatchBudget,
        sink: MismatchSink | None = None,
        free_disk_mb: Callable[[], float] | None = None,
    ) -> None:
        self.partition = partition
        self.budget = budget
        self.keys_written = 0
        # First N keys per kind, kept for the report whatever happens to the file.
        self.samples: dict[str, list[list[Any]]] = {}
        self._sink = sink
        self._free_disk_mb = free_disk_mb
        self._since_disk_check: int | None = None
        self._dirty = False
        # ``changed_columns`` records written (they never count against the key cap).
        self.column_records_written = 0

    def record(
        self,
        kind: MergeKind,
        key: NormalizedKey,
        differing_columns: Sequence[str] | None = None,
    ) -> bool:
        """Remember the key; returns whether it was also persisted."""
        rendered = key_to_json(key)
        samples = self.samples.setdefault(kind.value, [])
        if len(samples) < self.budget.limits.sample_keys_per_kind:
            samples.append(rendered)
        if self._sink is None or not self._may_write():
            return False
        entry: dict[str, Any] = {"kind": kind.value, "key": rendered, "partition": self.partition}
        if differing_columns is not None:
            entry["differing_columns"] = list(differing_columns)
        self._sink.write(json.dumps(entry, ensure_ascii=True, separators=(",", ":")))
        self.keys_written += 1
        self.budget.keys_written += 1
        self._dirty = True
        return True

    def record_columns(self, key: NormalizedKey, differing_columns: Sequence[str]) -> bool:
        """Append the drill-down result of a key already logged as ``changed``.

        The record is ``{"kind": "changed_columns", "key", "partition", "differing_columns"}``;
        readers join it to the ``changed`` record by key. These records are bounded by the
        drill-down limit, so they do not count against ``max_keys_per_table``, but they still
        stop at the low-disk guard.
        """
        if self._sink is None or not self._may_write(count_against_cap=False):
            return False
        entry = {"kind": "changed_columns", "key": key_to_json(key), "partition": self.partition,
                 "differing_columns": list(differing_columns)}
        self._sink.write(json.dumps(entry, ensure_ascii=True, separators=(",", ":")))
        self.column_records_written += 1
        self._dirty = True
        return True

    def _may_write(self, count_against_cap: bool = True) -> bool:
        budget = self.budget
        if count_against_cap and budget.exhausted:
            budget.stop("max_keys")
            return False
        if budget.truncation_reason == "low_disk":
            return False
        limits = budget.limits
        if self._free_disk_mb is not None and limits.min_free_disk_mb > 0:
            every = limits.disk_check_every
            due = self._since_disk_check is None or self._since_disk_check >= every
            if due:
                self._since_disk_check = 0
                if self._free_disk_mb() < limits.min_free_disk_mb:
                    budget.stop("low_disk")
                    return False
            self._since_disk_check = (self._since_disk_check or 0) + 1
        return True

    def flush(self) -> int:
        """Durable size of the log in bytes (0 without a sink)."""
        self._dirty = False
        return self._sink.flush() if self._sink is not None else 0

    def flush_if_dirty(self) -> None:
        """Make records written since the last flush durable (cheap when there are none)."""
        if self._dirty:
            self.flush()

    def close(self) -> None:
        if self._sink is not None:
            self._sink.close()

    def discard(self) -> None:
        """Forget everything this log wrote: a partition attempt that failed and is retried.

        Its keys are given back to the table's budget and its file is removed (when the sink
        supports it), so the retry starts from nothing and nothing is counted twice.
        """
        self.budget.release(self.keys_written)
        self.keys_written = 0
        self.column_records_written = 0
        self.samples.clear()
        self._dirty = False
        if self._sink is not None:
            discard = getattr(self._sink, "discard", None)
            if discard is not None:
                discard()
            else:
                self._sink.close()
