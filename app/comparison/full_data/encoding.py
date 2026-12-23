"""FDV-ENC v3: the canonical byte encoding hashed for every compared row.

Each value becomes ``tag (1 byte) | length (4 bytes, big endian) | payload`` and the row is
the concatenation of its values in column-mapping order, so ``("ab", "c")`` and ``("a", "bc")``
can never collide and a string never equals a number. The row hash is SHA-256 of that.

One encoder is built per column, once per table, from the source *and* target column types
(:func:`column_kind`): both sides of a column share a kind, so the value is normalised the same
way whichever engine produced it (an Oracle ``BINARY_FLOAT`` against a PostgreSQL ``real`` both
round to float32, an Oracle ``RAW(16)`` against a ``uuid`` both become 16 bytes). A value of
an unexpected Python type falls back to the generic, value-driven :func:`normalize_value`.

v2 changes from v1: JSON text is parsed and canonicalised (unparsable text gets its own tag),
UUID strings become UUID bytes, REAL/BINARY_FLOAT round to float32, and JSON numbers are
canonical decimals. v3 stops applying Unicode NFC to text by default (``unicode_nfc`` turns it back
on), so a value migrated in another normalisation form is a real difference. Pure: no I/O.
Error messages carry the Python type name only, never a value.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from uuid import UUID

from app.core.enums import LogicalType
from app.normalization.strings import canonical_string

ENCODING_VERSION = "FDV-ENC v3"

TAG_NULL = b"N"
TAG_STRING = b"S"
TAG_NUMBER = b"D"
TAG_SPECIAL = b"X"  # NaN and +/-Infinity
TAG_TIMESTAMP = b"T"
TAG_TIMESTAMP_OFFSET = b"A"
TAG_TIME = b"M"
TAG_DURATION = b"V"
TAG_BINARY = b"B"
TAG_BOOLEAN = b"Z"
TAG_JSON = b"J"
TAG_INVALID_JSON = b"K"  # text of a JSON column that does not parse

EPOCH = datetime(1, 1, 1)  # noqa: DTZ001 - naive reference point for microsecond counts
_MICROS_PER_DAY = 86_400 * 1_000_000
_LENGTH = struct.Struct(">I")
_FLOAT32 = struct.Struct(">f")

Encoder = Callable[[object], bytes]


class UnsupportedValueError(TypeError):
    """A value whose type has no canonical encoding."""


@dataclass(frozen=True)
class EncodingRules:
    """How values are normalised before they are encoded (hashed values only, never keys)."""

    # Oracle treats '' as NULL, PostgreSQL does not: compare '' as NULL on both sides.
    empty_string_is_null: bool = True
    # Fractional-second digits kept (0-6), rounded half up as PostgreSQL does on insert.
    timestamp_precision: int = 6
    # CHAR/NCHAR/bpchar are blank padded; ignore trailing spaces for fixed-width columns.
    fixed_string_rtrim: bool = True
    # 1.50 and 1.5 are the same number; off keeps the scale significant.
    strip_trailing_zeros: bool = True
    # Timezone-aware values are compared as UTC instants; off keeps the offset in the hash.
    normalize_timezone: bool = True
    # Oracle has no boolean: a migrated NUMBER(1) 1 must equal PostgreSQL true.
    booleans_as_numbers: bool = True
    # Off: text is hashed exactly as stored, so the same characters in another Unicode form
    # (NFD against NFC) are a difference. On: both sides are NFC-normalised first. Keys are never
    # normalised either way.
    unicode_nfc: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.timestamp_precision <= 6:
            raise ValueError("timestamp_precision must be between 0 and 6")

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ColumnSpec:
    """One compared column as seen by the hasher (the real name on its own side)."""

    name: str
    logical_type: LogicalType = LogicalType.UNKNOWN
    fixed_width: bool = False
    # 32-bit float (Oracle BINARY_FLOAT, PostgreSQL real).
    float32: bool = False


class ColumnKind(str, Enum):
    TEXT = "text"
    NUMBER = "number"
    FLOAT32 = "float32"
    BOOLEAN = "boolean"
    TIMESTAMP = "timestamp"
    TIME = "time"
    DURATION = "duration"
    BINARY = "binary"
    UUID = "uuid"
    JSON = "json"
    GENERIC = "generic"


_TEXT_TYPES = frozenset({LogicalType.STRING, LogicalType.FIXED_STRING, LogicalType.TEXT,
                         LogicalType.ENUM})
_NUMBER_TYPES = frozenset({LogicalType.SMALLINT, LogicalType.INTEGER, LogicalType.BIGINT,
                           LogicalType.DECIMAL, LogicalType.FLOAT, LogicalType.DOUBLE})
_TIMESTAMP_TYPES = frozenset({LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ})
_BINARY_TYPES = frozenset({LogicalType.BINARY, LogicalType.BLOB})


def column_kind(source: ColumnSpec, target: ColumnSpec | None = None) -> ColumnKind:
    """The shared kind of a column pair; mixed or unknown types stay value-driven (GENERIC)."""
    specs = [source] if target is None else [source, target]
    types = {spec.logical_type for spec in specs}
    if any(spec.float32 for spec in specs):
        return ColumnKind.FLOAT32
    if LogicalType.UUID in types:
        return ColumnKind.UUID
    if LogicalType.JSON in types:
        return ColumnKind.JSON
    if LogicalType.BOOLEAN in types:
        return ColumnKind.BOOLEAN
    for kind, members in ((ColumnKind.TEXT, _TEXT_TYPES), (ColumnKind.NUMBER, _NUMBER_TYPES),
                          (ColumnKind.TIMESTAMP, _TIMESTAMP_TYPES),
                          (ColumnKind.BINARY, _BINARY_TYPES)):
        if types <= members:
            return kind
    if types == {LogicalType.TIME}:
        return ColumnKind.TIME
    if types == {LogicalType.INTERVAL}:
        return ColumnKind.DURATION
    return ColumnKind.GENERIC


# -- normalisation primitives ----------------------------------------------------------


def micros_since_epoch(value: datetime) -> int:
    """Exact microseconds since 0001-01-01 of a naive datetime."""
    delta = value - EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def round_micros(micros: int, precision: int) -> int:
    """Round a microsecond count half up to ``precision`` fractional-second digits."""
    unit = 10 ** (6 - precision)
    return (micros + unit // 2) // unit * unit


def to_naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def decimal_text(value: Decimal, strip_trailing_zeros: bool) -> bytes:
    """Exact canonical text ``<sign><digits>E<exponent>`` of a finite decimal.

    Built from the decimal's digit tuple, never ``Decimal.normalize()``: that rounds to the
    context precision (28 digits) and would make distinct NUMBER(38) values compare equal.
    """
    sign, digits, exponent = value.as_tuple()
    if strip_trailing_zeros:
        stripped = list(digits)
        while len(stripped) > 1 and stripped[-1] == 0:
            stripped.pop()
            exponent += 1
        digits = tuple(stripped)
        if digits == (0,):
            return b"0"
    text = "".join(map(str, digits))
    return f"{'-' if sign and text != '0' else ''}{text}E{exponent}".encode("ascii")


def _int_text(value: int, strip_trailing_zeros: bool) -> bytes:
    """:func:`decimal_text` of an int without building a Decimal."""
    if value == 0:
        return b"0" if strip_trailing_zeros else b"0E0"
    digits = str(abs(value))
    exponent = 0
    if strip_trailing_zeros:
        stripped = digits.rstrip("0")
        exponent, digits = len(digits) - len(stripped), stripped
    return f"{'-' if value < 0 else ''}{digits}E{exponent}".encode("ascii")


def to_decimal(value: int | float | Decimal | bool) -> Decimal:
    """Exact decimal of a driver number (floats via their shortest repr)."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(int(value))


