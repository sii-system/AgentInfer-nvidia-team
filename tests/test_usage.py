import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from agentinfer_team.client.panel.usage import (
    RolloutTracker,
    _read_goal_fallback,
    collect_agents_usage,
)


class PanelUsageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.codex_home = self.root / ".codex"
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True)

    def _today_rollout(self, thread_id: str) -> Path:
        now = time.localtime()
        day_dir = (
            self.codex_home
            / "sessions"
            / f"{now.tm_year:04d}"
            / f"{now.tm_mon:02d}"
            / f"{now.tm_mday:02d}"
        )
        day_dir.mkdir(parents=True, exist_ok=True)
        return day_dir / f"rollout-{thread_id}.jsonl"

    def test_rollout_tracker_parses_incrementally_and_computes_speed(self):
        tid = "thread-1"
        path = self._today_rollout(tid)
        events_part1 = [
            {"timestamp": "2026-12-22T01:00:00.000Z", "type": "event_msg", "payload": {"type": "user_message"}},
            {
                "timestamp": "2026-12-22T01:00:04.000Z",
                "type": "token_usage_record",
                "payload": {
                    "usage": {"input_tokens": 1000, "output_tokens": 200, "reasoning_output_tokens": 0},
                    "thread_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 900,
                        "output_tokens": 200,
                        "total_tokens": 1200,
                    },
                },
            },
        ]
        path.write_text("\n".join(json.dumps(e) for e in events_part1) + "\n", encoding="utf-8")

        tracker = RolloutTracker(codex_home=self.codex_home)
        m1 = tracker.read_thread(tid)
        self.assertIsNotNone(m1)
        self.assertEqual(m1["calls"], 1)
        self.assertEqual(m1["input_tokens"], 1000)
        self.assertEqual(m1["cached_input_tokens"], 900)
        self.assertEqual(m1["uncached_input_tokens"], 100)
        self.assertEqual(m1["cache_hit_rate_pct"], 90.0)
        self.assertEqual(m1["output_tokens"], 200)
        self.assertEqual(m1["avg_output_tok_s"], 50.0)

        # Append a second call and confirm incremental offset consumption.
        events_part2 = [
            {"timestamp": "2026-12-22T01:00:10.000Z", "type": "response_item", "payload": {"type": "function_call_output"}},
            {
                "timestamp": "2026-12-22T01:00:12.000Z",
                "type": "token_usage_record",
                "payload": {
                    "usage": {"input_tokens": 2000, "output_tokens": 200, "reasoning_output_tokens": 0},
                    "thread_token_usage": {
                        "input_tokens": 3000,
                        "cached_input_tokens": 2850,
                        "output_tokens": 400,
                        "total_tokens": 3400,
                    },
                },
            },
        ]
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(json.dumps(e) for e in events_part2) + "\n")

        m2 = tracker.read_thread(tid)
        self.assertEqual(m2["calls"], 2)
        self.assertEqual(m2["cache_hit_rate_pct"], 95.0)
        self.assertEqual(m2["last_output_tok_s"], 100.0)
        self.assertEqual(m2["total_tokens"], 3400)

    def test_goal_fallback_and_team_collection(self):
        db = self.state_dir / "control.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE sessions (id TEXT, agent TEXT, started REAL, finished REAL, state TEXT, thread_id TEXT)"
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            ("sess-a", "agent-a", 100.0, None, "running", "tid-a"),
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            ("sess-b", "agent-b", 100.0, None, "running", None),
        )
        conn.commit()
        conn.close()

        # agent-a has Codex rollout; agent-b falls back to goal.updated JSONL.
        self._today_rollout("tid-a").write_text(
            json.dumps({
                "timestamp": "2026-12-22T01:00:00.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "model_context_window": 128000,
                        "last_token_usage": {"input_tokens": 4000},
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 9500,
                            "output_tokens": 500,
                            "total_tokens": 10500,
                        },
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )
        (self.state_dir / "sess-b.jsonl").write_text(
            json.dumps({
                "type": "goal.updated",
                "goal": {"tokensUsed": 25000, "timeUsedSeconds": 120.5, "updatedAt": "2026-12-22T01:02:00Z"},
            }) + "\n",
            encoding="utf-8",
        )

        fb = _read_goal_fallback(self.state_dir, "sess-b")
        self.assertEqual(fb["source"], "goal_summary")
        self.assertEqual(fb["total_tokens"], 25000)

        tracker = RolloutTracker(codex_home=self.codex_home)
        report = collect_agents_usage(self.state_dir, tracker, ["agent-a", "agent-b"])
        self.assertEqual([a["id"] for a in report["agents"]], ["agent-a", "agent-b"])
        self.assertEqual(report["agents"][0]["metrics"]["context_window"], 128000)
        self.assertEqual(report["agents"][1]["metrics"]["source"], "goal_summary")
        self.assertEqual(report["totals"]["cache_hit_rate_pct"], 95.0)
        self.assertEqual(report["totals"]["total_tokens"], 10500)


if __name__ == "__main__":
    unittest.main()
