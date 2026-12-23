"""Full data configuration: parallel and connection-pool defaults, bounds, request overrides."""

from __future__ import annotations

import pydantic
import pytest

from app.core.config import (
    ConnectionPoolConfig,
    FullCompareConfig,
    ParallelConfig,
    ValidationConfig,
)
from app.schemas.api import MigrationRequest

SOURCE = {"type": "oracle", "host": "h", "service": "s", "username": "u", "password": "p"}
TARGET = {"type": "azure_postgresql", "host": "h", "database": "d", "username": "u",
          "password": "p"}


def test_parallel_and_pool_defaults_match_the_specification():
    parallel = FullCompareConfig().parallel
    assert (parallel.enabled, parallel.max_parallel_tables, parallel.max_parallel_partitions,
            parallel.max_total_workers) == (True, 1, 6, 6)
    assert (parallel.min_rows_for_parallel, parallel.partitions_per_worker,
            parallel.boundary_method, parallel.memory_budget_mb) == (
        1_000_000, 4, "equal_width", 1024)
    assert (parallel.retry_failed_partition, parallel.require_index_range_scan,
            parallel.hash_processes) == (1, True, "auto")
    pool = ValidationConfig().connection_pool
    assert (pool.max_source_connections, pool.max_target_connections, pool.reserve_connections,
            pool.acquire_timeout_seconds, pool.close_timeout_seconds,
            pool.idle_ping_seconds) == (8, 8, 2, 60, 30, 30)


def test_unindexed_key_settings_default_to_ten_million_and_an_empty_allow_list():
    config = FullCompareConfig()
    assert (config.unindexed_block_rows, config.allow_unindexed_tables) == (10_000_000, [])
    with pytest.raises(pydantic.ValidationError):
        FullCompareConfig(unindexed_block_rows=-1)


def test_the_allow_list_holds_trimmed_schema_dot_table_names_without_repeats():
    config = FullCompareConfig(allow_unindexed_tables=[" HR.BIG ", "hr.big", "HR.Other"])
    assert config.allow_unindexed_tables == ["HR.BIG", "HR.Other"]
    for bad in ("BIG", ".BIG", "HR.", " "):
        with pytest.raises(pydantic.ValidationError, match="SCHEMA.TABLE"):
            FullCompareConfig(allow_unindexed_tables=[bad])
    request = MigrationRequest(source=SOURCE, target=TARGET, mode="full_data",
                               full_compare={"allow_unindexed_tables": ["HR.BIG"]})
    assert request.to_migration_config().validation.full_compare.allow_unindexed_tables == [
        "HR.BIG"]


def test_partitions_per_table_cannot_exceed_the_global_worker_cap():
    with pytest.raises(pydantic.ValidationError, match="cannot exceed max_total_workers"):
        ParallelConfig(max_parallel_partitions=8, max_total_workers=4)
    assert ParallelConfig(max_parallel_partitions=4, max_total_workers=4).max_total_workers == 4


def test_the_strategy_defaults_to_one_pair_per_table_and_tables_must_fit_the_budget():
    parallel = ParallelConfig()
    assert (parallel.strategy, parallel.hash_processes, parallel.hash_in_flight_batches,
            parallel.min_rows_for_hash_pool) == ("single_pair", "auto", None, 200_000)
    with pytest.raises(pydantic.ValidationError, match="max_parallel_tables"):
        ParallelConfig(max_parallel_tables=7, max_total_workers=6)
    # key_ranges tables share the pool, so the same numbers are accepted there
    assert ParallelConfig(strategy="key_ranges", max_parallel_tables=7).max_parallel_tables == 7
    with pytest.raises(pydantic.ValidationError):
        ParallelConfig(strategy="threads")


