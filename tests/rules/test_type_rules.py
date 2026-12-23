"""Directional Oracle -> PostgreSQL type rules, one test row per rule.

Columns are built by the real metadata mappers, so the YAML type mappings, the normalizer, the
rule table and the schema comparator are exercised together, as in a validation run.
"""

from __future__ import annotations

import pytest

from app.adapters.azure_postgresql.metadata import PostgreSQLMetadataCollector
from app.adapters.azure_postgresql.type_mapping import get_normalizer as pg_normalizer
from app.adapters.oracle.metadata import OracleMetadataCollector
from app.adapters.oracle.type_mapping import get_normalizer as ora_normalizer
from app.comparison.schema_comparator import SchemaComparator
from app.core.config import MappingConfig
from app.core.enums import DatabaseType, LogicalType, ValidationStatus
from app.mapping.mapping_resolver import MappingResolver
from app.models.capabilities import DatabaseCapabilities
from app.rules import type_rules

PASS, WARNING, FAIL = ValidationStatus.PASS, ValidationStatus.WARNING, ValidationStatus.FAIL


def ora(data_type, *, length=None, precision=None, scale=None):
    """An Oracle column as ``all_tab_cols`` reports it (``length`` is ``data_length``)."""
    row = ("VALUE", data_type, length, precision, scale, "Y", 1, None, None, "NO", "NO")
    return OracleMetadataCollector(fetch=None, normalizer=ora_normalizer())._map_column(row)  # type: ignore[arg-type]


def pg(data_type, *, length=None, precision=None, scale=None, fraction=None):
    """A PostgreSQL column as ``information_schema.columns`` reports it."""
    row = ("value", data_type, length, precision, scale, "YES", 1, None, "NO", "NEVER",
           data_type, fraction)
    return PostgreSQLMetadataCollector(fetch=None, normalizer=pg_normalizer())._map_column(row)  # type: ignore[arg-type]


def compare(source, target, source_type=DatabaseType.ORACLE, target_type=DatabaseType.AZURE_POSTGRESQL):
    comparator = SchemaComparator(MappingResolver(MappingConfig()), source_type, target_type,
                                  DatabaseCapabilities())
    return comparator._compare_column_pair(source, target, "HR.T.VALUE", "hr.t.value")


def number(precision=None, scale=None):
    return ora("NUMBER", length=22, precision=precision, scale=scale)


NUMERIC = "numeric"

