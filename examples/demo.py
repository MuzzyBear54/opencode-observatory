#!/usr/bin/env python3
"""Open the dashboard on invented data: no OpenCode installation needed.

    python examples/demo.py [--port 8000] [--days 30]

Builds a synthetic OpenCode database in a temporary directory, indexes it with
the normal ingest step and serves the dashboard on localhost.  Everything is
deleted on exit.  The numbers come from a fixed random seed and describe
nobody's real usage.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from fixture_db import V2_SCHEMA  # noqa: E402
from opencode_observatory.config import Settings  # noqa: E402
from opencode_observatory.ingest import ingest  # noqa: E402
from opencode_observatory.server import make_server  # noqa: E402

HOUR = 3_600_000
DAY = 24 * HOUR
PROJECTS = [("shop-backend", 5), ("weather-app", 3), ("notes-cli", 2), ("docs-site", 1)]
# (provider, model, variant, USD per million tokens: input, output, cache read); example prices
MODELS = {
    "sonnet": ("anthropic", "claude-sonnet-4-5", "high", 3.0, 15.0, 0.3),
    "gpt": ("openai", "gpt-5", "medium", 1.25, 10.0, 0.125),
    "mini": ("openai", "gpt-5-mini", "low", 0.25, 2.0, 0.025),
    "deepseek": ("deepseek", "deepseek-chat", None, 0.27, 1.1, 0.07),
}
ROOT_AGENTS = [("build", "sonnet", 6), ("plan", "gpt", 2), ("build", "gpt", 2)]
SUBAGENTS = [("explore", "mini", 5), ("general", "deepseek", 3), ("reviewer", "gpt", 2)]
TOOLS = ["read", "read", "grep", "edit", "bash", "write"]
TITLES = ["Add pagination", "Fix the login redirect", "Speed up the import", "Write the release notes", "Clean up the tests"]


def pick(rng: random.Random, rows):
    return rng.choices(rows, weights=[row[-1] for row in rows])[0]


def build_database(path: Path, days: int = 30, seed: int = 7) -> Path:
    rng = random.Random(seed)
    now = int(time.time() * 1000)
    db = sqlite3.connect(str(path))
    db.executescript(V2_SCHEMA)
    for name, _ in PROJECTS:
        db.execute(
            "INSERT INTO project(id, worktree, vcs, name, time_created, time_updated) VALUES(?,?,?,?,?,?)",
            ("proj_" + name, "/work/" + name, "git", name, now - days * DAY, now),
        )
    count = {"session": 0, "message": 0}

    def session(project, agent, model_key, start, parent=None, depth=0):
        count["session"] += 1
        session_id = "ses_demo%04d" % count["session"]
        provider, model, variant, p_in, p_out, p_cache = MODELS[model_key]
        totals = [0, 0, 0, 0, 0]
        cost_total, at = 0.0, start
        for turn in range(rng.randint(3, 14) if depth == 0 else rng.randint(1, 5)):
            count["message"] += 1
            number = count["message"]  # subagents below take the next numbers
            tokens = {
                "input": rng.randint(900, 9000),
                "output": rng.randint(150, 2200),
                "reasoning": rng.randint(0, 900),
                "cache": {"read": rng.randint(4000, 60000) if turn else 0, "write": 0},
            }
            cost = (tokens["input"] * p_in + (tokens["output"] + tokens["reasoning"]) * p_out
                    + tokens["cache"]["read"] * p_cache) / 1e6
            content = [
                {"type": "tool", "id": "tool_%d_%d" % (number, i), "name": rng.choice(TOOLS),
                 "state": {"status": "error" if rng.random() < 0.05 else "completed"}}
                for i in range(rng.randint(0, 3))
            ]
            end = at + rng.randint(4_000, 90_000)
            if depth == 0 and rng.random() < 0.22:
                content.append({"type": "tool", "id": "tool_sub_%d" % number, "name": "subagent",
                                "state": {"status": "completed"}})
                child_agent, child_model, _ = pick(rng, SUBAGENTS)
                end = max(end, session(project, child_agent, child_model, at + 2_000, session_id, depth + 1))
            data = {
                "agent": agent,
                "model": {"id": model, "providerID": provider, "variant": variant},
                "time": {"created": at, "streamed": at + 900, "completed": end},
                "tokens": tokens, "cost": round(cost, 6), "content": content, "finish": "stop",
            }
            db.execute(
                "INSERT INTO session_message(id, session_id, type, seq, time_created, time_updated, data) "
                "VALUES(?,?,?,?,?,?,?)",
                ("msg_demo%05d" % number, session_id, "assistant", turn + 1, at, end, json.dumps(data)),
            )
            for i, value in enumerate((tokens["input"], tokens["output"], tokens["reasoning"], tokens["cache"]["read"], 0)):
                totals[i] += value
            cost_total += cost
            at = end + rng.randint(5_000, 240_000)
        db.execute(
            "INSERT INTO session_v2(id, project_id, parent_id, title, agent, model, cost, tokens_input, tokens_output, "
            "tokens_reasoning, tokens_cache_read, tokens_cache_write, time_created, time_updated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_id, "proj_" + project, parent, rng.choice(TITLES), agent,
             json.dumps({"id": model, "providerID": provider, "variant": variant}), round(cost_total, 6), *totals, start, at),
        )
        return at

    for day in range(days, 0, -1):
        weekend = time.localtime((now - day * DAY) / 1000).tm_wday >= 5
        for _ in range(rng.randint(0, 2) if weekend else rng.randint(2, 7)):
            agent, model_key, _ = pick(rng, ROOT_AGENTS)
            session(pick(rng, PROJECTS)[0], agent, model_key, now - day * DAY + rng.randint(0, 9 * HOUR))
    db.commit()
    db.close()
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="observatory-demo-") as folder:
        source = build_database(Path(folder) / "opencode.db", days=args.days)
        store = Path(folder) / "index.db"
        ingest(source_path=source, store_path=store)
        pricing = Path(folder) / "pricing.json"
        pricing.write_text(json.dumps({
            "unit": "per_million_tokens",
            "currency": "USD",
            "models": {
                "%s/%s" % (provider, model): {"input": p_in, "output": p_out, "cache_read": p_cache}
                for provider, model, _, p_in, p_out, p_cache in MODELS.values()
            },
        }))
        settings = Settings.from_env(
            source_db=source, store_path=store, pricing_path=pricing,
            events_path=Path(folder) / "no-events.jsonl", web_dir=ROOT / "web", store_titles=False,
        )
        server = make_server("127.0.0.1", args.port, settings=settings, pricing_path=pricing)
        print("Demo with invented data: http://127.0.0.1:%d/#/overview?range=30d  (Ctrl-C ends it)" % server.server_address[1], flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
