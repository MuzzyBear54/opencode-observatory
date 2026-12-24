"""HTTP API tests: routing, JSON shapes, filters, errors, static assets."""

from __future__ import annotations

import http.client
import json
import threading

import pytest

from fixture_db import (
    SECRET_METADATA,
    SECRET_PROMPT,
    SECRET_SHARE_URL,
    SECRET_TITLE,
    SECRET_TOOL_INPUT,
)


API_GET_ENDPOINTS = [
    "/api",
    "/api/meta",
    "/api/overview",
    "/api/overview?range=all",
    "/api/models?range=all",
    "/api/agents?range=all",
    "/api/sessions?range=all",
    "/api/projects?range=all",
    "/api/usage?range=all",
    "/api/trends?range=all&bucket=day",
    "/api/trends?range=all&bucket=week",
    "/api/delegation?range=all",
    "/api/pricing?range=all",
    "/api/config",
]


@pytest.mark.parametrize("path", API_GET_ENDPOINTS)
def test_endpoints_return_json(client, path):
    status, body, headers = client(path)
    assert status == 200, (path, body)
    assert "application/json" in headers.get("Content-Type", "")
    assert isinstance(body, (dict, list))
    if path.startswith("/api/") and path != "/api":
        assert "range" in body or path in ("/api/meta", "/api/config", "/api/pricing", "/api")


def test_meta_endpoint(client):
    status, body, _ = client("/api/meta")
    assert status == 200
    assert body["schema_version"] == "v2"
    assert body["counts"] == {"projects": 2, "sessions": 4, "messages": 8, "tool_calls": 5}
    assert body["read_only_source"] is True
    assert body["freshness"]["last_ingest_status"] == "ok"
    assert body["pricing"]["configured_models"] == 2


def test_overview_endpoint(client):
    status, body, _ = client("/api/overview?range=all")
    assert status == 200
    totals = body["totals"]
    assert totals["sessions"] == 4
    assert totals["messages"] == 8
    assert totals["tokens"]["total"] == 4285
    assert totals["recorded_cost"] == pytest.approx(0.532)
    assert totals["estimated_cost"] == pytest.approx(0.007853)
    assert body["range"]["spec"] == "all"


def test_models_endpoint(client):
    status, body, _ = client("/api/models?range=all")
    assert status == 200
    assert body["model_count"] == 5
    assert sum(item["calls"] for item in body["models"]) == 6
    assert body["totals"]["priced_messages"] == 4


def test_agents_endpoint(client):
    status, body, _ = client("/api/agents?range=all")
    assert status == 200
    names = {item["agent"] for item in body["agents"]}
    assert names == {"build", "explore", "general", "plan"}
    assert body["delegation_health"]["child_session_invocations"] == 2
    assert body["delegation_health"]["subagent_tool_calls"] == 1
    assert "subagent_invocations_union" not in body["delegation_health"]


def test_sessions_endpoint_filters_and_pagination(client):
    status, body, _ = client("/api/sessions?range=all&limit=2&offset=1")
    assert status == 200
    assert body["total"] == 4
    assert len(body["sessions"]) == 2
    assert body["limit"] == 2
    assert body["offset"] == 1
    assert body["has_more"] is True

    _, filtered, _ = client("/api/sessions?range=all&project=beta")
    assert [item["id"] for item in filtered["sessions"]] == ["ses_other"]

    _, searched, _ = client("/api/sessions?range=all&q=ses_other")
    assert [item["id"] for item in searched["sessions"]] == ["ses_other"]
    assert searched["titles_enabled"] is False
    assert all(item["title"] is None for item in searched["sessions"])

    _, sorted_body, _ = client("/api/sessions?range=all&sort=tokens")
    assert sorted_body["sessions"][0]["id"] == "ses_other"

    _, capped, _ = client("/api/sessions?range=all&limit=99999")
    assert capped["limit"] == 500


def test_session_detail_endpoint(client):
    status, body, _ = client("/api/sessions/ses_root?range=all")
    assert status == 200
    assert body["session"]["id"] == "ses_root"
    assert len(body["timeline"]) == 4
    assert [child["id"] for child in body["children"]] == ["ses_child", "ses_grand"]
    assert body["totals"]["tokens"]["total"] == 1360


def test_unknown_session_returns_404_json(client):
    status, body, headers = client("/api/sessions/does-not-exist")
    assert status == 404
    assert "application/json" in headers.get("Content-Type", "")
    assert body["error"] == "session_not_found"


def test_unknown_route_returns_404_json(client):
    status, body, headers = client("/api/does-not-exist")
    assert status == 404
    assert body["error"] == "not_found"
    assert "application/json" in headers.get("Content-Type", "")

    status, body, _ = client("/api/sessions/one/two")
    assert status == 404
    assert body["error"] == "not_found"


def test_invalid_range_returns_400(client):
    status, body, _ = client("/api/overview?range=yesterday")
    assert status == 400
    assert body["error"] == "invalid_range"

    status, body, _ = client("/api/trends?range=all&bucket=month")
    assert status == 400
    assert body["error"] == "analytics_error"

    status, body, _ = client("/api/sessions?limit=abc")
    assert status == 400
    assert body["error"] == "invalid_request"


def test_range_query_accepted(client):
    status, body, _ = client("/api/overview?range=2026-01-05..2026-01-05")
    assert status == 200
    assert body["range"]["bounded"] is True
    status, body, _ = client("/api/overview?range=today")
    assert status == 200
    assert body["range"]["spec"] == "today"
    status, body, _ = client("/api/overview?range=7d")
    assert status == 200
    assert body["range"]["spec"] == "7d"


