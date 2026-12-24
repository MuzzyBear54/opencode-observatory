"""CLI tests: doctor, ingest, summary, export, argument errors."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from fixture_db import EXPECTED, SECRET_TITLE

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_cli(args, timeout: int = 60):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    for key in list(env):
        if key.startswith("OPENCODE_OBSERVATORY_") or key == "OPENCODE_DB":
            env.pop(key, None)
    return subprocess.run(
        [sys.executable, "-m", "opencode_observatory"] + [str(arg) for arg in args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_version():
    result = run_cli(["--version"])
    assert result.returncode == 0
    assert "1.0.0" in result.stdout


def test_no_arguments_prints_help():
    result = run_cli([])
    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert "ingest" in result.stdout


def test_doctor_ok(source_db: Path, store_path: Path, pricing_file: Path):
    result = run_cli(
        ["doctor", "--db", source_db, "--store", store_path, "--pricing", pricing_file]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout
    assert "OpenCode Observatory doctor" in output
    assert "schema detected" in output
    assert "v2" in output
    assert "[OK  ]" in output
    assert "Result: OK" in output
    assert "freshness" in output
    assert "pricing config" in output


def test_doctor_missing_source_fails(tmp_path: Path):
    result = run_cli(["doctor", "--db", tmp_path / "absent.db", "--store", tmp_path / "s.db"])
    assert result.returncode == 1
    assert "[FAIL]" in result.stdout
    assert "file not found" in result.stdout


def test_doctor_missing_store_warns_but_source_ok(source_db: Path, tmp_path: Path):
    result = run_cli(["doctor", "--db", source_db, "--store", tmp_path / "absent" / "s.db"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[WARN]" in result.stdout
    assert "python -m opencode_observatory ingest" in result.stdout


def test_ingest_cli(source_db: Path, tmp_path: Path):
    store = tmp_path / "cli-store" / "observatory.db"
    first = run_cli(["ingest", "--db", source_db, "--store", store])
    assert first.returncode == 0, first.stdout + first.stderr
    assert "status         : ok" in first.stdout
    assert "sessions       : 4" in first.stdout
    assert "messages       : 8" in first.stdout
    assert store.is_file()

    second = run_cli(["ingest", "--db", source_db, "--store", store])
    assert second.returncode == 0
    assert "status         : skipped" in second.stdout

    forced = run_cli(["ingest", "--db", source_db, "--store", store, "--force"])
    assert forced.returncode == 0
    assert "status         : ok" in forced.stdout


def test_ingest_missing_source_exit_code(tmp_path: Path):
    result = run_cli(["ingest", "--db", tmp_path / "absent.db", "--store", tmp_path / "s.db"])
    assert result.returncode == 2
    assert "error:" in result.stderr


def test_summary_table(source_db: Path, store_path: Path, pricing_file: Path):
    result = run_cli(["summary", "--store", store_path, "--pricing", pricing_file])
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout
    assert "OpenCode Observatory — summary" in output
    assert "Range: All time" in output
    assert "sessions          : 4" in output
    assert "messages          : 8" in output
    assert "4,285" in output
    assert "$0.5320" in output
    assert "child sessions" in output
    assert "subagent calls" in output


def test_summary_json(source_db: Path, store_path: Path, pricing_file: Path):
    result = run_cli(
        ["summary", "--store", store_path, "--pricing", pricing_file, "--format", "json"]
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert set(payload) == {"meta", "overview", "delegation", "pricing"}
    totals = payload["overview"]["totals"]
    assert totals["sessions"] == EXPECTED["sessions"]
    assert totals["tokens"]["total"] == EXPECTED["tokens"]["total"]
    assert payload["pricing"]["coverage"]["priced_messages"] == 4


def test_summary_explicit_range(source_db: Path, store_path: Path, pricing_file: Path):
    result = run_cli(
        [
            "summary",
            "--store",
            store_path,
            "--pricing",
            pricing_file,
            "--range",
            "2026-01-05..2026-01-05",
            "--format",
            "json",
        ]
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["overview"]["totals"]["sessions"] == 3
    assert payload["overview"]["totals"]["tokens"]["total"] == 1785


def test_summary_invalid_range(store_path: Path, pricing_file: Path):
    result = run_cli(
        ["summary", "--store", store_path, "--pricing", pricing_file, "--range", "nonsense"]
    )
    assert result.returncode == 2
    assert "error:" in result.stderr
    assert "unsupported range" in result.stderr


def test_summary_without_index(tmp_path: Path):
    result = run_cli(["summary", "--store", tmp_path / "absent.db"])
    assert result.returncode == 2
    assert "ingest" in result.stderr


def test_export(source_db: Path, store_path: Path, pricing_file: Path, tmp_path: Path):
    destination = tmp_path / "exports" / "bundle.json"
    result = run_cli(
        ["export", "--store", store_path, "--pricing", pricing_file, "--out", destination]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert destination.is_file()
    bundle = json.loads(destination.read_text())
    for key in (
        "generated_at",
        "meta",
        "config",
        "overview",
        "models",
        "agents",
        "projects",
        "usage",
        "trends",
        "delegation",
        "pricing",
        "sessions",
    ):
        assert key in bundle
    assert bundle["overview"]["totals"]["sessions"] == 4
    assert bundle["overview"]["totals"]["tokens"]["total"] == 4285
    assert SECRET_TITLE not in destination.read_text()


def test_export_requires_out(store_path: Path):
    result = run_cli(["export", "--store", store_path])
    assert result.returncode != 0
    assert "required" in result.stderr.lower() or "out" in result.stderr.lower()


def test_help_lists_all_commands():
    result = run_cli([])
    assert result.returncode == 0
    for command in ("ingest", "serve", "summary", "export", "doctor"):
        assert command in result.stdout


def test_ingest_cli_rejects_store_aliasing_source(source_db: Path):
    before = source_db.read_bytes()
    result = run_cli(["ingest", "--db", source_db, "--store", source_db])
    assert result.returncode == 2
    assert "aliases protected database" in result.stderr
    assert source_db.read_bytes() == before


def test_export_cli_rejects_store_aliasing_source(source_db: Path):
    result = run_cli(["export", "--db", source_db, "--store", source_db, "--out", source_db.with_suffix(".json")])
    assert result.returncode == 2
    assert "aliases protected database" in result.stderr


def test_export_cli_rejects_source_and_index_destinations(
    source_db: Path, store_path: Path, pricing_file: Path
):
    source_before = source_db.read_bytes()
    store_before = store_path.read_bytes()
    source_result = run_cli(
        [
            "export",
            "--db",
            source_db,
            "--store",
            store_path,
            "--pricing",
            pricing_file,
            "--out",
            source_db,
        ]
    )
    assert source_result.returncode == 2
    assert "aliases protected database" in source_result.stderr
    assert source_db.read_bytes() == source_before

    index_result = run_cli(
        [
            "export",
            "--store",
            store_path,
            "--pricing",
            pricing_file,
            "--out",
            store_path,
        ]
    )
    assert index_result.returncode == 2
    assert "aliases protected database" in index_result.stderr
    assert store_path.read_bytes() == store_before


def test_ingest_cli_store_titles_flag(source_db: Path, tmp_path: Path):
    store = tmp_path / "titles-cli.db"
    result = run_cli(["ingest", "--db", source_db, "--store", store, "--store-titles"])
    assert result.returncode == 0, result.stdout + result.stderr
    connection = sqlite3.connect(str(store))
    try:
        titles = [row[0] for row in connection.execute("SELECT title FROM sessions")]
    finally:
        connection.close()
    assert SECRET_TITLE in [title for title in titles if title]
