"""Checks that a run may be resumed, shared by the API and the CLI.

A full data run that was interrupted, failed or cancelled can be continued by a new run: the
ranges it
completed are reused and the rest is compared again (see ``app.comparison.full_data.resume``).
Connection passwords are never stored, so the caller supplies the same configuration again; this
module only decides whether that configuration continues the original run.
"""

from __future__ import annotations

from app.comparison.full_data.resume import config_subset
from app.core.catalog import Catalog, identity
from app.core.config import MigrationConfig

RESUMABLE_STATES = frozenset({"interrupted", "failed", "cancelled"})


class ResumeRefused(Exception):
    """The run cannot be resumed; ``status_code`` is the HTTP status the API answers with."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def check_resume(catalog: Catalog, run_id: str, config: MigrationConfig) -> int:
    """Validate a resume request and return the resume count of the new run."""
    lineage = catalog.run_lineage(run_id)
    if lineage is None:
        raise ResumeRefused(404, "Run not found")
    original = lineage["configuration"]
    validation = original.get("validation", {})
    if not (validation.get("mode") == "full_data" or validation.get("include_row_comparison")):
        raise ResumeRefused(409, "Only a run that compared every row can be resumed")
    if lineage["status"] not in RESUMABLE_STATES:
        raise ResumeRefused(
            409, f"Only an interrupted, failed or cancelled run can be resumed (this run is "
                 f"{lineage['status']})")
    if not config.validation.uses_row_comparison:
        raise ResumeRefused(422, "A run can only be resumed with the row comparison selected")
    if (identity(config.source) != identity(original.get("source", {}))
            or identity(config.target) != identity(original.get("target", {}))):
        raise ResumeRefused(409, "The source or target differs from the run being resumed")
    before = config_subset(original.get("validation", {}).get("full_compare", {}))
    after = config_subset(config.validation.full_compare)
    changed = sorted(
        name for name in {*before, *after} if before.get(name) != after.get(name))
    if changed:
        raise ResumeRefused(
            409, "These settings changed since the run being resumed, so its results cannot be "
                 f"reused: {', '.join(changed)}")
    return lineage["resume_count"] + 1
