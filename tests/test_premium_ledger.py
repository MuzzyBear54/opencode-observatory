"""Tests for the read-only premium-gate ledger view.

Runs under stdlib ``unittest`` (pytest is not installed).  It never touches a
real ledger: every case writes its own temporary JSONL file.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from opencode_observatory.config import Settings
from opencode_observatory.premium_ledger import (
    context_summary,
    read_events,
    routing_summary,
)

def _routing(ts, agent="a", kind="primary", requested="m1", selected="m1",
             reason="none", degraded=False, **extra):
    ev = {
        "ts": ts, "type": "routing", "sessionID": "ses_1",
        "agent": agent, "kind": kind, "reason": reason,
        "requested": requested, "selected": selected, "degraded": degraded,
    }
    ev.update(extra)
    return ev


def _context(ts, phase, estimated_tokens, action="none", agent="a", model="m1", **extra):
    ev = {
        "ts": ts, "type": "context", "sessionID": "ses_1",
        "agent": agent, "model": model, "phase": phase,
        "estimated_tokens": estimated_tokens, "messages": 3, "action": action,
    }
    ev.update(extra)
    return ev


def _compaction(ts, before, after, model="m1", **extra):
    ev = {
        "ts": ts, "type": "compaction", "sessionID": "ses_1",
        "model": model, "before_tokens": before, "after_tokens": after,
        "duration_ms": 100, "ok": True,
    }
    ev.update(extra)
    return ev


def _write_ledger(lines):
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "events.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for line in lines:
            if isinstance(line, str):
                fh.write(line + "\n")
            else:
                fh.write(json.dumps(line) + "\n")
    return tmp, path


class ReadEventsTest(unittest.TestCase):
    def test_read_whitelists_and_counts_malformed(self):
        lines = [
            _routing("2026-11-27T10:00:00Z"),
            _routing("2026-11-27T10:00:01Z"),  # duplicate (same content)
            "{ this is not json",
            "[1, 2, 3]",
            {"ts": "2026-11-27T10:00:02Z", "type": "usage", "agent": "a",
             "prompt": "SECRET_PROMPT"},  # non-observable type -> dropped
            _context("2026-11-27T10:00:03Z", "before", 50000),
            _routing("2026-11-27T10:00:04Z", requested="green", selected="m9",
                      reason="quota", degraded=True, prompt="SECRET", message="body"),
        ]
        tmp, path = _write_ledger(lines)
        try:
            result = read_events(path)
            self.assertTrue(result["existed"])
            self.assertEqual(result["total_lines"], 7)
            self.assertEqual(result["malformed"], 2)  # bad json + non-dict
            types = [ev["type"] for ev in result["events"]]
            # usage is not in the view; routing duplicates both survive.
            self.assertEqual(types.count("routing"), 3)
            self.assertEqual(types.count("context"), 1)
            self.assertTrue(all(ev["type"] in ("routing", "context", "budget", "compaction")
                                for ev in result["events"]))
            # Never returns text.  ("messages" is a whitelisted integer count;
            # the forbidden payloads are the string-valued prompt/message/tool fields.)
            blob = json.dumps(result["events"])
            self.assertNotIn("SECRET", blob)
            self.assertNotIn("SECRET_PROMPT", blob)
            self.assertNotIn('"prompt"', blob)
            self.assertNotIn('"message": "', blob)
            self.assertNotIn('"toolOutput"', blob)
        finally:
            tmp.cleanup()

    def test_budget_event_survives(self):
        budget = {
            "ts": "2026-11-27T10:00:00Z", "type": "budget", "provider": "google",
            "spent_usd": 9.9, "remaining_usd": 0.1, "allowance_usd": 10.0,
            "source": "ledger", "exhausted": True, "message": "SECRET_BODY",
        }
        tmp, path = _write_ledger([budget])
        try:
            events = read_events(path)["events"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "budget")
            self.assertEqual(events[0]["exhausted"], True)
            self.assertNotIn("message", events[0])
        finally:
            tmp.cleanup()

    def test_missing_file(self):
        result = read_events("/nonexistent/events.jsonl")
        self.assertFalse(result["existed"])
        self.assertEqual(result["events"], [])
        self.assertEqual(result["total_lines"], 0)

    def test_malformed_limit(self):
        from opencode_observatory.premium_ledger import LedgerError
        tmp, path = _write_ledger(["not json", "still not json"])
        try:
            ok = read_events(path, malformed_limit=5)
            self.assertEqual(ok["malformed"], 2)
            with self.assertRaises(LedgerError):
                read_events(path, malformed_limit=1)
        finally:
            tmp.cleanup()


class RoutingSummaryTest(unittest.TestCase):
    def test_summary_transitions_and_degraded(self):
        events = [
            _routing("2026-11-27T10:00:00Z", agent="a", selected="m1"),
            _routing("2026-11-27T10:00:01Z", agent="b", kind="fallback",
                      requested="m1", selected="m2", reason="quota", degraded=True),
            _routing("2026-11-26T10:00:00Z", agent="a", selected="m1"),
        ]
        s = routing_summary(events, "all")
        self.assertTrue(s["available"])
        self.assertEqual(s["count"], 3)
        self.assertEqual(s["by_agent"], {"a": 2, "b": 1})
        self.assertEqual(s["by_kind"], {"primary": 2, "fallback": 1})
        self.assertEqual(s["by_reason"], {"none": 2, "quota": 1})
        self.assertEqual(s["requested_to_selected"], 1)
        self.assertEqual(s["degraded"], 1)
        self.assertEqual(s["timeline"]["2026-11-27"], 2)
        self.assertEqual(s["timeline"]["2026-11-26"], 1)

    def test_empty_unavailable(self):
        s = routing_summary([], "all")
        self.assertFalse(s["available"])
        self.assertEqual(s["count"], 0)

    def test_range_excludes_outside(self):
        events = [
            _routing("2026-11-27T10:00:00Z", agent="a"),
            _routing("2026-11-01T10:00:00Z", agent="old"),
        ]
        s = routing_summary(events, "2026-11-27..2026-11-27")
        self.assertEqual(s["count"], 1)
        self.assertEqual(s["by_agent"], {"a": 1})

    def test_invalid_range_raises(self):
        with self.assertRaises(ValueError):
            routing_summary([], "not-a-range")


class ContextSummaryTest(unittest.TestCase):
    def test_before_after_actions_compaction(self):
        events = [
            _context("2026-11-27T10:00:00Z", "before", 100, action="none"),
            _context("2026-11-27T10:00:01Z", "before", 200, action="warn"),
            _context("2026-11-27T10:00:02Z", "before", 300, action="warn"),
            _context("2026-11-27T10:00:03Z", "after", 50),
            _context("2026-11-27T10:00:04Z", "after", 150),
            _compaction("2026-11-27T11:00:00Z", 200000, 50000, model="m1"),
            _compaction("2026-11-27T11:00:01Z", 100000, None, model="m1"),  # after unknown
            _compaction("2026-11-27T11:00:02Z", 300000, 200000, model="m2"),
        ]
        s = context_summary(events, "all")
        self.assertTrue(s["available"])
        self.assertEqual(s["actions"], {"none": 3, "warn": 2})  # 2 "after" default to none
        self.assertEqual(s["before"]["count"], 3)
        self.assertEqual(s["before"]["median"], 200.0)
        self.assertEqual(s["before"]["p90"], 280.0)
        self.assertEqual(s["after"]["count"], 2)
        self.assertEqual(s["after"]["median"], 100.0)
        self.assertEqual(s["after"]["p90"], 140.0)
        self.assertEqual(s["compactions"]["count"], 3)
        self.assertEqual(s["compactions"]["models"], ["m1", "m2"])
        # only 2 pairs have both known: (200000,50000) and (300000,200000)
        self.assertEqual(s["estimated_savings_tokens"], 250000)

    def test_savings_none_without_pairs(self):
        events = [_compaction("2026-11-27T11:00:00Z", 200000, None, model="m1")]
        s = context_summary(events, "all")
        self.assertTrue(s["available"])
        self.assertIsNone(s["estimated_savings_tokens"])

    def test_empty_unavailable(self):
        s = context_summary([], "all")
        self.assertFalse(s["available"])
        self.assertIsNone(s["estimated_savings_tokens"])


class ConfigTest(unittest.TestCase):
    def test_events_path_default_and_override(self):
        original = os.environ.get("OPENCODE_OBSERVATORY_EVENTS")
        try:
            os.environ.pop("OPENCODE_OBSERVATORY_EVENTS", None)
            settings = Settings.from_env()
            self.assertTrue(str(settings.events_path).endswith(
                "premium-gate/events.jsonl"))
            self.assertIn("events_path", settings.to_dict())
            os.environ["OPENCODE_OBSERVATORY_EVENTS"] = "/tmp/custom/ledger.jsonl"
            settings2 = Settings.from_env()
            self.assertEqual(str(settings2.events_path), "/tmp/custom/ledger.jsonl")
            self.assertEqual(settings2.to_dict()["events_path"], "/tmp/custom/ledger.jsonl")
        finally:
            if original is None:
                os.environ.pop("OPENCODE_OBSERVATORY_EVENTS", None)
            else:
                os.environ["OPENCODE_OBSERVATORY_EVENTS"] = original
            # settings is frozen; fresh instances are unaffected by env changes.


if __name__ == "__main__":
    unittest.main()
