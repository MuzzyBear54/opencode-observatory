"""Storage adapters for the Observatory.

The only adapter currently implemented reads the OpenCode SQLite database
read-only.  Additional adapters (e.g. a JSON exporter) can be added without
changing the analytics layer as long as they return a
:class:`opencode_observatory.model.NormalizedDatabase`.
"""

from __future__ import annotations

from .sqlite_storage import (
    DEFAULT_SOURCE_DB,
    SchemaInfo,
    SourceDatabaseError,
    SqliteStorage,
    open_readonly,
    resolve_source_path,
)

__all__ = [
    "DEFAULT_SOURCE_DB",
    "SchemaInfo",
    "SourceDatabaseError",
    "SqliteStorage",
    "open_readonly",
    "resolve_source_path",
]
