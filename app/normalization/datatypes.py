"""Data-type normalization.

A :class:`TypeNormalizer` maps a database's native type name to a canonical
:class:`~app.core.enums.LogicalType` using a YAML mapping file. Exact numeric
precision and scale are preserved, and so are the fractional-second digits of
timestamp and interval types (kept in ``precision``); directional compatibility
belongs to comparison (:mod:`app.rules.type_rules`).
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from app.core.enums import DatabaseType, LogicalType
from app.core.exceptions import ConfigurationError

_SIZE_GROUP = re.compile(r"\([^()]*\)")

_DEFAULT_MAPPING_DIR = Path("config/type_mappings")

# Logical types whose ``precision`` is the number of fractional-second digits.
FRACTIONAL_TYPES = frozenset(
    {LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ, LogicalType.INTERVAL}
)


class NormalizedType(BaseModel):
    """The canonical form of a column type."""

    model_config = ConfigDict(frozen=True)

    logical_type: LogicalType
    length: int | None = None
    precision: int | None = None
    scale: int | None = None

    def signature(self) -> tuple:
        """Hashable identity used for equality comparison."""
        return (self.logical_type, self.length, self.precision, self.scale)


def _base_type_name(native_type: str) -> str:
    """The bare type name: every ``(...)`` group removed wherever it is, whitespace collapsed.

    ``TIMESTAMP(6) WITH TIME ZONE`` -> ``TIMESTAMP WITH TIME ZONE`` and
    ``INTERVAL DAY(2) TO SECOND(6)`` -> ``INTERVAL DAY TO SECOND``.
    """
    name = native_type or ""
    previous = None
    while previous != name:  # nested groups come off from the inside out
        previous = name
        name = _SIZE_GROUP.sub(" ", name)
    return " ".join(name.split()).upper()


base_type_name = _base_type_name

class TypeNormalizer:
    """Normalizes native type names to logical types for one database."""

    def __init__(
        self,
        type_map: dict[str, LogicalType],
        database_type: str,
        unknown_reasons: dict[str, str] | None = None,
    ) -> None:
        self._type_map = type_map
        self.database_type = database_type
        self._unknown_reasons = unknown_reasons or {}

    @classmethod
    def from_yaml(cls, path: str | Path) -> TypeNormalizer:
        """Load a normalizer from a YAML mapping file."""
        p = Path(path)
        if not p.is_file():
            raise ConfigurationError(f"Type mapping file not found: {p}")
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        raw_map = data.get("type_map", {})
        db = str(data.get("database", p.stem))
        type_map: dict[str, LogicalType] = {}
        for native, logical in raw_map.items():
            try:
                type_map[str(native).strip().upper()] = LogicalType(str(logical).strip().upper())
            except ValueError as exc:
                raise ConfigurationError(
                    f"Unknown logical type '{logical}' for '{native}' in {p}"
                ) from exc
        reasons = {
            str(native).strip().upper(): str(reason).strip()
            for native, reason in (data.get("unknown_reasons") or {}).items()
        }
        return cls(type_map, db, reasons)

    @classmethod
    @functools.cache
    def for_database(
        cls, database_type: DatabaseType, mapping_dir: str | None = None
    ) -> TypeNormalizer:
        """Load and cache the normalizer for a database type.

        The mapping file is ``{mapping_dir}/{database}.yaml``. PostgreSQL/SQL variants
        fall back to a shared engine mapping when a platform-specific one is absent.
        """
        directory = Path(mapping_dir) if mapping_dir else _DEFAULT_MAPPING_DIR
        candidates = _mapping_candidates(database_type)
        for name in candidates:
            candidate = directory / f"{name}.yaml"
            if candidate.is_file():
                return cls.from_yaml(candidate)
        raise ConfigurationError(
            f"No type mapping file found for '{database_type.value}' in {directory} "
            f"(tried: {', '.join(candidates)})"
        )

    def normalize(
        self,
        native_type: str,
        length: int | None = None,
        precision: int | None = None,
        scale: int | None = None,
        fractional_digits: int | None = None,
    ) -> NormalizedType:
        """Return the canonical type for a native type + size qualifiers.

        ``fractional_digits`` is the fractional-second precision of timestamp and interval
        types (Oracle ``data_scale``, PostgreSQL ``datetime_precision``); it comes back as
        ``precision``.
        """
        base = _base_type_name(native_type)
        logical = self._type_map.get(base, LogicalType.UNKNOWN)
        # Character-length only matters for string types.
        norm_length = length if logical in {LogicalType.STRING, LogicalType.FIXED_STRING} else None
        if logical == LogicalType.DECIMAL:
            norm_precision = precision
        elif logical in FRACTIONAL_TYPES:
            norm_precision = fractional_digits
        else:
            norm_precision = None
        norm_scale = scale if logical == LogicalType.DECIMAL else None
        return NormalizedType(
            logical_type=logical,
            length=norm_length,
            precision=norm_precision,
            scale=norm_scale,
        )

    def unknown_reason(self, native_type: str) -> str | None:
        """Why a deliberately unmapped native type has no logical type, if the YAML says so."""
        base = _base_type_name(native_type)
        if self._type_map.get(base, LogicalType.UNKNOWN) is not LogicalType.UNKNOWN:
            return None
        return self._unknown_reasons.get(base)


def _mapping_candidates(database_type: DatabaseType) -> list[str]:
    """Ordered list of mapping file stems to try for a database type."""
    engine_fallbacks = {
        DatabaseType.ORACLE: ["oracle"],
        DatabaseType.AZURE_POSTGRESQL: ["azure_postgresql", "postgresql"],
        DatabaseType.AZURE_SQL: ["azure_sql", "sqlserver"],
        DatabaseType.SQLSERVER: ["sqlserver"],
        DatabaseType.MYSQL: ["mysql"],
        DatabaseType.AZURE_MYSQL: ["azure_mysql", "mysql"],
    }
    return engine_fallbacks.get(database_type, [database_type.value])
