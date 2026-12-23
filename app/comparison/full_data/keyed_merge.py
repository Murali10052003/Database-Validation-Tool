"""Merge-join of two key-ordered streams of ``(key, row_hash)``.

Push-style so an async driver can feed batches while this module stays synchronous and pure:
call :meth:`KeyedMerger.push_source` / :meth:`push_target` with whatever each side delivered,
:meth:`end_source` / :meth:`end_target` when a side is exhausted, and ask :meth:`starved` which
side the merge is waiting for. Rows are consumed as soon as both sides can be compared, so
memory stays at the rows one side delivered ahead of the other (one batch in a lockstep driver).

Matches are counted, not emitted (a 10M-row table would otherwise emit 10M events); only
mismatches are returned. Duplicates: the first row of a key stands for it in the comparison and
every further row of the same key is reported as a duplicate. Keys must be strictly increasing
on each side apart from those duplicates; a smaller key than the previous one means the two
engines ordered differently (collation, blank-padding, UTF-16 national text) and raises
:class:`OrderViolation`, so the table stops with an error instead of reporting false mismatches.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from enum import Enum
from itertools import repeat
from typing import Any, Literal, NamedTuple

from app.comparison.full_data.keys import NormalizedKey, compare_keys

Side = Literal["source", "target"]
Row = tuple[NormalizedKey, bytes]


class MergeKind(str, Enum):
    MATCH = "match"
    MISSING_IN_TARGET = "missing_in_target"
    EXTRA_IN_TARGET = "extra_in_target"
    CHANGED = "changed"
    DUPLICATE_SOURCE = "duplicate_source"
    DUPLICATE_TARGET = "duplicate_target"


class MergeEvent(NamedTuple):
    kind: MergeKind
    key: NormalizedKey
    # Opaque payloads the caller attached to the rows (for example the driver's raw key
    # tuple); never inspected here. ``source_ref`` / ``target_ref`` are None when absent.
    source_ref: Any = None
    target_ref: Any = None


class OrderViolation(Exception):
    """A side delivered a key smaller than the previous one (no key values in the message)."""

    def __init__(self, side: Side, rows_seen: int) -> None:
        super().__init__(
            f"key order mismatch between engines: the {side} stream went backwards "
            f"after {rows_seen} rows"
        )
        self.side = side
        self.rows_seen = rows_seen


@dataclass
class MergeCounts:
    source_rows: int = 0
    target_rows: int = 0
    matched: int = 0
    missing_in_target: int = 0
    extra_in_target: int = 0
    changed: int = 0
    # Rows beyond the first of a repeated key, per side.
    duplicate_source_keys: int = 0
    duplicate_target_keys: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    @property
    def mismatches(self) -> int:
        return (self.missing_in_target + self.extra_in_target + self.changed
                + self.duplicate_source_keys + self.duplicate_target_keys)


class KeyedMerger:
    def __init__(
        self,
        compare: Callable[[NormalizedKey, NormalizedKey], int] = compare_keys,
        *,
        include_matches: bool = False,
    ) -> None:
        self._compare = compare
        self._include_matches = include_matches
        self.counts = MergeCounts()
        self._buffer: dict[Side, deque[tuple]] = {"source": deque(), "target": deque()}
        self._last: dict[Side, NormalizedKey | None] = {"source": None, "target": None}
        self._ended: dict[Side, bool] = {"source": False, "target": False}

    # -- feeding ----------------------------------------------------------------------

    def push_source(self, rows: Iterable[Row], refs: Sequence[Any] | None = None
                    ) -> list[MergeEvent]:
        return self.push("source", rows, refs)

    def push_target(self, rows: Iterable[Row], refs: Sequence[Any] | None = None
                    ) -> list[MergeEvent]:
        return self.push("target", rows, refs)

    def end_source(self) -> list[MergeEvent]:
        return self.end("source")

    def end_target(self) -> list[MergeEvent]:
        return self.end("target")

    def push(self, side: Side, rows: Iterable[Row], refs: Sequence[Any] | None = None
             ) -> list[MergeEvent]:
        """Feed rows of one side; ``refs`` (one opaque payload per row) ride along to the events."""
        if self._ended[side]:
            raise ValueError(f"The {side} stream was already ended")
        if refs is not None and hasattr(rows, "__len__") and len(rows) != len(refs):
            raise ValueError("refs must have one entry per row")
        events: list[MergeEvent] = []
        counts, buffer, last = self.counts, self._buffer[side], self._last[side]
        compare = self._compare
        pairs = zip(rows, refs if refs is not None else repeat(None), strict=False)
        for (key, row_hash), ref in pairs:
            if side == "source":
                counts.source_rows += 1
            else:
                counts.target_rows += 1
            if last is not None:
                order = compare(key, last)
                if order < 0:
                    seen = counts.source_rows if side == "source" else counts.target_rows
                    raise OrderViolation(side, seen)
                if order == 0:
                    if side == "source":
                        counts.duplicate_source_keys += 1
                        events.append(MergeEvent(MergeKind.DUPLICATE_SOURCE, key))
                    else:
                        counts.duplicate_target_keys += 1
                        events.append(MergeEvent(MergeKind.DUPLICATE_TARGET, key))
                    continue
            last = key
            buffer.append((key, row_hash, ref))
        self._last[side] = last
        self._advance(events)
        return events

    def end(self, side: Side) -> list[MergeEvent]:
        self._ended[side] = True
        events: list[MergeEvent] = []
        self._advance(events)
        return events

    def discard_beyond(self, side: Side, key: NormalizedKey) -> int:
        """Drop buffered rows of ``side`` whose key is greater than ``key``; returns how many.

        Used by the row cap: target rows past the last compared source key are not part of
        the verified prefix. The dropped rows no longer count as rows of that side.
        """
        buffer = self._buffer[side]
        dropped = 0
        while buffer and self._compare(buffer[-1][0], key) > 0:
            buffer.pop()
            dropped += 1
        if side == "source":
            self.counts.source_rows -= dropped
        else:
            self.counts.target_rows -= dropped
        return dropped

    # -- state ------------------------------------------------------------------------

    def starved(self) -> frozenset[Side]:
        """Sides the merge cannot progress without: nothing buffered and not yet ended."""
        return frozenset(
            side for side in ("source", "target")
            if not self._buffer[side] and not self._ended[side]
        )

    @property
    def finished(self) -> bool:
        return all(self._ended.values()) and not any(self._buffer.values())

    @property
    def buffered_rows(self) -> int:
        return len(self._buffer["source"]) + len(self._buffer["target"])

    # -- merging ----------------------------------------------------------------------

    def _advance(self, events: list[MergeEvent]) -> None:
        source, target = self._buffer["source"], self._buffer["target"]
        counts = self.counts
        while source and target:
            (source_key, source_hash, source_ref), (target_key, target_hash, target_ref) = (
                source[0], target[0])
            order = self._compare(source_key, target_key)
            if order == 0:
                source.popleft()
                target.popleft()
                if source_hash == target_hash:
                    counts.matched += 1
                    if self._include_matches:
                        events.append(MergeEvent(MergeKind.MATCH, source_key))
                else:
                    counts.changed += 1
                    events.append(
                        MergeEvent(MergeKind.CHANGED, source_key, source_ref, target_ref))
            elif order < 0:
                source.popleft()
                counts.missing_in_target += 1
                events.append(MergeEvent(MergeKind.MISSING_IN_TARGET, source_key, source_ref))
            else:
                target.popleft()
                counts.extra_in_target += 1
                events.append(
                    MergeEvent(MergeKind.EXTRA_IN_TARGET, target_key, None, target_ref))
        if self._ended["target"]:
            while source:
                key, _, ref = source.popleft()
                counts.missing_in_target += 1
                events.append(MergeEvent(MergeKind.MISSING_IN_TARGET, key, ref))
        if self._ended["source"]:
            while target:
                key, _, ref = target.popleft()
                counts.extra_in_target += 1
                events.append(MergeEvent(MergeKind.EXTRA_IN_TARGET, key, None, ref))


def merge(
    source: Iterable[Row], target: Iterable[Row], *, include_matches: bool = False
) -> tuple[MergeCounts, list[MergeEvent]]:
    """Merge two ordered iterables; returns the counters and every event (for plain lists)."""
    merger = KeyedMerger(include_matches=include_matches)
    iterators: dict[Side, Iterator[Row]] = {"source": iter(source), "target": iter(target)}
    events: list[MergeEvent] = []
    done = object()
    while True:
        starved = merger.starved()
        if not starved:
            break
        for side in sorted(starved):
            row = next(iterators[side], done)
            events += merger.end(side) if row is done else merger.push(side, [row])
    return merger.counts, events
