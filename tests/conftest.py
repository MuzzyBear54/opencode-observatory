"""Shared pytest fixtures for the Observatory test suite.

Tests are dependency-free apart from pytest itself.  Every fixture builds its
own temporary databases, so the suite never touches the real OpenCode data.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(REPO_ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from fixture_db import build_v2_database, write_test_pricing  # noqa: E402
from opencode_observatory.analytics import Analytics  # noqa: E402
from opencode_observatory.config import Settings  # noqa: E402
from opencode_observatory.costs import load_pricing  # noqa: E402
from opencode_observatory.ingest import ingest  # noqa: E402
from opencode_observatory.store import Store  # noqa: E402


@pytest.fixture
def source_db(tmp_path: Path) -> Path:
    return build_v2_database(tmp_path / "opencode.db")


@pytest.fixture
def pricing_file(tmp_path: Path) -> Path:
    return write_test_pricing(tmp_path / "pricing.json")


@pytest.fixture
def store_path(tmp_path: Path, source_db: Path) -> Path:
    destination = tmp_path / "observatory.db"
    ingest(source_path=source_db, store_path=destination)
    return destination


@pytest.fixture
def settings(source_db: Path, store_path: Path, pricing_file: Path) -> Settings:
    return Settings.from_env(
        source_db=source_db,
        store_path=store_path,
        pricing_path=pricing_file,
        web_dir=REPO_ROOT / "web",
        store_titles=False,
    )


@pytest.fixture
def titles_store_path(tmp_path: Path, source_db: Path) -> Path:
    """Index built with the opt-in title storage enabled."""
    destination = tmp_path / "observatory-titles.db"
    ingest(source_path=source_db, store_path=destination, store_titles=True)
    return destination


@pytest.fixture
def titles_settings(
    source_db: Path, titles_store_path: Path, pricing_file: Path
) -> Settings:
    return Settings.from_env(
        source_db=source_db,
        store_path=titles_store_path,
        pricing_path=pricing_file,
        web_dir=REPO_ROOT / "web",
        store_titles=True,
    )


@pytest.fixture
def analytics(store_path: Path, pricing_file: Path, settings: Settings):
    store = Store.open_readonly(store_path)
    instance = Analytics(store, pricing=load_pricing(pricing_file), settings=settings)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def http_server(store_path: Path, pricing_file: Path, settings: Settings):
    from opencode_observatory.server import make_server

    server = make_server("127.0.0.1", 0, settings=settings, pricing_path=pricing_file)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def client(http_server):
    def request(path: str, method: str = "GET"):
        url = "http://127.0.0.1:%d%s" % (http_server.server_address[1], path)
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                body = response.read()
                content_type = response.headers.get("Content-Type", "")
                if "application/json" in content_type:
                    return response.status, json.loads(body.decode("utf-8")), response.headers
                return response.status, body, response.headers
        except urllib.error.HTTPError as exc:
            body = exc.read()
            content_type = exc.headers.get("Content-Type", "")
            if "application/json" in content_type:
                return exc.code, json.loads(body.decode("utf-8")), exc.headers
            return exc.code, body, exc.headers

    return request


@pytest.fixture
def missing_index_client(tmp_path: Path, source_db: Path, pricing_file: Path):
    """A running server whose index has never been built."""
    from opencode_observatory.server import make_server

    settings = Settings.from_env(
        source_db=source_db,
        store_path=tmp_path / "absent" / "observatory.db",
        pricing_path=pricing_file,
        web_dir=REPO_ROOT / "web",
    )
    server = make_server("127.0.0.1", 0, settings=settings, pricing_path=pricing_file)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path: str):
        url = "http://127.0.0.1:%d%s" % (server.server_address[1], path)
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def titles_client(titles_store_path: Path, pricing_file: Path, titles_settings: Settings):
    """HTTP client for an index built with titles enabled."""
    from opencode_observatory.server import make_server

    server = make_server("127.0.0.1", 0, settings=titles_settings, pricing_path=pricing_file)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path: str):
        url = "http://127.0.0.1:%d%s" % (server.server_address[1], path)
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def empty_store(tmp_path: Path) -> Path:
    """An index that exists but contains no records."""
    path = tmp_path / "empty-index.db"
    store = Store(path)
    store.close()
    return path
