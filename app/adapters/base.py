"""Abstract adapter interface.

An adapter is the *only* place database-specific SQL and driver code may live. The
interface is capability-aware: callers check :meth:`DatabaseAdapter.capabilities`
before requesting objects a database may not support.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from types import TracebackType

from app.adapters._key_stream import ColumnTypeInfo, KeyInterval, KeyOrdering, TableStats
from app.adapters._profile import KeyRange, ProfileRequest, TableProfile
from app.core.config import DatabaseConnectionConfig
from app.core.exceptions import ConnectionError, NotSupportedError, QueryError, QueryTimeoutError
from app.models.capabilities import DatabaseCapabilities
from app.models.column import ColumnModel
from app.models.constraint import ConstraintModel
from app.models.database import ConnectionResult, DatabaseInfo, QueryResult
from app.models.index import IndexModel
from app.models.partition import PartitionModel
from app.models.routine import RoutineModel
from app.models.schema import SchemaModel
from app.models.sequence import SequenceModel
from app.models.table import TableModel
from app.models.trigger import TriggerModel
from app.models.view import ViewModel


class DatabaseAdapter(ABC):
    """Canonical interface every database adapter implements."""

    # Connection health for pooled use (the full-data connection pool sets ``auto_reconnect``
    # to False: a lost connection then marks the adapter unhealthy instead of silently
    # reconnecting, so the pool can replace the whole pair).
    auto_reconnect: bool = True
    # Oracle only: set NLS_SORT/NLS_COMP to BINARY when connecting, so text keys use the plain,
    # index-friendly path (pooled sessions only; the main session keeps its own settings).
    force_binary_session: bool = False
    _lost: str | None = None
    _ping_sql: str = "SELECT 1"

    def __init__(self, config: DatabaseConnectionConfig) -> None:
        self.config = config

    # -- lifecycle ---------------------------------------------------------

    @abstractmethod
    async def connect(self) -> None:
        """Open a connection (or pool) to the database."""

    @abstractmethod
    async def close(self) -> None:
        """Close the connection and release resources."""

    # -- health (used by the connection pool) ------------------------------

    @property
    def is_connected(self) -> bool:
        return getattr(self, "_connection", None) is not None

    @property
    def lost_reason(self) -> str | None:
        """Why the connection was dropped behind the caller's back (``None`` if it was not)."""
        return self._lost

    @property
    def healthy(self) -> bool:
        return self.is_connected and self._lost is None

    def _mark_lost(self, reason: str) -> None:
        self._lost = reason

    def _require_reconnect_allowed(self) -> None:
        """Called by ``connect``: with ``auto_reconnect`` off a lost connection stays lost."""
        if self._lost is not None and not self.auto_reconnect:
            raise ConnectionError(
                f"The database connection was lost ({self._lost}) and automatic "
                "reconnection is disabled for this session"
            )

    def _mark_connected(self) -> None:
        self._lost = None

    async def ping(self, timeout: float = 5.0) -> bool:
        """Whether a trivial round trip succeeds within ``timeout`` seconds (never raises)."""
        if not self.is_connected:
            return False
        try:
            await asyncio.wait_for(self.execute_query(self._ping_sql), timeout)
        except Exception:  # includes the timeout; cancellation still propagates
            return False
        return True

    async def reset_session(self) -> None:
        """Return the session to a clean state between leases (default: nothing to reset).

        Adapters roll back any open transaction and restore statement/call timeouts.
        """
        return None

    async def get_connection_limit(self) -> int | None:
        """How many more sessions this login may open, or ``None`` if unknown/unlimited."""
        return None

    async def __aenter__(self) -> DatabaseAdapter:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    # -- connectivity / identity ------------------------------------------

    @abstractmethod
    async def test_connection(self) -> ConnectionResult:
        """Attempt to connect and run a trivial query; never raise on failure."""

    @abstractmethod
    async def get_database_info(self) -> DatabaseInfo:
        """Return engine type, platform and version."""

    async def list_databases(self) -> list[tuple[str, bool]]:
        """``(name, login may connect)`` for every user database on the server."""
        raise NotSupportedError("Listing databases is not supported for this database type")

    # -- structural discovery ---------------------------------------------

    @abstractmethod
    async def get_schemas(self, names: list[str] | None = None) -> list[SchemaModel]:
        """Return the schemas visible to the connection (without child objects).

        ``names`` restricts the catalog query itself to those schemas (matched
        case-insensitively); ``None`` returns every visible schema.
        """

    @abstractmethod
    async def get_tables(self, schema: str) -> list[TableModel]:
        """Return tables in ``schema`` (without columns)."""

    @abstractmethod
    async def get_columns(self, schema: str, table: str) -> list[ColumnModel]:
        """Return columns of ``schema.table`` in ordinal order."""

    async def get_indexes(self, schema: str, table: str) -> list[IndexModel]:
        """Return indexes of ``schema.table``. Default: none (Phase 2)."""
        return []

    async def get_constraints(self, schema: str, table: str) -> list[ConstraintModel]:
        """Return constraints of ``schema.table``. Default: none (Phase 2)."""
        return []

    async def get_sequences(self, schema: str) -> list[SequenceModel]:
        """Return sequences in ``schema``. Default: none (Phase 2)."""
        return []

    async def get_views(self, schema: str) -> list[ViewModel]:
        """Return views in ``schema``. Default: none (Phase 4)."""
        return []

    async def get_routines(self, schema: str) -> list[RoutineModel]:
        """Return routines in ``schema``. Default: none (Phase 4)."""
        return []

    async def get_triggers(self, schema: str) -> list[TriggerModel]:
        """Return triggers in ``schema``. Default: none (Phase 4)."""
        return []

    async def get_partitions(self, schema: str) -> list[PartitionModel]:
        """Return partitions in ``schema``. Default: none (Phase 4)."""
        return []

    # -- data access -------------------------------------------------------

    @abstractmethod
    async def get_row_count(self, schema: str, table: str) -> int:
        """Return the exact row count of ``schema.table``."""

    async def get_row_count_with_timeout(
        self, schema: str, table: str, timeout_seconds: float | None
    ) -> int:
        """Exact row count that gives up after ``timeout_seconds`` (see :meth:`run_bounded`)."""
        return await self.run_bounded(
            timeout_seconds,
            lambda: self.get_row_count(schema, table),
            f"Row count of {schema}.{table}",
        )

    async def run_bounded[T](
        self,
        timeout_seconds: float | None,
        call: Callable[[], Awaitable[T]],
        description: str,
    ) -> T:
        """Run ``call`` with a per-query time limit.

        Adapters enable the driver's own query timeout through the hooks below so the
        database stops the query; the default is a client-side timeout. Raises
        :class:`QueryTimeoutError` when the limit is hit. ``call`` may issue several
        statements; the limit applies to each of them.
        """
        if not timeout_seconds or timeout_seconds <= 0:
            return await call()
        native = False
        try:
            native = await self._apply_statement_timeout(timeout_seconds)
            if native:
                return await call()
            async with asyncio.timeout(timeout_seconds):
                return await call()
        except TimeoutError as exc:
            await self._recover_from_timeout()
            raise QueryTimeoutError(f"{description} exceeded {timeout_seconds:g}s") from exc
        except QueryError as exc:
            if isinstance(exc, QueryTimeoutError) or not self._is_timeout_error(exc):
                raise
            await self._recover_from_timeout()
            raise QueryTimeoutError(f"{description} exceeded {timeout_seconds:g}s") from exc
        finally:
            if native:
                await self._clear_statement_timeout()

    async def get_table_profile(
        self,
        schema: str,
        table: str,
        request: ProfileRequest,
        key_range: KeyRange | None = None,
    ) -> TableProfile:
        """Row count and numeric aggregates of one table.

        Real adapters answer this with a single scan; the default composes it from the
        individual data-access methods (one query each) and cannot restrict to a key range.
        """
        if key_range is not None:
            raise NotSupportedError("This adapter cannot profile a key range")
        profile = TableProfile()
        if request.count:
            profile.row_count = await self.get_row_count(schema, table)
        for column in request.aggregate_columns:
            profile.aggregates[column] = await self.get_numeric_aggregates(schema, table, column)
        return profile

    async def get_key_range(
        self, schema: str, table: str, column: str
    ) -> tuple[object, object] | None:
        """``(min, max)`` of a key column, ``None`` if the table is empty."""
        raise NotSupportedError("This adapter cannot read a key range")

    async def get_row_count_estimate(self, schema: str, table: str) -> int | None:
        """Approximate row count from database statistics, without scanning the table.

        Returns ``None`` when no statistics exist. The value can be stale or inexact and
        must never be presented as a verified count. Default: unsupported.
        """
        return None

    async def get_table_stats(self, schema: str, table: str) -> TableStats:
        """Row-count estimate plus the time the statistics were gathered (for pre-run estimates).

        Default: the row-count estimate without a timestamp. Adapters that can read the time the
        statistics were last gathered override it.
        """
        return TableStats(est_rows=await self.get_row_count_estimate(schema, table))

    # Hooks used by get_row_count_with_timeout; override per driver.

    async def _apply_statement_timeout(self, seconds: float) -> bool:
        """Enable a native per-query timeout. Return False if the driver has none."""
        return False

    async def _clear_statement_timeout(self) -> None:
        """Undo :meth:`_apply_statement_timeout`."""
        return None

    def _is_timeout_error(self, exc: Exception) -> bool:
        """Whether a driver error means the query hit the native timeout."""
        return False

    async def _recover_from_timeout(self) -> None:
        """Restore the connection to a usable state after a timeout."""
        return None

    async def get_numeric_aggregates(
        self, schema: str, table: str, column: str
    ) -> dict[str, object]:
        """Return ``min``/``max``/``sum``/``count`` for a numeric column. Default: empty."""
        return {}

    async def fetch_rows(
        self,
        schema: str,
        table: str,
        columns: list[str],
        order_by: list[str],
        limit: int | None = None,
    ) -> list[tuple]:
        """Return ordered rows of the given columns. Default: empty (Phase 3)."""
        return []

    def stream_rows_by_key(
        self,
        schema: str,
        table: str,
        key_columns: list[str],
        columns: list[str],
        *,
        batch_size: int,
        key_range: KeyInterval | None = None,
        after_key: tuple | None = None,
    ) -> AsyncIterator[list[tuple]]:
        """Stream ``columns`` of every row ordered by ``key_columns``, in batches of rows.

        Binary (collation-independent) key order; memory bounded by ``batch_size``.
        ``key_range`` is half-open ``[low, high)`` and ``after_key`` is exclusive; both are
        tuples with one value per key column and combine with AND. Implementations are async
        generators that always release their cursor, including on ``aclose()``, errors and
        cancellation. Adapters opt in via ``capabilities().ordered_key_streaming``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot stream rows in key order"
        )

    async def get_column_type_info(self, schema: str, table: str) -> list[ColumnTypeInfo]:
        """Per-column logical type plus LOB/XML/JSON/text flags (see :class:`ColumnTypeInfo`)."""
        raise NotImplementedError(f"{type(self).__name__} cannot describe column types")

    async def get_key_ordering(
        self, schema: str, table: str, key_columns: list[str]
    ) -> KeyOrdering:
        """Whether streaming ``table`` in key order needs a full sort (see :class:`KeyOrdering`).

        Default: no, an index can serve the order.
        """
        return KeyOrdering()

    async def is_key_indexed(self, schema: str, table: str, key_columns: list[str]) -> bool:
        """Whether a usable index on this side serves the comparison key (metadata only).

        Default: yes, so engines without the probe are never blocked by it.
        """
        return True

    async def get_key_bounds(
        self, schema: str, table: str, key_columns: list[str]
    ) -> tuple[tuple, tuple] | None:
        """``(smallest key, largest key)`` in key order, or ``None`` for an empty table.

        Used to split a numeric or date key into equal-width ranges. Adapters opt in.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot read key bounds")

    async def sample_key_boundaries(
        self, schema: str, table: str, key_columns: list[str], count: int,
        *, est_rows: int | None = None,
    ) -> list[tuple]:
        """Up to ``count - 1`` quantile boundaries of the key, from a sample, in key order.

        Used to split text, composite and skewed keys into ranges of similar size.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot sample key boundaries")

    async def explain_uses_index_range(
        self, schema: str, table: str, key_columns: list[str], interval: KeyInterval,
        columns: list[str] | None = None,
    ) -> bool | None:
        """Whether the database serves a key-range stream with an index range scan.

        ``None`` when it cannot tell (no privilege to explain, unsupported). A range that would
        scan the whole table makes splitting the table pointless.
        """
        return None

    async def fetch_rows_by_keys(
        self,
        schema: str,
        table: str,
        key_columns: list[str],
        columns: list[str],
        keys: list[tuple],
    ) -> list[tuple]:
        """Rows of ``columns`` for exactly these keys (each a tuple, one value per key column).

        Used to drill down into changed rows. ``columns`` normally starts with the key columns so
        callers can match rows to keys; rows return in no particular order and keys without a
        row are simply absent. Batched with bind variables. Adapters opt in by implementing it.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot fetch rows by key")

    async def count_orphans(
        self,
        child_schema: str,
        child_table: str,
        fk_columns: list[str],
        ref_schema: str | None,
        ref_table: str,
        ref_columns: list[str],
    ) -> int:
        """Return child rows whose non-null FK has no matching parent. Default: 0."""
        return 0

    @abstractmethod
    async def execute_query(
        self, sql: str, parameters: dict | None = None
    ) -> QueryResult:
        """Execute an arbitrary read query and return the rows."""

    # -- capabilities ------------------------------------------------------

    @abstractmethod
    def capabilities(self) -> DatabaseCapabilities:
        """Return the feature-support matrix for this database."""
