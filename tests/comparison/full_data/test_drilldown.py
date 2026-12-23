"""Column drill-down of a changed row: names of differing columns, by the hash's own encoders."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.comparison.full_data import (
    NULL_IN_SOURCE,
    NULL_IN_TARGET,
    VALUE_DIFFERS,
    ColumnSpec,
    build_hashers,
    classify_differences,
    differing_columns,
)
from app.core.enums import LogicalType as T


def hashers(source, target):
    return build_hashers(source, target)


def test_only_the_columns_that_differ_are_named_in_source_column_order():
    columns = [ColumnSpec("A", T.STRING), ColumnSpec("B", T.DECIMAL), ColumnSpec("C", T.STRING)]
    target = [ColumnSpec("a", T.STRING), ColumnSpec("b", T.DECIMAL), ColumnSpec("c", T.STRING)]
    source_hasher, target_hasher = hashers(columns, target)
    assert differing_columns(source_hasher, target_hasher, ("x", 1, "z"), ("x", 2, "z")) == ["B"]
    assert differing_columns(source_hasher, target_hasher, ("x", 1, "z"), ("y", 1, "w")) == [
        "A", "C"]
    assert differing_columns(source_hasher, target_hasher, ("x", 1, "z"), ("x", 1, "z")) == []


def test_it_uses_the_same_normalisation_as_the_row_hash():
    source = [ColumnSpec("N", T.DECIMAL), ColumnSpec("S", T.FIXED_STRING, fixed_width=True),
              ColumnSpec("D", T.DATE), ColumnSpec("E", T.STRING)]
    target = [ColumnSpec("n", T.DECIMAL), ColumnSpec("s", T.STRING),
              ColumnSpec("d", T.TIMESTAMP), ColumnSpec("e", T.STRING)]
    source_hasher, target_hasher = hashers(source, target)
    left = (Decimal("1.50"), "ab   ", datetime(2020, 1, 1), "")
    right = (1.5, "ab", datetime(2020, 1, 1).date(), None)  # driver types, padding, '' vs NULL
    assert differing_columns(source_hasher, target_hasher, left, right) == []
    assert source_hasher.hash_row(left) == target_hasher.hash_row(right)  # same verdict as hash


def test_the_drill_down_agrees_with_the_row_hash_on_every_pair():
    columns = [ColumnSpec("A", T.STRING), ColumnSpec("B", T.DECIMAL)]
    target = [ColumnSpec("a", T.STRING), ColumnSpec("b", T.DECIMAL)]
    source_hasher, target_hasher = hashers(columns, target)
    rows = [("x", 1), ("x", 2), ("y", 1), (None, 1), ("", 1), ("x", None), ("x", Decimal("1.0"))]
    for left in rows:
        for right in rows:
            same_hash = source_hasher.hash_row(left) == target_hasher.hash_row(right)
            assert (differing_columns(source_hasher, target_hasher, left, right) == []) == same_hash


def test_encode_columns_matches_the_encoding_the_row_hash_is_built_from():
    hasher = hashers([ColumnSpec("A", T.STRING), ColumnSpec("B", T.DECIMAL)],
                     [ColumnSpec("a", T.STRING), ColumnSpec("b", T.DECIMAL)])[0]
    assert b"".join(hasher.encode_columns(("x", 5))) == hasher.encode_row(("x", 5))


def test_only_names_leave_the_module():
    source_hasher, target_hasher = hashers([ColumnSpec("SECRET_COL", T.STRING)],
                                           [ColumnSpec("secret_col", T.STRING)])
    names = differing_columns(source_hasher, target_hasher, ("TOP-SECRET-1",), ("TOP-SECRET-2",))
    assert names == ["SECRET_COL"] and all("TOP-SECRET" not in name for name in names)


def test_a_null_on_one_side_only_is_a_difference_and_names_the_side():
    source_hasher, target_hasher = hashers([ColumnSpec("A", T.STRING)],
                                           [ColumnSpec("a", T.STRING)])

    def kinds(left, right):
        return classify_differences(source_hasher, target_hasher, (left,), (right,))

    assert kinds("xyz", None) == [("A", NULL_IN_TARGET)]   # source value, target NULL
    assert kinds(None, "xyz") == [("A", NULL_IN_SOURCE)]   # source NULL, target value
    assert kinds(None, None) == []                          # both NULL: no mismatch
    assert kinds("xyz", "xyz") == []                        # same value: no mismatch
    assert kinds("xyz", "abc") == [("A", VALUE_DIFFERS)]    # different values: not a NULL case


def test_an_empty_string_counts_as_null_when_the_oracle_rule_is_on():
    source_hasher, target_hasher = hashers([ColumnSpec("A", T.STRING)],
                                           [ColumnSpec("a", T.STRING)])
    assert classify_differences(source_hasher, target_hasher, ("",), (None,)) == []
    assert classify_differences(source_hasher, target_hasher, ("xyz",), ("",)) == [
        ("A", NULL_IN_TARGET)]