# (id, source column, target column, expected status, text expected in the findings)
ROWS = [
    # -- numbers
    ("number-same", number(10, 2), pg(NUMERIC, precision=10, scale=2), PASS, None),
    ("number-wider-digits", number(10, 2), pg(NUMERIC, precision=12, scale=2), PASS, None),
    ("number-wider-scale", number(10, 2), pg(NUMERIC, precision=12, scale=4), PASS, None),
    ("number-unconstrained-any", number(10, 2), pg(NUMERIC), PASS, None),
    ("number-plain-to-unconstrained", number(), pg(NUMERIC), PASS, None),
    ("number-star-zero-to-unconstrained", number(None, 0), pg(NUMERIC), PASS, None),
    ("number-star-zero-to-numeric-38", number(None, 0), pg(NUMERIC, precision=38, scale=0), PASS, None),
    ("number-fewer-digits", number(10, 2), pg(NUMERIC, precision=9, scale=2), FAIL, "precision mismatch"),
    ("number-lower-scale", number(10, 2), pg(NUMERIC, precision=10, scale=1), FAIL, "scale mismatch"),
    ("number-star-zero-to-numeric-10", number(None, 0), pg(NUMERIC, precision=10, scale=0), FAIL,
     "precision mismatch"),
    ("number-plain-to-constrained", number(), pg(NUMERIC, precision=10, scale=2), WARNING,
     "WHERE \"VALUE\" <> ROUND(\"VALUE\", 2) OR ABS(\"VALUE\") >= 1e8"),
    ("number-plain-to-numeric-38", number(), pg(NUMERIC, precision=38, scale=0), WARNING,
     "no fixed scale"),
    # -- NUMBER(p,0) to the integer types
    ("number-4-smallint", number(4, 0), pg("smallint"), PASS, None),
    ("number-9-integer", number(9, 0), pg("integer"), PASS, None),
    ("number-10-bigint", number(10, 0), pg("bigint"), PASS, None),
    ("number-18-bigint", number(18, 0), pg("bigint"), PASS, None),
    ("number-5-smallint", number(5, 0), pg("smallint"), FAIL, "precision mismatch"),
    ("number-10-integer", number(10, 0), pg("integer"), FAIL, "precision mismatch"),
    ("number-star-zero-integer", number(None, 0), pg("integer"), FAIL, "precision mismatch"),
    ("number-scale-bigint", number(10, 2), pg("bigint"), FAIL, "scale mismatch"),
    ("number-plain-bigint", number(), pg("bigint"), FAIL, "type mismatch"),
    ("number-star-zero-bigint", number(None, 0), pg("bigint"), WARNING, "9.2e18 would overflow"),
    ("number-19-bigint", number(19, 0), pg("bigint"), WARNING, "9.2e18 would overflow"),
    ("number-25-bigint", number(25, 0), pg("bigint"), WARNING, "9.2e18 would overflow"),
    ("number-1-boolean", number(1, 0), pg("boolean"), WARNING, "only 0/1"),
    ("number-2-boolean", number(2, 0), pg("boolean"), FAIL, "type mismatch"),
    # -- floating point
    ("float-double", ora("FLOAT", length=22, precision=126), pg("double precision"), WARNING,
     "Oracle FLOAT is decimal; precision may be lost"),
    ("float-real", ora("FLOAT", length=22, precision=63), pg("real"), WARNING, "FLOAT is decimal"),
    ("binary-float-real", ora("BINARY_FLOAT", length=4), pg("real"), PASS, None),
    ("binary-float-double", ora("BINARY_FLOAT", length=4), pg("double precision"), PASS, None),
    ("binary-double-double", ora("BINARY_DOUBLE", length=8), pg("double precision"), PASS, None),
    ("binary-double-real", ora("BINARY_DOUBLE", length=8), pg("real"), FAIL, "precision mismatch"),
    # -- character data
    ("varchar2-same", ora("VARCHAR2", length=10), pg("character varying", length=10), PASS, None),
    ("varchar2-longer", ora("VARCHAR2", length=10), pg("character varying", length=20), PASS, None),
    ("varchar2-unbounded", ora("VARCHAR2", length=10), pg("character varying"), PASS, None),
    ("varchar2-text", ora("VARCHAR2", length=10), pg("text"), PASS, None),
    ("nvarchar2-longer", ora("NVARCHAR2", length=20, ), pg("character varying", length=30), PASS, None),
    ("varchar2-shorter", ora("VARCHAR2", length=20), pg("character varying", length=10), FAIL,
     "length mismatch: source 20 vs target 10"),
    ("char-char", ora("CHAR", length=8), pg("character", length=8), PASS, None),
    ("char-longer-char", ora("CHAR", length=8), pg("character", length=10), PASS, None),
    ("char-shorter-char", ora("CHAR", length=8), pg("character", length=4), FAIL, "length mismatch"),
    ("char-varchar", ora("CHAR", length=8), pg("character varying", length=8), WARNING,
     "trailing-space comparison differs"),
    ("char-longer-varchar", ora("CHAR", length=8), pg("character varying", length=12), WARNING,
     "trailing-space"),
    ("char-text", ora("CHAR", length=8), pg("text"), WARNING, "trailing-space"),
    ("char-shorter-varchar", ora("CHAR", length=8), pg("character varying", length=4), FAIL,
     "length mismatch"),
    ("rowid-varchar-18", ora("ROWID", length=10), pg("character varying", length=18), PASS, None),
    ("rowid-varchar-longer", ora("ROWID", length=10), pg("character varying", length=40), PASS, None),
    ("urowid-text", ora("UROWID", length=4000), pg("text"), PASS, None),
    ("rowid-varchar-short", ora("ROWID", length=10), pg("character varying", length=10), FAIL,
     "length mismatch: source 18 vs target 10"),
    # -- bytes
    ("raw-bytea", ora("RAW", length=16), pg("bytea"), PASS, None),
    ("long-raw-bytea", ora("LONG RAW", length=0), pg("bytea"), PASS, None),
    ("blob-bytea", ora("BLOB", length=4000), pg("bytea"), PASS, None),
    ("raw-16-uuid", ora("RAW", length=16), pg("uuid"), WARNING, "UTL_RAW.LENGTH(\"VALUE\") <> 16"),
    ("raw-8-uuid", ora("RAW", length=8), pg("uuid"), FAIL, "type mismatch"),
    ("blob-uuid", ora("BLOB", length=4000), pg("uuid"), FAIL, "type mismatch"),
    ("blob-json", ora("BLOB", length=4000), pg("json"), FAIL, "type mismatch"),
    # -- dates and times
    ("timestamp-same", ora("TIMESTAMP(6)", length=11, scale=6),
     pg("timestamp without time zone", fraction=6), PASS, None),
    ("timestamp-wider", ora("TIMESTAMP(3)", length=11, scale=3),
     pg("timestamp without time zone", fraction=6), PASS, None),
    ("timestamp-narrower", ora("TIMESTAMP(6)", length=11, scale=6),
     pg("timestamp without time zone", fraction=3), FAIL,
     "precision mismatch: source 6 fractional-second digits vs target 3"),
    ("timestamp-9-to-6", ora("TIMESTAMP(9)", length=11, scale=9),
     pg("timestamp without time zone", fraction=6), WARNING, "at most microseconds"),
    ("timestamp-9-to-3", ora("TIMESTAMP(9)", length=11, scale=9),
     pg("timestamp without time zone", fraction=3), FAIL,
     "precision mismatch: source 9 fractional-second digits vs target 3"),
    ("timestamptz-same", ora("TIMESTAMP(6) WITH TIME ZONE", length=13, scale=6),
     pg("timestamp with time zone", fraction=6), PASS, None),
    ("timestamptz-7-to-6", ora("TIMESTAMP(7) WITH LOCAL TIME ZONE", length=11, scale=7),
     pg("timestamp with time zone", fraction=6), WARNING, "at most microseconds"),
    ("timestamptz-narrower", ora("TIMESTAMP(6) WITH TIME ZONE", length=13, scale=6),
     pg("timestamp with time zone", fraction=0), FAIL, "precision mismatch"),
    ("timestamp-to-timestamptz", ora("TIMESTAMP(6)", length=11, scale=6),
     pg("timestamp with time zone", fraction=6), FAIL, "type mismatch"),
    ("interval-same", ora("INTERVAL DAY(2) TO SECOND(6)", length=11, scale=6),
     pg("interval", fraction=6), PASS, None),
    ("interval-year-to-month", ora("INTERVAL YEAR(2) TO MONTH", length=5, scale=0),
     pg("interval", fraction=0), PASS, None),
    ("interval-9-to-6", ora("INTERVAL DAY(2) TO SECOND(9)", length=11, scale=9),
     pg("interval", fraction=6), WARNING, "at most microseconds"),
    ("interval-narrower", ora("INTERVAL DAY(2) TO SECOND(6)", length=11, scale=6),
     pg("interval", fraction=2), FAIL, "precision mismatch"),
    ("date-timestamp-0", ora("DATE", length=7, scale=0),
     pg("timestamp without time zone", fraction=0), PASS, None),
    ("date-timestamp-6", ora("DATE", length=7, scale=0),
     pg("timestamp without time zone", fraction=6), PASS, None),
    ("date-date", ora("DATE", length=7, scale=0), pg("date", fraction=0), FAIL, "type mismatch"),
    ("date-timestamptz", ora("DATE", length=7, scale=0),
     pg("timestamp with time zone", fraction=6), FAIL, "type mismatch"),
    # -- types without a directional rule keep the exact comparison
    ("boolean-boolean", ora("BOOLEAN", length=1), pg("boolean"), PASS, None),
    ("clob-text", ora("CLOB", length=4000), pg("text"), PASS, None),
    ("clob-varchar", ora("CLOB", length=4000), pg("character varying", length=100), FAIL,
     "type mismatch"),
    ("varchar2-char", ora("VARCHAR2", length=8), pg("character", length=8), FAIL, "type mismatch"),
]


