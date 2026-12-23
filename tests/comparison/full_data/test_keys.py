"""Key selection, mapping, normalisation and ordering."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from app.comparison.full_data.encoding import EncodingRules
from app.comparison.full_data.keys import (
    KeyChoice,
    KeyNormalizer,
    KeyProblem,
    KeyTypeMismatch,
    KeyValueError,
    choose_key,
    compare_keys,
    resolve_key,
)
from app.core.enums import LogicalType
from app.models.column import ColumnModel
from app.models.constraint import ConstraintModel, ConstraintType
from app.models.table import TableModel

PK, UQ = ConstraintType.PRIMARY_KEY, ConstraintType.UNIQUE


def table(constraints=(), nullable=()):
    names = {"ID", "A", "B", "C", "CODE", "EMAIL"}
    return TableModel(
        schema_name="HR", name="T",
        columns=[ColumnModel(name=n, ordinal_position=i, native_type="X",
                             logical_type=LogicalType.INTEGER, nullable=n in nullable)
                 for i, n in enumerate(sorted(names))],
        constraints=[ConstraintModel(name=n, constraint_type=t, columns=list(c))
                     for n, t, c in constraints],
    )


# -- choosing --------------------------------------------------------------------------


def test_the_primary_key_wins_even_when_a_unique_constraint_exists():
    chosen = choose_key(table([("UQ", UQ, ["CODE"]), ("PK_T", PK, ["A", "B"])]))
    assert (chosen.columns, chosen.kind, chosen.constraint_name) == (("A", "B"), "primary_key",
                                                                    "PK_T")


def test_without_a_primary_key_the_smallest_unique_non_null_constraint_is_used():
    chosen = choose_key(table([("UQ_WIDE", UQ, ["A", "B"]), ("UQ_ONE", UQ, ["CODE"]),
                               ("UQ_TWO", UQ, ["EMAIL"])]))
    assert (chosen.columns, chosen.kind, chosen.constraint_name) == (("CODE",), "unique", "UQ_ONE")


def test_unique_constraints_over_nullable_columns_are_not_keys():
    nullable = table([("UQ_N", UQ, ["EMAIL"]), ("UQ_OK", UQ, ["A", "B"])], nullable={"EMAIL"})
    assert choose_key(nullable).constraint_name == "UQ_OK"
    assert choose_key(table([("UQ_N", UQ, ["EMAIL"])], nullable={"EMAIL"})) is None


def test_no_constraints_or_only_foreign_and_check_constraints_means_no_key():
    assert choose_key(table()) is None
    assert choose_key(table([("FK", ConstraintType.FOREIGN_KEY, ["A"]),
                             ("CK", ConstraintType.CHECK, [])])) is None
    assert choose_key(table([("PK", PK, [])])) is None


def test_a_unique_constraint_on_an_unknown_column_is_ignored():
    assert choose_key(table([("UQ", UQ, ["GHOST"])])) is None


# -- mapping ---------------------------------------------------------------------------


def test_key_columns_map_through_the_column_mapping():
    result = resolve_key(table([("PK", PK, ["ID", "A"])]), lambda name: name.lower())
    assert result == KeyChoice(("ID", "A"), ("id", "a"), "primary_key", "PK")


def test_a_key_column_without_a_target_is_reported_by_name():
    result = resolve_key(table([("PK", PK, ["ID", "A"])]), lambda n: None if n == "A" else n)
    assert isinstance(result, KeyProblem) and result.reason == "key_column_unmapped"
    assert "A" in result.detail


def test_no_key_is_a_problem_not_an_exception():
    result = resolve_key(table(), lambda n: n)
    assert isinstance(result, KeyProblem) and result.reason == "no_usable_key"


# -- normalisation ---------------------------------------------------------------------


def norm(*values, rtrim=None, rules=None):
    return KeyNormalizer(rtrim or [False] * len(values), rules)(values)


def test_numbers_of_any_driver_type_normalise_to_equal_keys():
    assert norm(5) == norm(Decimal("5.000")) == norm(5.0)
    assert norm(1) == norm(True)
    assert norm(Decimal("2")) < norm(Decimal("10"))  # numeric, not textual


def test_text_keys_keep_case_and_are_not_unicode_normalised():
    assert norm("a") != norm("A")
    assert norm("\u00e9") != norm("e\u0301")  # distinct rows in both databases
    assert norm("a ") != norm("a")


def test_fixed_width_keys_drop_trailing_spaces_when_the_rule_allows():
    assert norm("ab   ", rtrim=[True]) == norm("ab", rtrim=[True])
    assert norm("ab   ", rtrim=[False]) != norm("ab")
    assert norm("ab   ", rtrim=[True], rules=EncodingRules(fixed_string_rtrim=False)) != norm("ab")


def test_temporal_keys_compare_across_oracle_date_and_postgres_timestamp_types():
    assert norm(date(2024, 5, 1)) == norm(datetime(2024, 5, 1))
    utc = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
    assert norm(utc) == norm(datetime(2024, 5, 1, 17, 30,
                                      tzinfo=timezone(timedelta(hours=5, minutes=30))))
    assert norm(datetime(2024, 5, 1, 12, 0, 0, 123_456)) < norm(datetime(2024, 5, 1, 12, 0, 1))
    assert norm(time(1, 0)) < norm(time(2, 0)) and norm(timedelta(1)) < norm(timedelta(2))


def test_key_timestamps_keep_full_precision_so_a_coarse_hash_precision_creates_no_duplicates():
    coarse = EncodingRules(timestamp_precision=0)
    a, b = datetime(2020, 1, 1, 10, 0, 0, 100), datetime(2020, 1, 1, 10, 0, 0, 200)
    assert norm(a, rules=coarse) != norm(b, rules=coarse)
    assert norm(datetime(2020, 1, 1, 23, 59, 59, 600_000), rules=coarse) \
        != norm(datetime(2020, 1, 2), rules=coarse)
    assert norm(time(1, 0, 0, 100), rules=coarse) != norm(time(1, 0, 0, 200), rules=coarse)
    from app.comparison.full_data.keyed_merge import merge

    side = [(norm(a, rules=coarse), b"x"), (norm(b, rules=coarse), b"x")]
    counts, events = merge(side, side)
    assert events == [] and counts.duplicate_source_keys == counts.duplicate_target_keys == 0
    assert counts.matched == 2


def test_binary_and_uuid_keys_compare_bytewise():
    value = UUID("00000000-0000-0000-0000-000000000001")
    assert norm(value) == norm(value.bytes) == norm(bytearray(value.bytes))
    assert norm(b"\x00") < norm(b"\x01")


def test_null_nan_and_unsupported_keys_are_rejected_without_echoing_values():
    with pytest.raises(KeyValueError, match="NULL"):
        norm(None)
    with pytest.raises(KeyValueError, match="NaN"):
        norm(float("nan"))
    with pytest.raises(KeyValueError, match="infinite"):
        norm(Decimal("Infinity"))

    class Secret:
        def __repr__(self):
            return "TOP-SECRET-VALUE"

    with pytest.raises(KeyValueError) as error:
        norm(Secret())
    assert "TOP-SECRET-VALUE" not in str(error.value)
    with pytest.raises(ValueError, match="Expected 2 key values"):
        KeyNormalizer([False, False])((1,))


# -- ordering --------------------------------------------------------------------------


def test_composite_keys_compare_lexicographically():
    assert compare_keys(norm(1, "b"), norm(1, "a")) == 1
    assert compare_keys(norm(1, "z"), norm(2, "a")) == -1
    assert compare_keys(norm(2, 5), norm(2, 5)) == 0
    assert compare_keys(norm(Decimal("2.0"), "x"), norm(2, "x")) == 0


TEXT_KEYS = ["b", "B", "a", "A", "Z", "z", "é", "e", "É", "ä", " a", "a ", "aa", "ab", "Ab",
             "日本", "~", "_", "0", "ｚ", "\U0001F600", "a\u0300", "\u00e0"]


def test_text_order_is_utf8_byte_order_the_binary_order_both_databases_are_asked_for():
    ordered = sorted(TEXT_KEYS, key=lambda text: norm(text))
    assert ordered == sorted(TEXT_KEYS, key=lambda text: text.encode("utf-8"))
    assert ordered[:5] == [" a", "0", "A", "Ab", "B"]  # uppercase before lowercase, space first
    assert ordered.index("a") < ordered.index("a ") < ordered.index("aa")
    assert ordered.index("z") < ordered.index("é") < ordered.index("日本") < ordered.index("ｚ")
    assert ordered[-1] == "\U0001F600"  # supplementary plane after the BMP in code points too


def test_keys_of_different_types_cannot_be_compared():
    with pytest.raises(KeyTypeMismatch):
        compare_keys(norm("1"), norm(1))
    with pytest.raises(KeyTypeMismatch):
        compare_keys(norm(1, "a"), norm(1, 2))
