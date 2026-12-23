"""Whether the comparison key is served by a usable index (pure rules over catalog rows).

The full data comparison reads every table ``ORDER BY key``. With a usable index on the key the
database walks the index and streams rows; without one it reads the whole table and sorts it. The
adapters read the catalog rows (metadata only, no table data) and these functions decide.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

# Index types that can serve an ordered read. Reverse-key, function-based and bitmap indexes
# cannot, so a key backed only by one of them counts as not indexed.
ORACLE_ORDERED_INDEX_TYPES = frozenset({"NORMAL", "IOT - TOP"})


def key_served_by_index(key_columns: Sequence[str], index_rows: Iterable[Sequence[Any]]) -> bool:
    """Whether some index starts with ``key_columns`` in that order (so ORDER BY can walk it).

    ``index_rows`` holds one row per indexed column, already ordered by index and column
    position; the last item of a row is the column name and the items before it identify the
    index. A longer index still serves the key when it starts with the key columns.
    """
    columns_by_index: dict[tuple, list[str]] = {}
    for row in index_rows:
        columns_by_index.setdefault(tuple(row[:-1]), []).append(str(row[-1]))
    wanted = list(key_columns)
    return any(columns[:len(wanted)] == wanted for columns in columns_by_index.values())


def oracle_key_indexed(key_columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> bool:
    """Whether an enabled primary/unique constraint is backed by a usable index on the key.

    ``rows`` has one row per indexed column of every enabled primary or unique constraint that
    names an index, ordered by constraint and column position:
    ``(constraint_name, index_owner, index_name, index_type, index_status, unusable_parts,
    column_name)``. A constraint that is disabled, or enabled without an index (``RELY`` /
    ``NOVALIDATE`` constraints that kept none), never reaches this function with a row, so it
    counts as not indexed. A usable index is ``VALID``, or a partitioned one (``N/A``) none of
    whose partitions or subpartitions is ``UNUSABLE``; its leading columns must be the key.
    """
    columns_by_index: dict[tuple, list[str]] = {}
    usable: dict[tuple, bool] = {}
    for name, owner, index, index_type, status, unusable_parts, column in rows:
        identity = (name, owner, index)
        columns_by_index.setdefault(identity, []).append(str(column))
        usable[identity] = (
            str(index_type) in ORACLE_ORDERED_INDEX_TYPES
            and (str(status) == "VALID" or (str(status) == "N/A" and not unusable_parts)))
    wanted = list(key_columns)
    return any(usable[identity] and columns[:len(wanted)] == wanted
               for identity, columns in columns_by_index.items())