@pytest.mark.parametrize(
    ("source", "target", "expected", "text"),
    [pytest.param(*row[1:], id=row[0]) for row in ROWS],
)
def test_rule_table(source, target, expected, text) -> None:
    result = compare(source, target)
    assert result.status == expected, (result.status, result.differences)
    assert result.classification == ("datatype" if expected != PASS else "column_attributes")
    if text is None:
        assert result.differences == [] and result.message is None
    else:
        assert any(text in finding for finding in result.differences), result.differences


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row[0])
def test_mapped_types_are_never_reported_as_unknown(row) -> None:
    _, source, target, _, _ = row
    assert LogicalType.UNKNOWN not in {source.logical_type, target.logical_type}
    assert "incomplete datatype coverage" not in (compare(source, target).message or "")


def test_a_warning_names_the_mapping_and_keeps_the_exact_check_hint() -> None:
    result = compare(number(None, 0), pg("bigint"))
    assert result.status == WARNING
    assert result.severity.value == "MEDIUM"
    assert result.differences == [
        'NUMBER -> BIGINT: values above 9.2e18 would overflow. '
        'Check: WHERE ABS("VALUE") > 9223372036854775807'
    ]


def test_a_failing_attribute_is_reported_next_to_a_type_warning() -> None:
    source = ora("CHAR", length=8)
    target = pg("character varying", length=8)
    target = target.model_copy(update={"nullable": False})
    result = compare(source, target)
    assert result.status == FAIL
    assert any("nullable mismatch" in finding for finding in result.differences)
    assert any("trailing-space" in finding for finding in result.differences)


