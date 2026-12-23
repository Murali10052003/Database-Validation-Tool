"""Adapter members used by the connection pool: health, reset, ping, limits, binary session."""

from __future__ import annotations

import pytest

from app.adapters.factory import adapter_factory
from app.core.config import DatabaseConnectionConfig
from app.core.enums import DatabaseType
from app.core.exceptions import ConnectionError as AdapterConnectionError
from app.models.database import QueryResult

ORACLE, POSTGRES = DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL


class Cursor:
    def __init__(self, log, fail_on=None):
        self.log, self.fail_on = log, fail_on
        self.closed = False

    async def execute(self, sql, params=None):
        self.log.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("ORA-01031: insufficient privileges")

    async def fetchall(self):
        return [(1,)]

    description = [("X",)]

    async def close(self):
        self.closed = True


class Connection:
    call_timeout = 7

    def __init__(self, log, *, rollback_error=None, fail_on=None, status="IDLE"):
        self.log, self.rollback_error, self.fail_on = log, rollback_error, fail_on
        self.rollbacks = 0
        self.closed = False
        self.info = type("Info", (), {"transaction_status": type("S", (), {"name": status})()})()

    def cursor(self):
        return Cursor(self.log, self.fail_on)

    async def rollback(self):
        self.rollbacks += 1
        if self.rollback_error:
            raise self.rollback_error

    async def close(self):
        self.closed = True


def adapter_for(db_type, monkeypatch, **connection_kwargs):
    adapter = adapter_factory.create(DatabaseConnectionConfig(
        type=db_type, host="h", database="d", service="s", username="u", password="p"))
    created = []
    log = []

    async def create():
        connection = Connection(log, **connection_kwargs)
        created.append(connection)
        return connection

    monkeypatch.setattr(adapter, "_create_connection", create)
    return adapter, created, log


@pytest.mark.parametrize("db_type", [ORACLE, POSTGRES])
async def test_by_default_a_dropped_connection_reconnects_lazily(db_type, monkeypatch):
    adapter, created, _ = adapter_for(db_type, monkeypatch)
    await adapter.connect()
    assert adapter.is_connected and adapter.healthy and adapter.lost_reason is None
    await adapter._abandon_connection()
    assert not adapter.is_connected and not adapter.healthy and adapter.lost_reason
    await adapter.connect()  # auto_reconnect is on
    assert len(created) == 2 and adapter.healthy and adapter.lost_reason is None


@pytest.mark.parametrize("db_type", [ORACLE, POSTGRES])
async def test_without_auto_reconnect_an_abandoned_connection_stays_lost(db_type, monkeypatch):
    adapter, created, _ = adapter_for(db_type, monkeypatch)
    adapter.auto_reconnect = False
    await adapter.connect()  # the first connect is always allowed
    await adapter._abandon_connection()
    with pytest.raises(AdapterConnectionError, match="automatic reconnection is disabled"):
        await adapter.connect()
    assert len(created) == 1 and not adapter.healthy


async def test_without_auto_reconnect_a_call_timeout_marks_the_oracle_adapter_unhealthy(
    monkeypatch,
):
    adapter, created, _ = adapter_for(ORACLE, monkeypatch)
    adapter.auto_reconnect = False
    await adapter.connect()
    await adapter._recover_from_timeout()  # what run_bounded does after a call timeout
    assert adapter.lost_reason == "call timeout" and not adapter.is_connected
    with pytest.raises(AdapterConnectionError):
        await adapter.connect()


async def test_an_adapter_that_was_never_connected_is_not_connected_or_healthy(monkeypatch):
    adapter, _, _ = adapter_for(ORACLE, monkeypatch)
    assert not adapter.is_connected and not adapter.healthy
    assert await adapter.ping(1) is False


async def test_ping_uses_the_engine_specific_statement_and_never_raises(monkeypatch):
    oracle, _, log = adapter_for(ORACLE, monkeypatch)
    await oracle.connect()

    async def fake(sql, parameters=None):
        log.append(sql)
        return QueryResult()

    monkeypatch.setattr(oracle, "execute_query", fake)
    assert await oracle.ping(1) is True and log[-1] == "SELECT 1 FROM DUAL"
    postgres, _, plog = adapter_for(POSTGRES, monkeypatch)
    await postgres.connect()
    monkeypatch.setattr(postgres, "execute_query", lambda sql, parameters=None: fake(sql))
    assert await postgres.ping(1) is True and log[-1] == "SELECT 1"

    async def broken(sql, parameters=None):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(oracle, "execute_query", broken)
    assert await oracle.ping(1) is False


async def test_oracle_reset_session_rolls_back_and_clears_the_call_timeout(monkeypatch):
    adapter, created, _ = adapter_for(ORACLE, monkeypatch)
    await adapter.connect()
    await adapter.reset_session()
    connection = created[0]
    assert connection.rollbacks == 1 and connection.call_timeout == 0


