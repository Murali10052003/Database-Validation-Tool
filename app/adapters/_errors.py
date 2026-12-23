"""Classify database errors so a retry policy only retries what can succeed on a fresh try.

A failed partition (or a failed pool pair) is retried only when the cause is *transient*:

* ``connection``: the session is gone (network, server restart, too many connections ...)
* ``timeout``: a call or statement exceeded its time limit (the session may be unusable)
* ``sql``: the database rejected the statement (syntax, missing object, permission ...): a
  retry would fail the same way
* ``unknown``: anything else; never retried

Classification looks at the driver's own error codes (the PostgreSQL ``sqlstate``, Oracle
``ORA-``/``DPY-`` codes), never at message text that could contain row values.
"""

from __future__ import annotations

import re
from typing import Literal

from app.core.exceptions import ConnectionError as AdapterConnectionError
from app.core.exceptions import QueryError, QueryTimeoutError

ErrorKind = Literal["connection", "timeout", "sql", "unknown"]

# PostgreSQL SQLSTATEs.
_PG_TIMEOUT = {"57014"}  # query_canceled (statement timeout)
_PG_CONNECTION = {
    "57P01", "57P02", "57P03",  # admin shutdown, crash shutdown, cannot connect now
    "53300", "53400",  # too many connections, configuration limit exceeded
    "08000", "08001", "08003", "08004", "08006", "08007", "08P01",  # connection exceptions
}
# 40001 serialization failure and 40P01 deadlock succeed on a fresh try.
_PG_TRANSIENT_SQL = {"40001", "40P01"}

_ORACLE_CODE = re.compile(r"\b(ORA-\d{5}|DPY-\d{4})\b")
_ORACLE_CONNECTION = {
    "ORA-03113", "ORA-03114", "ORA-03135", "ORA-03106", "ORA-03108",  # connection lost
    "ORA-01012", "ORA-01033", "ORA-01034", "ORA-01089", "ORA-01090",  # not logged on, shutdown
    "ORA-12170", "ORA-12541", "ORA-12543", "ORA-12571", "ORA-12514", "ORA-12521",  # cannot connect
    "ORA-00018", "ORA-00020", "ORA-00040",  # session / process limit
    "DPY-1001", "DPY-4011", "DPY-6005", "DPY-6000",  # not connected, closed, cannot connect
}
_ORACLE_TIMEOUT = {"ORA-03156", "ORA-01013", "DPY-4024"}  # call timeout, user cancelled


def classify_error(error: BaseException) -> ErrorKind:
    """What kind of failure ``error`` is (looking through ``__cause__`` / ``__context__``)."""
    saw_query_error = False
    for item in _chain(error):
        if isinstance(item, QueryTimeoutError):
            return "timeout"
        if isinstance(item, AdapterConnectionError):
            return "connection"
        if isinstance(item, QueryError):
            saw_query_error = True
        kind = _by_driver_code(item)
        if kind is not None:
            return kind
        if isinstance(item, TimeoutError):
            return "timeout"
        if isinstance(item, (OSError, EOFError)):
            return "connection"
    return "sql" if saw_query_error else "unknown"


def is_transient(kind: ErrorKind) -> bool:
    """Whether a retry on a fresh connection can succeed."""
    return kind in {"connection", "timeout"}


def retryable(error: BaseException) -> bool:
    """Convenience for the partition retry policy."""
    kind = classify_error(error)
    if is_transient(kind):
        return True
    return any(getattr(item, "sqlstate", None) in _PG_TRANSIENT_SQL for item in _chain(error))


def _chain(error: BaseException):
    seen: set[int] = set()
    item: BaseException | None = error
    while item is not None and id(item) not in seen and len(seen) < 8:
        seen.add(id(item))
        yield item
        item = item.__cause__ or item.__context__


def _by_driver_code(item: BaseException) -> ErrorKind | None:
    sqlstate = getattr(item, "sqlstate", None)
    if isinstance(sqlstate, str) and len(sqlstate) == 5:
        if sqlstate in _PG_TIMEOUT:
            return "timeout"
        if sqlstate in _PG_CONNECTION or sqlstate.startswith("08"):
            return "connection"
        return "sql"
    # Oracle drivers carry the code in the text (``ORA-03113: ...``); only the code is used.
    match = _ORACLE_CODE.search(str(item))
    if match:
        code = match.group(1)
        if code in _ORACLE_TIMEOUT:
            return "timeout"
        if code in _ORACLE_CONNECTION:
            return "connection"
        return "sql"
    return None