def test_bfile_is_not_validated_and_says_why() -> None:
    result = compare(ora("BFILE", length=530), pg("bytea"))
    assert result.status == ValidationStatus.NOT_SUPPORTED
    assert "external file, content not stored in the database" in result.message


@pytest.mark.parametrize(("source_type", "target_type"), [
    (DatabaseType.AZURE_POSTGRESQL, DatabaseType.AZURE_POSTGRESQL),
    (DatabaseType.MYSQL, DatabaseType.AZURE_MYSQL),
])
def test_other_database_pairs_still_compare_exactly(source_type, target_type) -> None:
    source = pg("character varying", length=10)
    target = pg("character varying", length=20)
    result = compare(source, target, source_type, target_type)
    assert result.status == FAIL
    assert result.differences == ["length mismatch: source 10 vs target 20"]


@pytest.mark.parametrize(("source", "target", "expected"), [
    (number(10, 2), pg(NUMERIC, precision=9, scale=2),
     ["precision mismatch: source NUMBER(10,2) needs 8 integer digits vs target NUMERIC(9,2) holds 7"]),
    (number(10, 2), pg(NUMERIC, precision=10, scale=1),
     ["scale mismatch: source 2 vs target 1"]),
    (number(None, 0), pg(NUMERIC, precision=10, scale=0),
     ["precision mismatch: source NUMBER needs 38 integer digits vs target NUMERIC(10) holds 10"]),
])
def test_each_numeric_finding_names_both_sides(source, target, expected) -> None:
    assert compare(source, target).differences == expected


def test_attribute_findings_say_which_side_has_what() -> None:
    source = ora("NUMBER", length=22, precision=None, scale=0).model_copy(
        update={"is_identity": True, "nullable": False,
                "default_expression": '"CO"."ISEQ$$_1".NEXTVAL'})
    target = pg(NUMERIC, precision=38, scale=0).model_copy(
        update={"default_expression": "nextval('co.t_seq'::regclass)"})
    comparator = SchemaComparator(
        MappingResolver(MappingConfig()), DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL,
        DatabaseCapabilities(identity_columns=True))
    result = comparator._compare_column_pair(source, target, "HR.T.VALUE", "hr.t.value")
    assert result.differences == [
        "nullable mismatch: source is NOT NULL vs target allows NULL",
        "default mismatch: source '\"CO\".\"ISEQ$$_1\".NEXTVAL' "
        "vs target \"NEXTVAL('CO.T_SEQ'::REGCLASS)\"",
        "identity mismatch: source is an identity column vs target is not an identity column",
    ]


def test_every_rule_pair_has_a_judge_that_returns_a_verdict() -> None:
    assert all(callable(judge) for judge in type_rules.RULES.values())
    assert type_rules.assess(ora("BFILE", length=530), pg("bytea")) is None
    assert type_rules.assess(number(10, 0), pg("integer")).verdict is type_rules.Verdict.FAIL