def round_float32(value: float) -> float:
    """The nearest 32-bit float (infinity when out of range)."""
    try:
        return _FLOAT32.unpack(_FLOAT32.pack(value))[0]
    except OverflowError:
        return float("inf") if value > 0 else float("-inf")


def encode_field(tag: bytes, payload: bytes) -> bytes:
    return tag + _LENGTH.pack(len(payload)) + payload


NULL_FIELD = encode_field(TAG_NULL, b"")


def _number_field(value: Decimal, rules: EncodingRules) -> tuple[bytes, bytes]:
    if value.is_nan():
        return TAG_SPECIAL, b"NaN"
    if value.is_infinite():
        return TAG_SPECIAL, b"-Infinity" if value < 0 else b"Infinity"
    return TAG_NUMBER, decimal_text(value, rules.strip_trailing_zeros)


def _timestamp_field(value: datetime, rules: EncodingRules) -> tuple[bytes, bytes]:
    offset = value.utcoffset()
    if offset is not None:
        instant = to_naive_utc(value)
        micros = round_micros(micros_since_epoch(instant), rules.timestamp_precision)
        if not rules.normalize_timezone:
            return TAG_TIMESTAMP_OFFSET, f"{micros}|{int(offset.total_seconds())}".encode("ascii")
        return TAG_TIMESTAMP, str(micros).encode("ascii")
    micros = round_micros(
        micros_since_epoch(value.replace(tzinfo=None)), rules.timestamp_precision)
    return TAG_TIMESTAMP, str(micros).encode("ascii")


