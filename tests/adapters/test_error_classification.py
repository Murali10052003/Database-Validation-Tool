"""Error classification: only transient failures (lost connection, timeout) are retried."""

from __future__ import annotations

import pytest

from app.adapters._errors import classify_error, is_transient, retryable
from app.core.exceptions import ConnectionError as AdapterConnectionError
from app.core.exceptions import QueryError, QueryTimeoutError


class Driver(Exception):
    def __init__(self, text="driver error", sqlstate=None):
        super().__init__(text)
        self.sqlstate = sqlstate


def wrapped(driver, message="PostgreSQL query failed"):
    error = QueryError(message)
    error.__cause__ = driver
    return error


@pytest.mark.parametrize("sqlstate,kind", [
    ("57014", "timeout"),  # statement timeout
    ("57P01", "connection"), ("57P02", "connection"), ("57P03", "connection"),
    ("53300", "connection"), ("08006", "connection"), ("08001", "connection"),
    ("42P01", "sql"), ("42601", "sql"), ("23505", "sql"), ("28000", "sql"),
])
def test_postgres_errors_are_classified_by_sqlstate_through_the_cause_chain(sqlstate, kind):
    assert classify_error(wrapped(Driver("x", sqlstate))) == kind


@pytest.mark.parametrize("text,kind", [
    ("Oracle query failed: ORA-03113: end-of-file on communication channel", "connection"),
    ("Oracle query failed: ORA-03114: not connected to ORACLE", "connection"),
    ("Oracle query failed: ORA-03135: connection lost contact", "connection"),
    ("Oracle query failed: DPY-4011: the database or network closed the connection",
     "connection"),
    ("Oracle query failed: ORA-12541: TNS:no listener", "connection"),
    ("Oracle query failed: DPY-4024: call timeout of 300000 ms exceeded", "timeout"),
    ("Oracle query failed: ORA-03156: OCI call timed out", "timeout"),
    ("Oracle query failed: ORA-00942: table or view does not exist", "sql"),
    ("Oracle query failed: ORA-01031: insufficient privileges", "sql"),
])
def test_oracle_errors_are_classified_by_their_code(text, kind):
    assert classify_error(QueryError(text)) == kind


def test_application_level_errors():
    assert classify_error(QueryTimeoutError("Profile exceeded 5s")) == "timeout"
    assert classify_error(AdapterConnectionError("Oracle adapter is not connected.")) == "connection"
    assert classify_error(TimeoutError()) == "timeout"
    assert classify_error(TimeoutError()) == "timeout"
    assert classify_error(ConnectionResetError()) == "connection"
    assert classify_error(OSError("network unreachable")) == "connection"
    assert classify_error(QueryError("PostgreSQL query failed: something odd")) == "sql"
    assert classify_error(ValueError("bug")) == "unknown"
    assert classify_error(RuntimeError("???")) == "unknown"


def test_a_code_deeper_in_the_chain_still_counts_and_cycles_are_safe():
    inner = Driver("x", "08006")
    middle = RuntimeError("wrapper")
    middle.__cause__ = inner
    outer = QueryError("failed")
    outer.__context__ = middle
    assert classify_error(outer) == "connection"
    loop = RuntimeError("a")
    loop.__cause__ = loop
    assert classify_error(loop) == "unknown"


def test_only_connection_losses_and_timeouts_are_transient():
    assert is_transient("connection") and is_transient("timeout")
    assert not is_transient("sql") and not is_transient("unknown")


def test_retry_policy_also_retries_deadlocks_and_serialisation_failures_but_not_sql_errors():
    assert retryable(wrapped(Driver("x", "40P01"))) and retryable(wrapped(Driver("x", "40001")))
    assert retryable(QueryError("ORA-03113: lost")) and retryable(QueryTimeoutError("slow"))
    assert not retryable(wrapped(Driver("x", "42P01")))
    assert not retryable(QueryError("ORA-00942: no table")) and not retryable(ValueError("x"))


def test_classification_never_returns_message_text():
    kind = classify_error(QueryError("ORA-00942: table SECRET_VALUE_42 does not exist"))
    assert kind == "sql" and "SECRET" not in kind
