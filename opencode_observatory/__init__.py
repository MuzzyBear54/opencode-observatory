"""OpenCode Observatory — local, offline, read-only analytics for OpenCode usage.

The package is intentionally dependency free (Python standard library only).
It reads the OpenCode SQLite database read-only, rebuilds its own normalized
index, and serves a static dashboard plus a JSON API.

Typical use::

    python -m opencode_observatory ingest
    python -m opencode_observatory serve

Nothing is uploaded; no network calls are made.
"""

from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["__version__"]
