import json
from pathlib import Path
import tempfile
import unittest

from agentinfer_team.client.panel.progress import progress_snapshot


def result(run_id, score, *, member="a", tag="candidate", decision="retest"):
    return dict(run_id=run_id, round=1, time="2026-01-01T10:10:00Z", member=member, tag=tag,
                decision=decision, score=score, perf=[dict(concurrency=8, output_tps=score)],
                error="private log", source="/private/path")


class ProgressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "baseline.json").write_text(json.dumps(result("base", 100)))
        self.state = dict(phase="evaluating", round=1, baseline_id="base", best_run="base",
                          started="2026-01-01T10:00:00Z", updated="2026-01-01T10:30:00Z",
                          ends="2026-01-01T12:00:00Z", history=[])

    def snapshot(self):
        (self.root / "status.json").write_text(json.dumps(self.state))
        return progress_snapshot(self.root)

    def test_wait_for_mainline_and_choose_lower_score(self):
        self.state["history"] = [
            result("first", 105),
            result("faster", 130, member="b", decision="precision_regression"),
            result("check", 106, tag="confirmation"),
            dict(result("second", 112), round=2),
            dict(result("second-check", 109, tag="confirmation"), round=2),
        ]
        for best, indices, score in [("base", [], 100), ("first", [0], 105), ("second-check", [0, 4], 109)]:
            self.state["best_run"] = best
            view = self.snapshot()
            self.assertEqual(view["best"].score, score)
            self.assertEqual([row["promoted"] for row in view["history"] if "promoted" in row], indices)
            self.assertNotIn("private", json.dumps(view["history"], default=str))

    def test_failed_run_and_failed_confirmation(self):
        failure = result("failed", 1, decision="rejected")
        del failure["perf"], failure["score"]
        self.state["history"] = [failure, result("first", 120, member="b"),
                                 result("check", 121, member="b", tag="confirmation", decision="p95_regression")]
        view = self.snapshot()
        self.assertIsNone(view["history"][0]["score"])
        self.assertIsNone(view["alive"])
        self.state["best_run"] = "first"
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_inconsistent_measurements(self):
        row = result("candidate", 100)
        self.state["history"] = [row]
        row["perf"][0]["concurrency"] = 4
        with self.assertRaises(ValueError):
            self.snapshot()
        row["perf"][0]["concurrency"] = 8
        row["score"] = float("nan")
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_lock_lifetime(self):
        try:
            import fcntl
        except ImportError:
            self.skipTest("POSIX flock unavailable")
        with (self.root / "lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(self.snapshot()["alive"])
        self.assertFalse(self.snapshot()["alive"])