def _time_field(value: time, rules: EncodingRules) -> tuple[bytes, bytes]:
    micros = (((value.hour * 60 + value.minute) * 60 + value.second) * 1_000_000
              + value.microsecond)
    offset = value.utcoffset()
    if offset is not None and rules.normalize_timezone:
        micros = (micros - int(offset.total_seconds()) * 1_000_000) % _MICROS_PER_DAY
    return TAG_TIME, str(round_micros(micros, rules.timestamp_precision)).encode("ascii")


def _reject_constant(_name: str) -> None:
    raise ValueError("NaN and Infinity are not JSON")


def canonical_json(value: object) -> str:
    """Key-ordered JSON with numbers as canonical decimals (``1`` equals ``1.0``).

    Raises ``ValueError``/``TypeError`` for NaN, non-string keys or unsupported types.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        number = to_decimal(value)
        if not number.is_finite():
            raise ValueError("NaN and Infinity are not JSON")
        return decimal_text(number, True).decode("ascii")
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        return "{" + ",".join(
            f"{json.dumps(key, ensure_ascii=False)}:{canonical_json(value[key])}"
            for key in sorted(value)
        ) + "}"
    raise TypeError("unsupported JSON value")


def _json_field(value: object) -> tuple[bytes, bytes]:
    """JSON text is parsed first; anything that cannot be canonicalised gets the invalid tag."""
    raw = value
    try:
        if isinstance(value, (str, bytes, bytearray)):
            value = json.loads(value, parse_float=Decimal, parse_constant=_reject_constant)
        return TAG_JSON, canonical_json(value).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        if isinstance(raw, str):
            return TAG_INVALID_JSON, raw.encode("utf-8", "surrogatepass")
        if isinstance(raw, (bytes, bytearray)):
            return TAG_INVALID_JSON, bytes(raw)
        return TAG_INVALID_JSON, b"<unserializable>"


def normalize_value(
    value: object, rules: EncodingRules, *, fixed_width: bool = False
) -> tuple[bytes, bytes]:
    """The ``(tag, payload)`` of a value by its Python type (the generic, untyped path)."""
    if value is None:
        return TAG_NULL, b""
    if isinstance(value, bool):
        if rules.booleans_as_numbers:
            return _number_field(Decimal(int(value)), rules)
        return TAG_BOOLEAN, b"1" if value else b"0"
    if isinstance(value, (int, float, Decimal)):
        return _number_field(to_decimal(value), rules)
    if isinstance(value, str):
        if value == "" and rules.empty_string_is_null:
            return TAG_NULL, b""
        text = canonical_string(value) if rules.unicode_nfc else value
        if fixed_width and rules.fixed_string_rtrim:
            text = text.rstrip(" ")
        return TAG_STRING, text.encode("utf-8")
    if isinstance(value, datetime):
        return _timestamp_field(value, rules)
    if isinstance(value, date):
        return _timestamp_field(datetime(value.year, value.month, value.day), rules)
    if isinstance(value, time):
        return _time_field(value, rules)
    if isinstance(value, timedelta):
        micros = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
        return TAG_DURATION, str(micros).encode("ascii")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return TAG_BINARY, bytes(value)
    if isinstance(value, UUID):
        return TAG_BINARY, value.bytes
    if isinstance(value, (dict, list)):
        return _json_field(value)
    raise UnsupportedValueError(f"unsupported value type {type(value).__name__}")


# -- per-column encoders ---------------------------------------------------------------


def build_encoder(kind: ColumnKind, rules: EncodingRules, *, fixed_width: bool = False) -> Encoder:
    """The function that turns one value of a column of ``kind`` into its encoded field."""

    def generic(value: object) -> bytes:
        return encode_field(*normalize_value(value, rules, fixed_width=fixed_width))

    strip = rules.strip_trailing_zeros

    if kind is ColumnKind.TEXT:
        empty_is_null = rules.empty_string_is_null
        rtrim = fixed_width and rules.fixed_string_rtrim
        nfc = rules.unicode_nfc

        def text(value: object) -> bytes:
            if value.__class__ is not str:
                return NULL_FIELD if value is None else generic(value)
            if value == "" and empty_is_null:
                return NULL_FIELD
            payload = canonical_string(value) if nfc else value
            if rtrim:
                payload = payload.rstrip(" ")
            data = payload.encode("utf-8")
            return TAG_STRING + _LENGTH.pack(len(data)) + data

        return text

    if kind is ColumnKind.NUMBER:
        def number(value: object) -> bytes:
            cls = value.__class__
            if cls is int:
                payload = _int_text(value, strip)  # type: ignore[arg-type]
                return TAG_NUMBER + _LENGTH.pack(len(payload)) + payload
            if value is None:
                return NULL_FIELD
            if cls is Decimal or cls is float or cls is bool:
                return encode_field(*_number_field(to_decimal(value), rules))  # type: ignore[arg-type]
            return generic(value)

        return number

    if kind is ColumnKind.FLOAT32:
        def float32(value: object) -> bytes:
            if value is None:
                return NULL_FIELD
            if not isinstance(value, (int, float, Decimal)):
                return generic(value)
            try:
                rounded = round_float32(float(value))
            except (OverflowError, ValueError):
                return generic(value)
            return encode_field(*_number_field(to_decimal(rounded), rules))

        return float32

    if kind is ColumnKind.BOOLEAN:
        as_number = rules.booleans_as_numbers

        def boolean(value: object) -> bytes:
            if value is None:
                return NULL_FIELD
            if isinstance(value, (bool, int, Decimal)) and value in (0, 1):
                if as_number:
                    return encode_field(*_number_field(Decimal(int(value)), rules))
                return encode_field(TAG_BOOLEAN, b"1" if value else b"0")
            return generic(value)

        return boolean

    if kind is ColumnKind.TIMESTAMP:
        def timestamp(value: object) -> bytes:
            if value is None:
                return NULL_FIELD
            if isinstance(value, datetime):
                return encode_field(*_timestamp_field(value, rules))
            return generic(value)

        return timestamp

    if kind is ColumnKind.UUID:
        def uuid_value(value: object) -> bytes:
            if value is None:
                return NULL_FIELD
            if isinstance(value, UUID):
                return encode_field(TAG_BINARY, value.bytes)
            if isinstance(value, str):
                try:
                    return encode_field(TAG_BINARY, UUID(value.strip()).bytes)
                except ValueError:
                    pass  # not a UUID: an invalid string stays a string
            return generic(value)

        return uuid_value

    if kind is ColumnKind.JSON:
        def json_value(value: object) -> bytes:
            return NULL_FIELD if value is None else encode_field(*_json_field(value))

        return json_value

    if kind is ColumnKind.BINARY:
        def binary(value: object) -> bytes:
            if value is None:
                return NULL_FIELD
            if isinstance(value, (bytes, bytearray, memoryview)):
                return encode_field(TAG_BINARY, bytes(value))
            return generic(value)

        return binary

    return generic


def decode_fields(encoded: bytes) -> list[tuple[bytes, bytes]]:
    """Split an encoded row back into ``(tag, payload)`` fields."""
    fields: list[tuple[bytes, bytes]] = []
    position = 0
    while position < len(encoded):
        tag = encoded[position:position + 1]
        (length,) = _LENGTH.unpack_from(encoded, position + 1)
        start = position + 1 + _LENGTH.size
        fields.append((tag, encoded[start:start + length]))
        position = start + length
    return fields


class RowHasher:
    """Encodes and hashes the compared (non-key) columns of rows, in a fixed column order.

    ``counterparts`` are the other side's columns in the same order; the pair decides each
    column's kind. Use :func:`build_hashers` to build the source and target hasher together.
    """

    def __init__(
        self,
        columns: Sequence[ColumnSpec],
        rules: EncodingRules | None = None,
        *,
        counterparts: Sequence[ColumnSpec] | None = None,
    ) -> None:
        if counterparts is not None and len(counterparts) != len(columns):
            raise ValueError("counterparts must match the columns one to one")
        self.columns = tuple(columns)
        self.rules = rules or EncodingRules()
        others = counterparts or [None] * len(self.columns)
        self.kinds = tuple(column_kind(column, other)
                           for column, other in zip(self.columns, others, strict=True))
        self._encoders = tuple(
            build_encoder(kind, self.rules,
                          fixed_width=column.fixed_width or bool(other and other.fixed_width))
            for kind, column, other in zip(self.kinds, self.columns, others, strict=True)
        )

    def encode_columns(self, values: Sequence[object]) -> list[bytes]:
        """The encoded field of each column (what the row hash is built from)."""
        if len(values) != len(self._encoders):
            raise ValueError(f"Expected {len(self._encoders)} values per row, got {len(values)}")
        return [encode(value) for encode, value in zip(self._encoders, values, strict=True)]

    def encode_row(self, values: Sequence[object]) -> bytes:
        if len(values) != len(self._encoders):
            raise ValueError(f"Expected {len(self._encoders)} values per row, got {len(values)}")
        return b"".join([encode(value) for encode, value in zip(self._encoders, values,
                                                                  strict=True)])

    def hash_row(self, values: Sequence[object]) -> bytes:
        """SHA-256 digest (32 bytes) of the encoded row."""
        return hashlib.sha256(self.encode_row(values)).digest()

    def hash_batch(self, rows: Sequence[Sequence[object]]) -> list[bytes]:
        """Row digests of a batch, in order (the API the validator uses)."""
        encoders, width, sha256 = self._encoders, len(self._encoders), hashlib.sha256
        digests: list[bytes] = []
        for row in rows:
            if len(row) != width:
                raise ValueError(f"Expected {width} values per row, got {len(row)}")
            digests.append(sha256(b"".join([encode(value) for encode, value in
                                            zip(encoders, row, strict=True)])).digest())
        return digests


def build_hashers(
    source: Sequence[ColumnSpec], target: Sequence[ColumnSpec], rules: EncodingRules | None = None
) -> tuple[RowHasher, RowHasher]:
    """The source and target hashers of one table, built once from both sides' column types."""
    rules = rules or EncodingRules()
    return (RowHasher(source, rules, counterparts=target),
            RowHasher(target, rules, counterparts=source))
