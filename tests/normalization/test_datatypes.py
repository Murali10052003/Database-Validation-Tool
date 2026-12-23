"""Type normalization tests."""

from __future__ import annotations

import pytest

from app.core.enums import DatabaseType, LogicalType
from app.normalization.datatypes import TypeNormalizer


@pytest.mark.parametrize("precision,scale", [(4, 0), (9, 0), (10, 0), (19, 0), (38, 0), (3, 5), (2, -3), (None, None)])
def test_oracle_number_preserves_declared_precision_and_scale(precision, scale) -> None:
    normalizer = TypeNormalizer.for_database(DatabaseType.ORACLE)
    result = normalizer.normalize("NUMBER", precision=precision, scale=scale)
    assert result.logical_type == LogicalType.DECIMAL
    assert result.precision == precision
    assert result.scale == scale


def test_oracle_decimal_with_scale_stays_decimal() -> None:
    normalizer = TypeNormalizer.for_database(DatabaseType.ORACLE)
    result = normalizer.normalize("NUMBER", precision=10, scale=2)
    assert result.logical_type == LogicalType.DECIMAL


def test_oracle_number_maps_to_postgres_numeric_signature() -> None:
    """NUMBER and NUMERIC preserve the same exact declared numeric range."""
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    postgres = TypeNormalizer.for_database(DatabaseType.AZURE_POSTGRESQL)
    src = oracle.normalize("NUMBER", precision=10, scale=0)
    tgt = postgres.normalize("numeric", precision=10, scale=0)
    assert src.signature() == tgt.signature()


def test_postgres_numeric_precision_is_not_collapsed() -> None:
    normalizer = TypeNormalizer.for_database(DatabaseType.AZURE_POSTGRESQL)
    assert normalizer.normalize("numeric", precision=9, scale=0) != normalizer.normalize("numeric", precision=10, scale=0)
    assert normalizer.normalize("numeric", precision=9, scale=0) != normalizer.normalize("integer")


def test_varchar2_maps_to_string() -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    result = oracle.normalize("VARCHAR2", length=100)
    assert result.logical_type in (LogicalType.STRING, LogicalType.TEXT)


@pytest.mark.parametrize("native,expected", [
    ("TIMESTAMP(6) WITH TIME ZONE", LogicalType.TIMESTAMP_TZ),
    ("TIMESTAMP(9) WITH LOCAL TIME ZONE", LogicalType.TIMESTAMP_TZ),
    ("TIMESTAMP(6) WITH  LOCAL  TIME ZONE", LogicalType.TIMESTAMP_TZ),
    ("INTERVAL DAY(2) TO SECOND(6)", LogicalType.INTERVAL),
    ("INTERVAL YEAR(4) TO MONTH", LogicalType.INTERVAL),
    ("TIMESTAMP(6)", LogicalType.TIMESTAMP),
    ("VARCHAR2(10 CHAR)", LogicalType.STRING),
    ("NUMBER(10,2)", LogicalType.DECIMAL),
    ("TIMESTAMP WITH TIME ZONE", LogicalType.TIMESTAMP_TZ),
])
def test_oracle_types_with_a_size_inside_the_name_are_recognised(native, expected) -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    assert oracle.normalize(native).logical_type == expected


def test_a_size_group_is_removed_wherever_it_is() -> None:
    from app.normalization.datatypes import _base_type_name

    assert _base_type_name("TIMESTAMP(6) WITH TIME ZONE") == "TIMESTAMP WITH TIME ZONE"
    assert _base_type_name("  interval day(2)  to second(6) ") == "INTERVAL DAY TO SECOND"
    assert _base_type_name("NUMBER(10,2)") == "NUMBER"
    assert _base_type_name("character varying(20)") == "CHARACTER VARYING"
    assert _base_type_name("") == "" and _base_type_name(None) == ""


def test_postgres_timestamps_with_a_precision_keep_their_zone_meaning() -> None:
    postgres = TypeNormalizer.for_database(DatabaseType.AZURE_POSTGRESQL)
    assert postgres.normalize("timestamp(6) with time zone").logical_type == LogicalType.TIMESTAMP_TZ
    assert postgres.normalize("timestamp(3) without time zone").logical_type == LogicalType.TIMESTAMP


@pytest.mark.parametrize("native", [
    "TIMESTAMP(9)", "TIMESTAMP WITH TIME ZONE", "INTERVAL DAY TO SECOND",
])
def test_fractional_digits_are_kept_as_precision_for_datetime_types(native) -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    result = oracle.normalize(native, precision=11, scale=0, fractional_digits=7)
    assert result.precision == 7 and result.scale is None


@pytest.mark.parametrize("native", ["VARCHAR2", "NUMBER", "RAW"])
def test_fractional_digits_are_ignored_for_other_types(native) -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    assert oracle.normalize(native, fractional_digits=7).precision is None


def test_a_deliberately_unmapped_type_reports_its_reason() -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    assert oracle.normalize("BFILE").logical_type == LogicalType.UNKNOWN
    assert oracle.unknown_reason("BFILE") == "external file, content not stored in the database"
    assert oracle.unknown_reason("BLOB") is None
    assert oracle.unknown_reason("SOMETHING_NEW") is None


def test_oracle_boolean_is_mapped() -> None:
    oracle = TypeNormalizer.for_database(DatabaseType.ORACLE)
    assert oracle.normalize("BOOLEAN").logical_type == LogicalType.BOOLEAN
