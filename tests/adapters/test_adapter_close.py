"""A failed or timed-out close must not leave a dead connection attached to the adapter."""

from __future__ import annotations

import pytest

from app.adapters.factory import adapter_factory
from app.core.config import DatabaseConnectionConfig
from app.core.enums import DatabaseType


class _BrokenCloseConnection:
    def close(self) -> None:
        raise RuntimeError("close failed")


@pytest.mark.parametrize("db_type", [
    DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL, DatabaseType.MYSQL,
    DatabaseType.SQLSERVER,
])
async def test_failed_close_detaches_the_connection_so_the_next_call_reconnects(
    db_type, monkeypatch
) -> None:
    adapter = adapter_factory.create(DatabaseConnectionConfig(
        type=db_type, host="h", database="d", service="s", username="u", password="p"))
    created: list[object] = []

    async def create() -> object:
        connection = _BrokenCloseConnection()
        created.append(connection)
        return connection

    monkeypatch.setattr(adapter, "_create_connection", create)
    await adapter.connect()
    with pytest.raises(RuntimeError, match="close failed"):
        await adapter.close()
    assert adapter._connection is None
    await adapter.connect()
    assert len(created) == 2 and adapter._connection is created[1]
