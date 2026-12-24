"""Runtime configuration and default paths.

All settings have environment-variable overrides so the tool can be pointed at
a fixture database during tests without touching user configuration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "DEFAULT_STORE_PATH",
    "DEFAULT_PRICING_PATH",
    "DEFAULT_EVENTS_PATH",
    "DEFAULT_KNOWN_AGENTS",
    "Settings",
    "repo_root",
    "default_web_dir",
]

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent


def repo_root() -> Path:
    """Repository root (the directory containing the package and ``web/``)."""
    return REPO_ROOT


def default_web_dir() -> Path:
    """Location of the static web dashboard."""
    override = os.environ.get("OPENCODE_OBSERVATORY_WEB_DIR")
    if override:
        return Path(override).expanduser()
    return REPO_ROOT / "web"


def _default_store_path() -> Path:
    override = os.environ.get("OPENCODE_OBSERVATORY_STORE")
    if override:
        return Path(override).expanduser()
    return Path("~/.local/share/opencode-observatory/observatory.db").expanduser()


def _default_pricing_path() -> Path:
    override = os.environ.get("OPENCODE_OBSERVATORY_PRICING")
    if override:
        return Path(override).expanduser()
    return Path("~/.config/opencode-observatory/pricing.json").expanduser()


def _default_events_path() -> Path:
    """Premium-gate JSONL ledger written by the premium-gate OpenCode plugin."""
    override = os.environ.get("OPENCODE_OBSERVATORY_EVENTS")
    if override:
        return Path(override).expanduser()
    return Path("~/.local/share/opencode/premium-gate/events.jsonl").expanduser()


DEFAULT_STORE_PATH = _default_store_path()
DEFAULT_PRICING_PATH = _default_pricing_path()
DEFAULT_EVENTS_PATH = _default_events_path()

#: Optional comma-separated inventory of agents the operator *expects* to use.
#: This is the only source for the "configured but unused" report because the
#: Observatory never reads OpenCode config files (out of the approved data
#: boundary).
DEFAULT_KNOWN_AGENTS: Tuple[str, ...] = ()


def _split_agents(value: Optional[str]) -> Tuple[str, ...]:
    if not value:
        return ()
    seen = []
    for chunk in value.split(","):
        name = chunk.strip()
        if name and name not in seen:
            seen.append(name)
    return tuple(seen)


@dataclass(frozen=True)
class Settings:
    """Effective Observatory settings."""

    source_db: Path
    store_path: Path
    pricing_path: Optional[Path] = None
    events_path: Path = field(default_factory=_default_events_path)
    web_dir: Path = field(default_factory=default_web_dir)
    host: str = "127.0.0.1"
    port: int = 8000
    currency: str = "USD"
    known_agents: Tuple[str, ...] = DEFAULT_KNOWN_AGENTS
    store_titles: bool = False
    google_allowance_usd: float = 10.0

    @classmethod
    def from_env(
        cls,
        source_db: Optional[os.PathLike] = None,
        store_path: Optional[os.PathLike] = None,
        pricing_path: Optional[os.PathLike] = None,
        events_path: Optional[os.PathLike] = None,
        web_dir: Optional[os.PathLike] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        store_titles: Optional[bool] = None,
        google_allowance_usd: Optional[float] = None,
    ) -> "Settings":
        """Build settings, preferring explicit arguments over environment."""
        from .adapters.sqlite_storage import resolve_source_path

        source = Path(source_db).expanduser() if source_db else resolve_source_path()
        store = Path(store_path).expanduser() if store_path else DEFAULT_STORE_PATH
        pricing = Path(pricing_path).expanduser() if pricing_path else DEFAULT_PRICING_PATH
        if events_path:
            events = Path(events_path).expanduser()
        else:
            events_env = os.environ.get("OPENCODE_OBSERVATORY_EVENTS")
            events = Path(events_env).expanduser() if events_env else DEFAULT_EVENTS_PATH
        web = Path(web_dir).expanduser() if web_dir else default_web_dir()
        resolved_host = host or os.environ.get("OPENCODE_OBSERVATORY_HOST") or "127.0.0.1"
        resolved_port = port
        if resolved_port is None:
            env_port = os.environ.get("OPENCODE_OBSERVATORY_PORT")
            resolved_port = int(env_port) if env_port and env_port.isdigit() else 8000
        currency = os.environ.get("OPENCODE_OBSERVATORY_CURRENCY") or "USD"
        agents = _split_agents(os.environ.get("OPENCODE_OBSERVATORY_KNOWN_AGENTS"))
        if store_titles is None:
            titles_env = os.environ.get("OPENCODE_OBSERVATORY_STORE_TITLES", "0").strip().lower()
            store_titles = titles_env in ("1", "true", "yes", "on")
        resolved_allowance = google_allowance_usd
        if resolved_allowance is None:
            allowance_env = os.environ.get("OPENCODE_OBSERVATORY_GOOGLE_ALLOWANCE_USD")
            try:
                resolved_allowance = float(allowance_env) if allowance_env not in (None, "") else 10.0
            except (TypeError, ValueError):
                resolved_allowance = 10.0
        if (
            resolved_allowance != resolved_allowance
            or resolved_allowance < 0
            or resolved_allowance == float("inf")
        ):
            resolved_allowance = 10.0
        return cls(
            source_db=source,
            store_path=store,
            pricing_path=pricing,
            events_path=events,
            web_dir=web,
            host=resolved_host,
            port=int(resolved_port),
            currency=currency,
            known_agents=agents,
            store_titles=bool(store_titles),
            google_allowance_usd=float(resolved_allowance),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_db": str(self.source_db),
            "store_path": str(self.store_path),
            "pricing_path": str(self.pricing_path) if self.pricing_path else None,
            "events_path": str(self.events_path),
            "web_dir": str(self.web_dir),
            "host": self.host,
            "port": self.port,
            "currency": self.currency,
            "known_agents": list(self.known_agents),
            "store_titles": self.store_titles,
            "google_allowance_usd": self.google_allowance_usd,
        }
