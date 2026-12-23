"""Files behind the full-data mismatch log: one JSONL file per table partition.

The pure :mod:`app.comparison.full_data.mismatch_log` writes through the small sink defined
here, so all file handling lives outside the comparison package. Files hold keys, kinds and
column names only (never row values) under ``<report_dir>/mismatches/<run>/<table>/``.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from pathlib import Path

from app.core.config import Settings, get_settings

MISMATCH_DIR_NAME = "mismatches"
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def mismatch_root(settings: Settings | None = None) -> Path:
    return Path((settings or get_settings()).report_dir) / MISMATCH_DIR_NAME


def _slug(text: str) -> str:
    return _UNSAFE.sub("_", text).strip("._")[:60] or "x"


def table_dir_name(schema: str, table: str) -> str:
    """A filesystem-safe, collision-free directory name for ``schema.table``."""
    digest = hashlib.sha1(f"{schema}\x00{table}".encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{_slug(schema)}.{_slug(table)}-{digest}"


def partition_file(run_id: str, schema: str, table: str, partition: int) -> str:
    """Path of a partition's file relative to :func:`mismatch_root` (forward slashes)."""
    return f"{_slug(run_id)}/{table_dir_name(schema, table)}/partition-{partition:04d}.jsonl"


def free_disk_mb(path: Path) -> float:
    """Free space, in MiB, of the nearest existing parent of ``path``."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / (1024 * 1024)


class FileSink:
    """Appends JSONL lines; the file is created on the first write, so clean tables leave none."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file = None

    def write(self, line: str) -> None:
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("ab")
        self._file.write(line.encode("utf-8") + b"\n")

    def flush(self) -> int:
        """Durable size in bytes (the offset a resumed run truncates back to)."""
        if self._file is None:
            return 0
        self._file.flush()
        os.fsync(self._file.fileno())
        return self._file.tell()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def discard(self) -> None:
        """Close and delete the file (a failed partition attempt that is retried)."""
        self.close()
        self.path.unlink(missing_ok=True)
