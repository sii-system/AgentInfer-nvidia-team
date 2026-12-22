import json
from pathlib import Path
import unittest
from unittest.mock import patch

from agentinfer_team.client.harnesses import (
    HARNESSES,
    get_harness,
    harness_launch,
    mailbox_env,
    resolve_harness_profile,
)


class HarnessesTest(unittest.TestCase):
    def test_builtin_harnesses_registered(self):
        self.assertIn("codex", HARNESSES)
        self.assertIn("agy", HARNESSES)
        self.assertEqual(get_harness("CODEX").name, "codex")
        self.assertEqual(get_harness(" agy ").name, "agy")
        self.assertEqual(get_harness("").name, "codex")

    def test_unknown_harness_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "Unsupported harness"):
            get_harness("nonexistent-harness")

    def test_mailbox_env_empty_and_populated(self):
        self.assertEqual(mailbox_env({}), {})
        env = mailbox_env({
            "messages": {
                "agent": "agent-a",
                "directory": "/tmp/messages",
                "agents": ["agent-a", "agent-b"],
            }
        })
        self.assertEqual(env["AGENTINFER_AGENT_ID"], "agent-a")
        self.assertEqual(env["AGENTINFER_MESSAGES_DIR"], "/tmp/messages")
        self.assertEqual(json.loads(env["AGENTINFER_AGENT_IDS"]), ["agent-a", "agent-b"])

    def test_resolve_profile_sets_defaults_and_builds_launch(self):
        with patch("shutil.which", return_value="/usr/local/bin/codex"):
            profile = resolve_harness_profile({"harness": "codex", "model": "o3"})
        self.assertEqual(profile["harness"], "codex")
        self.assertIn("label", profile)
        self.assertIn("service_tier", profile)

        cmd, env = harness_launch(profile, root=Path("/tmp/project"))
        self.assertEqual(cmd[1:4], ["-m", "agentinfer_team.client.harnesses", "codex"])
        self.assertEqual(json.loads(cmd[4])["harness"], "codex")
        self.assertIn("/tmp/project", env["PYTHONPATH"])

    def test_resolve_agy_profile(self):
        with patch("shutil.which", return_value="/usr/local/bin/agy"):
            profile = resolve_harness_profile({"harness": "agy", "model": "Gemini Neon (High)"})
        self.assertEqual(profile["harness"], "agy")
        self.assertTrue(profile["available"])
        self.assertEqual(profile["model"], "Gemini Neon (High)")


if __name__ == "__main__":
    unittest.main()
