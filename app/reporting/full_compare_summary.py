"""One summary of a full-data table result, shared by the HTML and CSV exports.

The web UI builds the same line in ``fullCompareModel.ts`` (the examples in the tests of both sides
are identical). Only counts and the incomplete reason appear here: never row values.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models.result import FullCompareDetail


def compact(number: int) -> str:
    """``1,204`` below a million, ``48.2M`` and ``1.5B`` above (integer maths, half up)."""
    if number >= 999_950_000:
        tenths = (number + 50_000_000) // 100_000_000
        return f"{tenths // 10}.{tenths % 10}B"
    if number >= 1_000_000:
        tenths = (number + 50_000) // 100_000
        return f"{tenths // 10}.{tenths % 10}M"
    return f"{number:,}"


@dataclass(frozen=True)
class IncompleteInfo:
    """Why a comparison did not cover every row, as data (the wording is the renderer's)."""

    kind: str  # cancelled | order_violation | partition_failed | row_cap | failed
    failed_parts: int = 0
    total_parts: int = 0
    first_failed_no: int = 0  # zero-based number of the first failed key range
    failure: str = ""  # the machine-readable code, for kind "failed"


def incomplete_info(detail: FullCompareDetail) -> IncompleteInfo | None:
    """The reason the result is not complete, or ``None`` when every row was compared."""
    if detail.cancelled:
        return IncompleteInfo("cancelled")
    if detail.order_violation:
        return IncompleteInfo("order_violation")
    failed = [p for p in detail.partitions if p.status in {"failed", "cancelled"}]
    total = len(detail.partitions)
    if detail.failure and failed:
        return IncompleteInfo("partition_failed", len(failed), total, failed[0].no)
    if detail.row_cap_hit:
        return IncompleteInfo("row_cap")
    if not detail.complete and detail.failure:
        return IncompleteInfo("failed", failure=detail.failure)
    return None


def incomplete_reason(detail: FullCompareDetail) -> str | None:
    """Why the result is not complete, or ``None`` when every row was compared."""
    info = incomplete_info(detail)
    if info is None:
        return None
    if info.kind == "cancelled":
        return "cancelled"
    if info.kind == "order_violation":
        return "order violation"
    if info.kind == "partition_failed":
        if info.failed_parts == 1:
            return f"partition {info.first_failed_no + 1}/{info.total_parts} failed"
        return f"{info.failed_parts} of {info.total_parts} partitions failed"
    if info.kind == "row_cap":
        return "row limit reached"
    return info.failure.replace("_", " ")


def mismatch_total(detail: FullCompareDetail) -> int:
    return (detail.changed + detail.missing_in_target + detail.extra_in_target
            + detail.duplicate_source_keys + detail.duplicate_target_keys)


def summary_line(detail: FullCompareDetail) -> str:
    """One line: ``1,204 changed · 3 missing · 0 extra of 48.2M rows``, or ``Incomplete: ...``."""
    reason = incomplete_reason(detail)
    duplicates = detail.duplicate_source_keys + detail.duplicate_target_keys
    if reason and not mismatch_total(detail):
        return f"Incomplete: {reason}"
    parts = [f"{detail.changed:,} changed", f"{detail.missing_in_target:,} missing",
             f"{detail.extra_in_target:,} extra"]
    if duplicates:
        parts.append(f"{duplicates:,} duplicate")
    text = " · ".join(parts) + f" of {compact(detail.source_rows)} rows"
    return f"{text} (incomplete: {reason})" if reason else text


def sample_key_count(detail: FullCompareDetail) -> int:
    return sum(len(keys) for keys in detail.sample_keys.values())
