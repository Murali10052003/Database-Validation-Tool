"""Declared capabilities for Azure Database for PostgreSQL."""

from __future__ import annotations

from app.models.capabilities import DatabaseCapabilities

AZURE_POSTGRESQL_CAPABILITIES = DatabaseCapabilities(
    schemas=True,
    indexes=True,
    sequences=True,
    identity_columns=True,
    views=True,
    materialized_views=True,
    procedures=True,
    functions=True,
    triggers=True,
    partitions=True,
    foreign_keys=True,
    check_constraints=True,
    unique_constraints=True,
    generated_columns=True,
    ordered_key_streaming=True,
)
