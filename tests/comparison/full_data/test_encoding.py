"""FDV-ENC v1: normalisation edge cases, canonical bytes and the row hash."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from app.comparison.full_data.encoding import (
    ENCODING_VERSION,
    TAG_BINARY,
    TAG_INVALID_JSON,
    TAG_NULL,
    TAG_NUMBER,
    TAG_SPECIAL,
    TAG_STRING,
    ColumnSpec,
    EncodingRules,
    RowHasher,
    UnsupportedValueError,
    decimal_text,
    decode_fields,
)

DEFAULT = EncodingRules()


def enc(*values, rules=DEFAULT, fixed=None):
    fixed = fixed or [False] * len(values)
    hasher = RowHasher([ColumnSpec(f"C{i}", fixed_width=f) for i, f in enumerate(fixed)], rules)
    return hasher.encode_row(values)


def same(a, b, **kwargs):
    return enc(a, **kwargs) == enc(b, **kwargs)


def test_version_constant():
    assert ENCODING_VERSION == "FDV-ENC v3"


def test_rows_are_type_tagged_length_prefixed_fields_that_decode_back():
    encoded = enc("ab", 5, None, b"\x00\x01")
    assert decode_fields(encoded) == [
        (TAG_STRING, b"ab"), (TAG_NUMBER, b"5E0"), (TAG_NULL, b""), (TAG_BINARY, b"\x00\x01")]
    assert encoded[:5] == TAG_STRING + (2).to_bytes(4, "big")
    assert decode_fields(b"") == []


def test_length_prefixes_prevent_field_boundary_collisions():
    assert enc("ab", "c") != enc("a", "bc")
    assert enc("", "x", rules=EncodingRules(empty_string_is_null=False)) != enc("x", "")


def test_a_string_never_equals_a_number_or_bytes():
    assert enc("1") != enc(1)
    assert enc("ab") != enc(b"ab")


# -- NULL vs empty string --------------------------------------------------------------


def test_empty_string_is_null_by_default_for_oracle_semantics():
    assert same("", None)
    assert enc("") == enc(None)


def test_empty_string_stays_distinct_from_null_when_the_rule_is_off():
    rules = EncodingRules(empty_string_is_null=False)
    assert not same("", None, rules=rules)
    assert decode_fields(enc("", rules=rules)) == [(TAG_STRING, b"")]


def test_a_blank_padded_fixed_value_is_an_empty_string_not_null():
    assert decode_fields(enc("   ", fixed=[True])) == [(TAG_STRING, b"")]


def test_empty_bytes_are_not_null():
    assert not same(b"", None)


# -- numbers ---------------------------------------------------------------------------


@pytest.mark.parametrize("zero", [Decimal("-0"), -0.0, 0, Decimal("0.00"), Decimal("-0.000"),
                                  False])
def test_every_zero_including_negative_zero_encodes_alike(zero):
    assert same(zero, 0)
    assert decode_fields(enc(zero)) == [(TAG_NUMBER, b"0")]


def test_negative_numbers_keep_their_sign():
    assert not same(-5, 5)
    assert decode_fields(enc(Decimal("-1.50"))) == [(TAG_NUMBER, b"-15E-1")]


def test_nan_and_infinities_are_special_values_distinct_from_each_other_and_from_null():
    assert same(float("nan"), Decimal("NaN"))
    assert decode_fields(enc(math.inf)) == [(TAG_SPECIAL, b"Infinity")]
    assert decode_fields(enc(-math.inf)) == [(TAG_SPECIAL, b"-Infinity")]
    values = [float("nan"), math.inf, -math.inf, 0, None]
    assert len({enc(v) for v in values}) == len(values)


def test_trailing_zeros_and_driver_number_types_do_not_matter_by_default():
    reference = enc(Decimal("1.5"))
    for value in (Decimal("1.50"), Decimal("1.500000"), 1.5, Decimal("15E-1")):
        assert enc(value) == reference
    assert enc(5) == enc(Decimal("5.000")) == enc(5.0) == enc(Decimal("5E0")) == enc(Decimal("50E-1"))
    assert enc(1000) == enc(Decimal("1E3")) == enc(Decimal("1.000E+3"))


def test_scale_is_significant_when_trailing_zero_stripping_is_off():
    rules = EncodingRules(strip_trailing_zeros=False)
    assert not same(Decimal("1.50"), Decimal("1.5"), rules=rules)
    assert same(Decimal("1.50"), Decimal("1.50"), rules=rules)
    assert same(Decimal("-0.00"), Decimal("0.00"), rules=rules)  # the sign of zero never counts
    assert decode_fields(enc(Decimal("0.00"), rules=rules)) == [(TAG_NUMBER, b"0E-2")]


def test_numbers_beyond_28_digits_stay_distinct():
    # Decimal.normalize() (and app.normalization.numbers.canonical_number) round to 28 digits
    a = Decimal("1234567890123456789012345678901234567")
    b = Decimal("1234567890123456789012345678901234568")
    assert not same(a, b)
    assert decimal_text(a, True) == b"1234567890123456789012345678901234567E0"
    assert same(a, int(a))


def test_floats_compare_by_their_shortest_repr_like_the_decimal_a_user_stored():
    assert same(0.1, Decimal("0.1"))
    assert not same(0.1 + 0.2, Decimal("0.3"))


def test_booleans_are_numbers_unless_the_rule_is_off():
    assert same(True, 1) and same(False, 0) and not same(True, 0)
    off = EncodingRules(booleans_as_numbers=False)
    assert not same(True, 1, rules=off)
    assert same(True, True, rules=off) and not same(True, False, rules=off)


# -- timestamps ------------------------------------------------------------------------


def test_the_same_instant_in_any_offset_hashes_alike_when_timezones_are_normalised():
    utc = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
    ist = datetime(2024, 5, 1, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert same(utc, ist)
    assert same(utc, datetime(2024, 5, 1, 12, 0))  # naive is read as UTC
    assert not same(utc, datetime(2024, 5, 1, 12, 1, tzinfo=UTC))


def test_offsets_are_kept_when_timezone_normalisation_is_off():
    rules = EncodingRules(normalize_timezone=False)
    utc = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
    ist = datetime(2024, 5, 1, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert not same(utc, ist, rules=rules)
    assert same(utc, utc, rules=rules)
    assert not same(utc, datetime(2024, 5, 1, 12, 0), rules=rules)


def test_dates_equal_midnight_timestamps_so_oracle_date_meets_postgres_date():
    assert same(date(2024, 5, 1), datetime(2024, 5, 1))
    assert not same(date(2024, 5, 1), datetime(2024, 5, 1, 0, 0, 1))


def test_timestamp_precision_rounds_half_up_and_carries_into_the_next_day():
    moment = datetime(2020, 1, 1, 10, 0, 0, 123_456)
    ms = EncodingRules(timestamp_precision=3)
    assert same(moment, datetime(2020, 1, 1, 10, 0, 0, 123_000), rules=ms)
    assert same(datetime(2020, 1, 1, 10, 0, 0, 123_500), datetime(2020, 1, 1, 10, 0, 0, 124_000),
                rules=ms)
    assert not same(moment, datetime(2020, 1, 1, 10, 0, 0, 123_000))  # full precision by default
    whole = EncodingRules(timestamp_precision=0)
    assert same(datetime(2020, 1, 1, 23, 59, 59, 600_000), datetime(2020, 1, 2), rules=whole)


def test_times_and_durations():
    assert same(time(1, 2, 3, 4), time(1, 2, 3, 4)) and not same(time(1, 2, 3), time(1, 2, 4))
    assert same(time(12, 0, tzinfo=timezone(timedelta(hours=2))), time(10, 0))
    assert same(timedelta(days=1, seconds=1), timedelta(seconds=86_401))
    assert not same(timedelta(seconds=1), 1)


# -- text ------------------------------------------------------------------------------


def test_fixed_width_columns_ignore_trailing_spaces_only():
    assert same("ab   ", "ab", fixed=[True])
    assert not same("ab   ", "ab", fixed=[False])
    assert not same("ab\t", "ab", fixed=[True])
    assert not same("ab   ", "ab", fixed=[True], rules=EncodingRules(fixed_string_rtrim=False))
    assert not same("  ab", "ab", fixed=[True])


def test_text_is_hashed_exactly_as_stored_by_default_but_keeps_case():
    assert not same("\u00e9", "e\u0301")  # NFC against NFD is a real difference
    assert same("\u00e9", "\u00e9") and not same("a", "A")
    assert decode_fields(enc("日本")) == [(TAG_STRING, "日本".encode())]
    assert decode_fields(enc("e\u0301")) == [(TAG_STRING, "e\u0301".encode())]


def test_unicode_nfc_makes_normalisation_forms_equal_again():
    nfc = EncodingRules(unicode_nfc=True)
    assert same("\u00e9", "e\u0301", rules=nfc)
    assert decode_fields(enc("e\u0301", rules=nfc)) == [(TAG_STRING, "\u00e9".encode())]
    assert not same("a", "A", rules=nfc)
    # the other text rules still apply on top of either setting
    assert same("e\u0301  ", "e\u0301", fixed=[True], rules=EncodingRules(unicode_nfc=False))
    assert same("", None) and same("\u00e9  ", "e\u0301", fixed=[True], rules=nfc)


def test_the_rule_is_part_of_the_rules_dict():
    assert DEFAULT.as_dict()["unicode_nfc"] is False
    assert EncodingRules(unicode_nfc=True).as_dict()["unicode_nfc"] is True


# -- binary / uuid / json --------------------------------------------------------------


def test_uuid_equals_its_sixteen_raw_bytes():
    value = UUID("12345678-1234-5678-1234-567812345678")
    assert same(value, value.bytes) and same(bytearray(b"ab"), b"ab") and same(memoryview(b"ab"), b"ab")


def test_json_documents_ignore_key_order_and_number_spelling():
    assert same({"a": 1, "b": [1, 2]}, {"b": [1, 2], "a": 1})
    assert same({"a": 1}, {"a": 1.0}) and not same({"a": 1}, {"a": 2})
    # a document that cannot be canonicalised never raises: it gets the invalid-JSON tag
    assert decode_fields(enc({"a": float("nan")})) == [(TAG_INVALID_JSON, b"<unserializable>")]


def test_unsupported_values_fail_without_echoing_the_value():
    class Secret:
        def __repr__(self):
            return "TOP-SECRET-VALUE"

    with pytest.raises(UnsupportedValueError) as error:
        enc(Secret())
    assert "TOP-SECRET-VALUE" not in str(error.value) and "Secret" in str(error.value)


# -- row hash --------------------------------------------------------------------------


def test_row_hash_is_a_stable_sha256_of_the_encoding():
    import hashlib

    hasher = RowHasher([ColumnSpec("A"), ColumnSpec("B")])
    digest = hasher.hash_row(["x", 1])
    assert len(digest) == 32 and digest == hasher.hash_row(("x", Decimal("1.0")))
    assert digest == hashlib.sha256(hasher.encode_row(["x", 1])).digest()
    assert digest != hasher.hash_row(["x", 2]) and digest != hasher.hash_row([1, "x"])
    assert list(hasher.hash_batch([["x", 1], ["x", 2]])) == [digest, hasher.hash_row(["x", 2])]


def test_column_count_must_match_and_zero_columns_hash_to_the_empty_digest():
    with pytest.raises(ValueError, match="Expected 2 values"):
        RowHasher([ColumnSpec("A"), ColumnSpec("B")]).hash_row([1])
    assert len(RowHasher([]).hash_row([])) == 32


def test_rules_are_validated_and_describable():
    with pytest.raises(ValueError):
        EncodingRules(timestamp_precision=7)
    with pytest.raises(ValueError):
        EncodingRules(timestamp_precision=-1)
    assert EncodingRules().as_dict()["timestamp_precision"] == 6