def test_hash_processes_accepts_auto_and_sizes_the_in_flight_window(monkeypatch):
    monkeypatch.setattr("app.core.config.os.cpu_count", lambda: 3)
    auto = ParallelConfig(hash_processes="auto")
    assert auto.resolved_hash_processes() == 2 and auto.resolved_in_flight() == 2  # cores - 1
    monkeypatch.setattr("app.core.config.os.cpu_count", lambda: 64)
    assert ParallelConfig(hash_processes="auto").resolved_hash_processes() == 4  # capped
    assert ParallelConfig(hash_processes=16).resolved_hash_processes() == 16  # explicit wins
    monkeypatch.setattr("app.core.config.os.cpu_count", lambda: 1)
    assert ParallelConfig(hash_processes="auto").resolved_hash_processes() == 1
    assert ParallelConfig(hash_processes=1).resolved_in_flight() == 2  # at least 2
    assert ParallelConfig(hash_processes=4).resolved_in_flight() == 4
    assert ParallelConfig(hash_processes=4, hash_in_flight_batches=8).resolved_in_flight() == 8
    assert ParallelConfig(hash_processes=0).resolved_hash_processes() == 0
    monkeypatch.setattr("app.core.config.os.cpu_count", lambda: 12)
    assert ParallelConfig().resolved_hash_processes() == 4 and (  # the default is "auto"
        ParallelConfig().resolved_in_flight() == 4)
    for bad in (-1, "many"):
        with pytest.raises(pydantic.ValidationError):
            ParallelConfig(hash_processes=bad)
    with pytest.raises(pydantic.ValidationError):
        ParallelConfig(hash_in_flight_batches=0)


@pytest.mark.parametrize("model,field", [
    (ParallelConfig, "max_parallel_tables"), (ParallelConfig, "max_total_workers"),
    (ParallelConfig, "partitions_per_worker"), (ParallelConfig, "min_rows_for_parallel"),
    (ParallelConfig, "retry_failed_partition"), (ParallelConfig, "hash_processes"),
    (ConnectionPoolConfig, "max_source_connections"), (ConnectionPoolConfig, "reserve_connections"),
    (ConnectionPoolConfig, "acquire_timeout_seconds"), (FullCompareConfig, "batch_size"),
])
def test_negative_values_are_rejected(model, field):
    with pytest.raises(pydantic.ValidationError):
        model(**{field: -1})


def test_unknown_settings_are_rejected():
    with pytest.raises(pydantic.ValidationError):
        ParallelConfig(turbo=True)
    with pytest.raises(pydantic.ValidationError):
        ConnectionPoolConfig(turbo=True)


def test_an_old_configuration_without_the_new_sections_still_loads():
    stored = ValidationConfig().model_dump(mode="json", by_alias=True)
    stored["full_compare"].pop("parallel")
    stored.pop("connection_pool")
    restored = ValidationConfig.model_validate(stored)
    assert restored.full_compare.parallel == ParallelConfig()
    assert restored.connection_pool == ConnectionPoolConfig()


def test_the_request_carries_full_compare_settings_into_the_run_configuration():
    request = MigrationRequest(source=SOURCE, target=TARGET, mode="full_data", full_compare={
        "max_rows_per_table": 5000, "parallel": {"max_parallel_partitions": 2,
                                                  "max_total_workers": 3}})
    config = request.to_migration_config().validation.full_compare
    assert config.max_rows_per_table == 5000
    assert (config.parallel.max_parallel_partitions, config.parallel.max_total_workers) == (2, 3)
    assert config.batch_size == 10_000  # omitted values keep their defaults


def test_full_compare_settings_are_refused_outside_full_data_mode_and_when_invalid():
    with pytest.raises(pydantic.ValidationError, match="full data validation only"):
        MigrationRequest(source=SOURCE, target=TARGET, full_compare={"batch_size": 5})
    with pytest.raises(pydantic.ValidationError):
        MigrationRequest(source=SOURCE, target=TARGET, mode="full_data",
                         full_compare={"parallel": {"max_parallel_partitions": 9}})
    with pytest.raises(pydantic.ValidationError):
        MigrationRequest(source=SOURCE, target=TARGET, mode="full_data",
                         full_compare={"unknown": 1})
    plain = MigrationRequest(source=SOURCE, target=TARGET).to_migration_config()
    assert plain.validation.full_compare == FullCompareConfig()
