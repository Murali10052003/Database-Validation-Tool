"""Key check of a full data validation: is each table's comparison key served by an index?

Reads metadata only (the table list, the key, optimizer statistics and index catalogs); no table
data is read and nothing is saved. The Run page calls it before a run that was not estimated, so
the user can decide about the tables whose key has no usable index before any load starts.
"""

from __future__ import annotations

from app.core.config import MigrationConfig
from app.core.exceptions import MigrationValidatorError
from app.schemas.api import KeyCheckResponse, KeyCheckTable
from app.services.estimate_service import discovered_context, table_statistics
from app.validators._key_health import key_health
from app.validators.base import ValidationContext
from app.validators.engine import ValidationEngine
from app.validators.full_data_compare import FullDataCompareValidator


class KeyCheckService:
    async def check(self, config: MigrationConfig) -> KeyCheckResponse:
        if not config.validation.uses_row_comparison:
            raise MigrationValidatorError(
                "The key check is available when every row is compared")
        validator = FullDataCompareValidator()
        async with discovered_context(config, ValidationEngine()) as ctx:
            return KeyCheckResponse(tables=await self._tables(ctx, validator))

    @staticmethod
    async def _tables(
        ctx: ValidationContext, validator: FullDataCompareValidator,
    ) -> list[KeyCheckTable]:
        threshold = ctx.config.validation.full_compare.unindexed_block_rows
        assert ctx.source_model is not None
        tables: list[KeyCheckTable] = []
        for schema in ctx.source_model.schemas:
            if ctx.mapping.is_excluded_schema(schema.name):
                continue
            for table in schema.tables:
                if ctx.mapping.is_excluded_table(schema.name, table.name):
                    continue
                plan = await validator.plan_table(ctx, schema.name, table)
                if isinstance(plan, str):  # no key or not comparable: nothing to check
                    continue
                est_rows, _analyzed = await table_statistics(ctx, plan)
                health = await key_health(ctx, plan, est_rows, threshold)
                tables.append(KeyCheckTable(
                    table=health.table, key_columns=list(health.key_columns),
                    indexed_source=health.indexed_source, indexed_target=health.indexed_target,
                    est_rows=health.est_rows, level=health.level, reason=health.reason,
                    unindexed_in=list(health.unindexed_in)))
        return tables