async def test_a_failed_reset_marks_the_session_lost_and_raises(monkeypatch):
    adapter, _, _ = adapter_for(ORACLE, monkeypatch, rollback_error=RuntimeError("gone"))
    await adapter.connect()
    with pytest.raises(AdapterConnectionError, match="reset"):
        await adapter.reset_session()
    assert adapter.lost_reason == "session reset failed"


async def test_postgres_reset_rolls_back_only_an_open_transaction(monkeypatch):
    clean, created, _ = adapter_for(POSTGRES, monkeypatch)
    await clean.connect()
    await clean.reset_session()
    assert created[0].rollbacks == 0
    busy, created, _ = adapter_for(POSTGRES, monkeypatch, status="INTRANS")
    await busy.connect()
    await busy.reset_session()
    assert created[0].rollbacks == 1


async def test_postgres_reset_restores_the_statement_timeout(monkeypatch):
    adapter, _, _ = adapter_for(POSTGRES, monkeypatch)
    await adapter.connect()
    seen = []

    async def fetch(sql, parameters=None):
        seen.append((sql, parameters))
        return QueryResult(rows=[("0",)])

    adapter._fetch = fetch
    await adapter._apply_statement_timeout(5)
    await adapter.reset_session()
    assert seen[-1][1] == {"value": "0"} and "statement_timeout" in seen[-1][0]
    assert adapter._saved_statement_timeout is None


async def test_oracle_binary_session_is_requested_only_for_pooled_sessions(monkeypatch):
    plain, _, log = adapter_for(ORACLE, monkeypatch)
    await plain.connect()
    assert log == []
    pooled, _, log = adapter_for(ORACLE, monkeypatch)
    pooled.force_binary_session = True
    await pooled.connect()
    assert log == ["ALTER SESSION SET NLS_SORT = BINARY", "ALTER SESSION SET NLS_COMP = BINARY"]


async def test_a_session_that_cannot_be_made_binary_is_not_kept(monkeypatch):
    adapter, created, _ = adapter_for(ORACLE, monkeypatch, fail_on="NLS_COMP")
    adapter.force_binary_session = True
    with pytest.raises(AdapterConnectionError, match="binary Oracle session"):
        await adapter.connect()
    assert not adapter.is_connected and created[0].closed


def scripted(adapter, answers):
    async def fetch(sql, parameters=None):
        for fragment, value in answers.items():
            if fragment in sql:
                if isinstance(value, Exception):
                    raise value
                return QueryResult(rows=[(value,)])
        return QueryResult()

    adapter._data._fetch = fetch


async def test_oracle_limit_is_the_tighter_of_the_profile_and_the_instance(monkeypatch):
    adapter, _, _ = adapter_for(ORACLE, monkeypatch)
    await adapter.connect()
    scripted(adapter, {"SESSIONS_PER_USER": "20", "username = USER": 4, "v$parameter": 100,
                       "type = 'USER'": 95})
    assert await adapter.get_connection_limit() == 5  # min(20 - 4, 100 - 95)


@pytest.mark.parametrize("answers,expected", [
    ({"SESSIONS_PER_USER": "UNLIMITED", "v$parameter": 300, "type = 'USER'": 100}, 200),
    ({"SESSIONS_PER_USER": "DEFAULT", "v$parameter": RuntimeError("ORA-00942")}, None),
    ({"SESSIONS_PER_USER": RuntimeError("ORA-00942"), "v$parameter": RuntimeError("x")}, None),
    ({"SESSIONS_PER_USER": "10", "username = USER": RuntimeError("ORA-00942")}, 10),
    ({"SESSIONS_PER_USER": "3", "username = USER": 9}, 0),  # never negative
])
async def test_oracle_limit_skips_what_it_cannot_read(monkeypatch, answers, expected):
    adapter, _, _ = adapter_for(ORACLE, monkeypatch)
    await adapter.connect()
    scripted(adapter, answers)
    assert await adapter.get_connection_limit() == expected


async def test_postgres_limit_combines_server_role_and_database_limits(monkeypatch):
    adapter, _, _ = adapter_for(POSTGRES, monkeypatch)
    await adapter.connect()
    scripted(adapter, {"max_connections": 60, "pg_roles": 12, "pg_database": 25})
    assert await adapter.get_connection_limit() == 12
    scripted(adapter, {"max_connections": 60, "pg_roles": None, "pg_database": None})
    assert await adapter.get_connection_limit() == 60  # no role or database limit set
    scripted(adapter, {"max_connections": RuntimeError("denied"), "pg_roles": RuntimeError("x"),
                       "pg_database": RuntimeError("x")})
    assert await adapter.get_connection_limit() is None


async def test_adapters_without_a_limit_probe_report_unknown(monkeypatch):
    from tests.conftest import MockAdapter

    assert await MockAdapter(ORACLE, []).get_connection_limit() is None