def test_pricing_endpoint(client):
    status, body, _ = client("/api/pricing?range=all")
    assert status == 200
    assert body["model_count"] == 2
    assert body["coverage"]["priced_messages"] == 4
    assert body["coverage"]["unpriced_messages"] == 2


def test_config_endpoint(client):
    status, body, _ = client("/api/config")
    assert status == 200
    assert body["privacy"]["stores_message_text"] is False
    assert body["privacy"]["network_access"] is False
    assert body["accounting_rules"]


def test_static_index_and_assets(client):
    status, body, headers = client("/")
    assert status == 200
    assert "text/html" in headers.get("Content-Type", "")
    assert b"OpenCode Observatory" in body
    assert b"app.js" in body

    status, body, headers = client("/app.js")
    assert status == 200
    assert "javascript" in headers.get("Content-Type", "")
    assert b"renderOverview" in body

    status, body, headers = client("/styles.css")
    assert status == 200
    assert "text/css" in headers.get("Content-Type", "")
    assert b"--bg" in body


def test_static_404_and_no_traversal(client):
    status, body, _ = client("/nope.txt")
    assert status == 404
    status, body, _ = client("/%2e%2e%2f%2e%2e%2fetc%2fpasswd")
    assert status in (403, 404)
    assert b"root:" not in body


def test_head_request(client):
    status, body, headers = client("/", method="HEAD")
    assert status == 200
    assert body == b""
    assert headers.get("Content-Length")


def test_security_headers(client):
    _, _, headers = client("/")
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert "Content-Security-Policy" in headers
    assert headers.get("Referrer-Policy") == "no-referrer"


def test_no_sensitive_content_in_any_endpoint(client):
    secrets = [SECRET_METADATA, SECRET_PROMPT, SECRET_SHARE_URL, SECRET_TOOL_INPUT, SECRET_TITLE]
    for path in API_GET_ENDPOINTS + ["/api/sessions/ses_root?range=all", "/api/sessions?range=all"]:
        status, body, _ = client(path)
        text = json.dumps(body) if not isinstance(body, (bytes, str)) else str(body)
        for secret in secrets:
            assert secret not in text, (path, secret)


def test_missing_index_returns_503(missing_index_client):
    status, body = missing_index_client("/api/overview")
    assert status == 503
    assert body["error"] == "index_not_found"
    assert "ingest" in body["hint"]


def test_invalid_pricing_degrades_instead_of_failing(tmp_path, store_path, settings):
    import urllib.request

    from opencode_observatory.server import make_server

    bad = tmp_path / "bad-pricing.json"
    bad.write_text("{not json", encoding="utf-8")
    server = make_server("127.0.0.1", 0, settings=settings, pricing_path=bad)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % server.server_address[1]
        with urllib.request.urlopen(base + "/api/overview?range=all", timeout=15) as response:
            status = response.status
            body = json.loads(response.read().decode("utf-8"))
        assert status == 200
        assert body["totals"]["estimated_cost"] is None
        with urllib.request.urlopen(base + "/api/pricing?range=all", timeout=15) as response:
            pricing = json.loads(response.read().decode("utf-8"))
        assert pricing["error"]
        assert pricing["model_count"] == 0
        assert pricing["coverage"]["priced_messages"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_titles_are_not_returned_without_opt_in(client):
    status, body, _ = client("/api/sessions?range=all")
    assert status == 200
    assert body["titles_enabled"] is False
    assert all(item["title"] is None for item in body["sessions"])
    _, detail, _ = client("/api/sessions/ses_grand?range=all")
    assert detail["session"]["title"] is None
    _, delegation, _ = client("/api/delegation?range=all")
    assert all(node["title"] is None for node in delegation["nodes"])
    _, meta, _ = client("/api/meta")
    assert meta["titles_enabled"] is False
    _, config, _ = client("/api/config")
    assert config["privacy"]["stores_session_titles"] is False


def test_titles_are_returned_only_when_enabled(titles_client):
    status, body = titles_client("/api/sessions?range=all")
    assert status == 200
    assert body["titles_enabled"] is True
    assert any(item["title"] == SECRET_TITLE for item in body["sessions"])
    _, detail = titles_client("/api/sessions/ses_grand?range=all")
    assert detail["session"]["title"] == SECRET_TITLE
    _, delegation = titles_client("/api/delegation?range=all")
    assert any(node["title"] == SECRET_TITLE for node in delegation["nodes"])


# ------------------------------------------------------------------ host header
@pytest.mark.parametrize(
    "host, expected",
    [
        ("127.0.0.1:%d", 200),
        ("localhost:%d", 200),
        ("LOCALHOST.:%d", 200),
        ("[::1]:%d", 200),
        ("192.168.1.20:%d", 200),
        ("attacker.example:%d", 421),
        ("127.0.0.1.attacker.example:%d", 421),
        ("localhost.attacker.example", 421),
        ("", 421),
    ],
)
@pytest.mark.parametrize("path", ["/api/overview?range=all", "/"])
def test_requests_must_name_this_machine(http_server, host, expected, path):
    """A website that points its own domain at 127.0.0.1 gets no data."""
    port = http_server.server_address[1]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.putrequest("GET", path, skip_host=True)
        connection.putheader("Host", host % port if "%d" in host else host)
        connection.endheaders()
        response = connection.getresponse()
        body = response.read()
        assert response.status == expected
        if expected == 421:
            assert body == b"unknown host name\n"
    finally:
        connection.close()


def test_configured_host_name_is_accepted():
    from opencode_observatory.server import host_allowed

    assert host_allowed("workstation.internal:8000", "workstation.internal")
    assert not host_allowed("workstation.internal:8000", "127.0.0.1")
    assert not host_allowed("", "")
    assert host_allowed(None)
