"""FDV-ENC v2: encoders chosen once per column from the source and target column types."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.comparison.full_data.encoding import (
    TAG_BINARY,
    TAG_BOOLEAN,
    TAG_INVALID_JSON,
    TAG_JSON,
    TAG_NUMBER,
    TAG_SPECIAL,
    TAG_STRING,
    ColumnKind,
    ColumnSpec,
    EncodingRules,
    RowHasher,
    build_encoder,
    build_hashers,
    column_kind,
    decode_fields,
    encode_field,
    normalize_value,
)
from app.core.enums import LogicalType as T


def spec(logical, *, fixed=False, f32=False):
    return ColumnSpec("C", logical, fixed_width=fixed, float32=f32)


def pair(source, target, rules=None):
    """Hashers of a one-column table with the given source and target column types."""
    return build_hashers([source], [target], rules)


def same_across(source_value, target_value, source, target, rules=None):
    source_hasher, target_hasher = pair(source, target, rules)
    return source_hasher.hash_row([source_value]) == target_hasher.hash_row([target_value])


# -- kinds -----------------------------------------------------------------------------


@pytest.mark.parametrize(("source", "target", "kind"), [
    (spec(T.STRING), spec(T.FIXED_STRING), ColumnKind.TEXT),
    (spec(T.TEXT), spec(T.STRING), ColumnKind.TEXT),
    (spec(T.DECIMAL), spec(T.INTEGER), ColumnKind.NUMBER),
    (spec(T.DOUBLE), spec(T.DECIMAL), ColumnKind.NUMBER),
    (spec(T.FLOAT, f32=True), spec(T.FLOAT, f32=True), ColumnKind.FLOAT32),
    (spec(T.DECIMAL), spec(T.FLOAT, f32=True), ColumnKind.FLOAT32),  # either side decides
    (spec(T.DECIMAL), spec(T.BOOLEAN), ColumnKind.BOOLEAN),
    (spec(T.BINARY), spec(T.UUID), ColumnKind.UUID),
    (spec(T.TEXT), spec(T.JSON), ColumnKind.JSON),
    (spec(T.DATE), spec(T.TIMESTAMP_TZ), ColumnKind.TIMESTAMP),
    (spec(T.BINARY), spec(T.BLOB), ColumnKind.BINARY),
    (spec(T.TIME), spec(T.TIME), ColumnKind.TIME),
    (spec(T.INTERVAL), spec(T.INTERVAL), ColumnKind.DURATION),
    (spec(T.STRING), spec(T.DECIMAL), ColumnKind.GENERIC),  # a type change: stay value-driven
    (spec(T.UNKNOWN), spec(T.UNKNOWN), ColumnKind.GENERIC),
])
def test_column_kind_comes_from_both_sides(source, target, kind):
    assert column_kind(source, target) is kind


def test_hashers_are_built_once_per_table_with_one_encoder_per_column():
    source = [spec(T.STRING), spec(T.DECIMAL), spec(T.JSON)]
    target = [spec(T.FIXED_STRING), spec(T.DECIMAL), spec(T.JSON)]
    source_hasher, target_hasher = build_hashers(source, target)
    assert source_hasher.kinds == target_hasher.kinds == (
        ColumnKind.TEXT, ColumnKind.NUMBER, ColumnKind.JSON)
    with pytest.raises(ValueError, match="one to one"):
        RowHasher(source, counterparts=target[:2])


def test_a_fixed_width_column_on_either_side_trims_both_sides():
    assert same_across("ab   ", "ab", spec(T.FIXED_STRING, fixed=True), spec(T.STRING))
    assert same_across("ab", "ab   ", spec(T.STRING), spec(T.FIXED_STRING, fixed=True))
    assert not same_across("ab   ", "ab", spec(T.STRING), spec(T.STRING))


# -- the typed fast paths agree with the generic value-driven encoding ------------------

VALUES = [None, "", "x", "é", "e\u0301", "  ", 0, -0, 5, -5, 10, 1000, 10**40, -(10**40),
          Decimal("1.50"), Decimal("-0.00"), Decimal("NaN"), Decimal("123456789012345678901234567.5"),
          0.1, -2.5, float("inf"), True, False, datetime(2020, 1, 1, 2, 3, 4, 5),
          b"\x00\xff", UUID(int=7)]


@pytest.mark.parametrize("kind", [ColumnKind.TEXT, ColumnKind.NUMBER, ColumnKind.TIMESTAMP,
                                  ColumnKind.BINARY, ColumnKind.GENERIC])
@pytest.mark.parametrize("rules", [EncodingRules(), EncodingRules(unicode_nfc=True), EncodingRules(
    empty_string_is_null=False, strip_trailing_zeros=False, timestamp_precision=3)])
def test_typed_encoders_equal_the_generic_encoding_for_any_value(kind, rules):
    encode = build_encoder(kind, rules, fixed_width=True)
    for value in VALUES:
        assert encode(value) == encode_field(*normalize_value(value, rules, fixed_width=True)), (
            kind, type(value).__name__)


def test_integers_take_the_same_bytes_as_the_decimal_path():
    encode = build_encoder(ColumnKind.NUMBER, EncodingRules())
    for value in (0, 7, -7, 70, 1200, -1200, 10**38, 12345678901234567890):
        assert encode(value) == encode(Decimal(value)) == encode(Decimal(f"{value}.000"))


# -- Oracle NUMBER precision -----------------------------------------------------------


def test_numbers_with_38_digits_survive_as_decimal_and_differ_from_a_rounded_float():
    value = Decimal("12345678901234567890.1234567891")
    encode = build_encoder(ColumnKind.NUMBER, EncodingRules())
    assert decode_fields(encode(value)) == [(TAG_NUMBER, b"123456789012345678901234567891E-10")]
    assert encode(value) != encode(float(value))  # what a float-typed driver would deliver
    key38 = Decimal("98765432109876543210987654321098765432")
    assert encode(key38) != encode(key38 + 1)
    assert same_across(value, Decimal("12345678901234567890.12345678910"), spec(T.DECIMAL),
                       spec(T.DECIMAL))


# -- JSON ------------------------------------------------------------------------------


def test_json_text_is_parsed_so_it_equals_a_driver_parsed_document():
    source, target = spec(T.TEXT), spec(T.JSON)
    assert same_across('{"b": [1, 2.0], "a": "x"}', {"a": "x", "b": [1, 2]}, source, target)
    assert same_across('{"a":1}', '{ "a" : 1.0 }', source, target)
    assert not same_across('{"a":1}', '{"a":2}', source, target)
    assert same_across("[1, 2]", [1, 2], source, target)


def test_json_numbers_keep_every_digit():
    source, target = spec(T.TEXT), spec(T.JSON)
    assert same_across('{"n": 12345678901234567890.1234567891}',
                       '{"n": 12345678901234567890.12345678910}', source, target)
    assert not same_across('{"n": 12345678901234567890.1234567891}',
                           '{"n": 12345678901234567890.1234567892}', source, target)


@pytest.mark.parametrize("text", ["{not json", "", "NaN", "[1, Infinity]", '{"a": }', "{'a': 1}",
                                  "[" * 5000])
def test_unparsable_json_never_raises_and_gets_its_own_tag(text):
    (tag, payload), = decode_fields(build_encoder(ColumnKind.JSON, EncodingRules())(text))
    assert tag == TAG_INVALID_JSON and payload == text.encode()
    assert tag != TAG_JSON and tag != TAG_STRING


def test_invalid_json_texts_compare_equal_only_when_identical():
    source, target = spec(T.JSON), spec(T.JSON)
    assert same_across("{bad", "{bad", source, target)
    assert not same_across("{bad", "{bad2", source, target)
    assert not same_across("{bad", '{"a": 1}', source, target)


def test_json_null_and_scalars():
    encode = build_encoder(ColumnKind.JSON, EncodingRules())
    assert encode(None) == build_encoder(ColumnKind.TEXT, EncodingRules())(None)
    assert decode_fields(encode("true")) == [(TAG_JSON, b"true")]
    assert encode("1") == encode(1) == encode(Decimal("1.0"))
    assert decode_fields(encode('"abc"')) == [(TAG_JSON, b'"abc"')]


# -- UUID ------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "12345678-1234-5678-1234-567812345678", "12345678-1234-5678-1234-567812345678".upper(),
    "{12345678-1234-5678-1234-567812345678}", "12345678123456781234567812345678",
    "  12345678-1234-5678-1234-567812345678  ", "urn:uuid:12345678-1234-5678-1234-567812345678",
])
def test_uuid_strings_in_any_spelling_equal_the_uuid_and_its_raw_bytes(text):
    value = UUID("12345678-1234-5678-1234-567812345678")
    source, target = spec(T.STRING), spec(T.UUID)
    assert same_across(text, value, source, target)
    assert same_across(value.bytes, value, spec(T.BINARY), target)  # Oracle RAW(16)
    assert decode_fields(build_encoder(ColumnKind.UUID, EncodingRules())(text)) == [
        (TAG_BINARY, value.bytes)]


def test_an_invalid_uuid_string_stays_a_string():
    encode = build_encoder(ColumnKind.UUID, EncodingRules())
    for text in ("not-a-uuid", "1234", "12345678-1234-5678-1234-56781234567Z"):
        assert decode_fields(encode(text)) == [(TAG_STRING, text.encode())]
    assert not same_across("not-a-uuid", UUID(int=1), spec(T.STRING), spec(T.UUID))


# -- float32 ---------------------------------------------------------------------------


def test_real_and_binary_float_round_both_sides_to_float32():
    f32 = spec(T.FLOAT, f32=True)
    assert same_across(0.1, 0.10000000149011612, f32, f32)  # float64 0.1 vs the stored real
    assert same_across(Decimal("0.1"), 0.10000000149011612, spec(T.DECIMAL), f32)  # NUMBER vs real
    assert same_across(1.0000000001, 1.0, f32, f32)  # below float32 resolution
    assert not same_across(0.1, 0.2, f32, f32)
    assert not same_across(0.1, 0.10000000149011612, spec(T.DOUBLE), spec(T.DOUBLE))  # exact


def test_float32_edges():
    f32 = spec(T.FLOAT, f32=True)
    encode = build_encoder(ColumnKind.FLOAT32, EncodingRules())
    assert decode_fields(encode(1e39)) == [(TAG_SPECIAL, b"Infinity")]  # out of float32 range
    assert decode_fields(encode(float("-inf"))) == [(TAG_SPECIAL, b"-Infinity")]
    assert decode_fields(encode(float("nan"))) == [(TAG_SPECIAL, b"NaN")]
    assert decode_fields(encode(-0.0)) == [(TAG_NUMBER, b"0")]
    assert same_across(None, None, f32, f32)
    assert not same_across(None, 0.0, f32, f32)


# -- booleans and the remaining kinds --------------------------------------------------


def test_a_boolean_column_pair_compares_oracle_number_one_with_postgres_true():
    assert same_across(1, True, spec(T.DECIMAL), spec(T.BOOLEAN))
    assert same_across(0, False, spec(T.DECIMAL), spec(T.BOOLEAN))
    assert not same_across(1, False, spec(T.DECIMAL), spec(T.BOOLEAN))
    off = EncodingRules(booleans_as_numbers=False)
    assert same_across(1, True, spec(T.DECIMAL), spec(T.BOOLEAN), off)
    assert decode_fields(build_encoder(ColumnKind.BOOLEAN, off)(1)) == [(TAG_BOOLEAN, b"1")]
    assert not same_across(2, True, spec(T.DECIMAL), spec(T.BOOLEAN), off)


def test_timestamp_binary_time_and_duration_columns():
    ts = (spec(T.TIMESTAMP), spec(T.TIMESTAMP_TZ))
    assert same_across(datetime(2020, 1, 1), datetime(2020, 1, 1).date(), *ts)
    assert same_across(b"\x01", bytearray(b"\x01"), spec(T.BINARY), spec(T.BLOB))
    assert same_across(timedelta(days=1), timedelta(hours=24), spec(T.INTERVAL), spec(T.INTERVAL))
    assert same_across(None, None, *ts) and not same_across(None, datetime(2020, 1, 1), *ts)


def test_a_value_of_an_unexpected_python_type_falls_back_to_the_generic_encoding():
    encode = build_encoder(ColumnKind.NUMBER, EncodingRules())
    assert decode_fields(encode("12")) == [(TAG_STRING, b"12")]
    assert decode_fields(build_encoder(ColumnKind.TEXT, EncodingRules())(5)) == [
        (TAG_NUMBER, b"5E0")]


# -- hash_batch ------------------------------------------------------------------------


def test_hash_batch_equals_per_row_hashing_and_checks_widths():
    hasher = RowHasher([ColumnSpec("A", T.STRING), ColumnSpec("B", T.DECIMAL)])
    rows = [("x", 1), ("y", Decimal("2.0")), (None, None)]
    assert hasher.hash_batch(rows) == [hasher.hash_row(row) for row in rows]
    assert hasher.hash_batch([]) == []
    with pytest.raises(ValueError, match="Expected 2 values"):
        hasher.hash_batch([("x",)])


def test_hash_batch_throughput_is_reasonable_for_a_ten_column_row():
    """A coarse guard only (a real measurement lives in tests/benchmarks)."""
    columns = ([ColumnSpec(f"S{i}", T.STRING) for i in range(4)]
               + [ColumnSpec(f"N{i}", T.DECIMAL) for i in range(4)]
               + [ColumnSpec("D", T.TIMESTAMP), ColumnSpec("B", T.BINARY)])
    hasher = RowHasher(columns)
    row = ("alpha", "beta", "gamma", "delta", 1, 22, Decimal("333.25"), 4444,
           datetime(2024, 5, 1, 12, 30, 15, 123456), b"\x00\x01\x02\x03")
    batch = [row] * 5_000
    start = time.perf_counter()
    hasher.hash_batch(batch)
    assert len(batch) / (time.perf_counter() - start) > 5_000
