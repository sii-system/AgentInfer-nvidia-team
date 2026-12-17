import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from agentinfer_team.client.transport import Transport
from agentinfer_team.server.worker import WorkerConfig


class TransportTest(unittest.TestCase):
    def test_ssh_preserves_argument_boundaries(self):
        config = {"connection": {"transport": "ssh", "host": "gpu-job", "port": 2202,
                                 "config": "/a directory/server.toml"}}
        transport = Transport.from_config(Path("client.toml"), config)
        command = transport.command("submit", "a", "agent one", "launch it.sh")
        self.assertEqual(command[-4:-1], ("2202", "--", "gpu-job"))
        self.assertTrue(command[-1].endswith(
            "-m agentinfer_team.server.worker --config '/a directory/server.toml' submit a 'agent one' 'launch it.sh'"))

    def test_command_transport_prepends_prefix(self):
        config = {"connection": {"transport": "command", "prefix": ["docker", "exec", "-i", "gpu"],
                                 "python": "/opt/venv/bin/python", "config": "/srv/server.toml"}}
        transport = Transport.from_config(Path("client.toml"), config)
        self.assertEqual(
            transport.command("queue"),
            ("docker", "exec", "-i", "gpu", "/opt/venv/bin/python", "-m",
             "agentinfer_team.server.worker", "--config", "/srv/server.toml", "queue"),
        )

    def test_server_config_parses_resources_and_env(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "server.toml"
            path.write_text('[server]\nstate_dir = "jobs"\nleader_agent = "lead"\n[resources]\ndevices = []\n')
            config = WorkerConfig(path)
            self.assertEqual(config.runtime, Path(temp).resolve() / "jobs")
            self.assertEqual(config.job_env(), {"CUDA_VISIBLE_DEVICES": ""})


@unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open"), "Linux worker required")
class RunnerTest(unittest.TestCase):
    def test_local_queue_without_caches(self):
        with tempfile.TemporaryDirectory(prefix="agentinfer-smoke-") as temp:
            root = Path(temp)
            runner = root / "server with spaces.toml"
            runner.write_text('''[server]
state_dir = "state"
leader_agent = "lead"

[resources]
devices = []

[resources.env]
MODEL_PATH = "/models/a checkpoint"
''')
            client = root / "client.toml"
            client.write_text(f'[connection]\ntransport = "local"\nconfig = {json.dumps(runner.name)}\n')
            prefix = root / "command.toml"
            prefix.write_text(f'''[connection]
transport = "command"
config = {json.dumps(str(runner))}
python = {json.dumps(sys.executable)}
prefix = ["env"]
''')
            source = root / "workspace"
            (source / "assets").mkdir(parents=True)
            (source / "assets/fixture").write_text("fixture")
            script = source / "launch it.sh"
            script.write_text('''set -eu
test -z "$CUDA_VISIBLE_DEVICES"
test -f assets/fixture
printf '%s\n' "$MODEL_PATH" > "$ARTIFACTS_DIR/model"
echo completed
''')
            (source / "timeout.sh").write_text("exec sleep 30\n")

            def call(*args, config=client):
                args = [sys.executable, "-m", "agentinfer_team.client.cli", "--config", str(config), *args]
                return subprocess.run(args, capture_output=True, text=True, check=True, timeout=10).stdout.strip()

            def queue():
                return json.loads(call("queue"))

            def wait_for(read, matches):
                deadline = time.monotonic() + 15
                while True:
                    state = read()
                    if matches(state):
                        return state
                    if time.monotonic() >= deadline:
                        self.fail(f"Timed out waiting for worker, last state: {state}")
                    time.sleep(.05)

            with (root / "worker.log").open("w+") as log:
                process = subprocess.Popen([sys.executable, "-m", "agentinfer_team.server.worker",
                                            "--config", str(runner), "serve"], stdout=log, stderr=log)
                try:
                    wait_for(queue, lambda q: q["reason"] == "worker started; leader resume required")
                    run_id = str(uuid.uuid4())
                    self.assertEqual(call("prepare", "--source", str(source), "--run-id", run_id), run_id)
                    self.assertFalse(queue()["jobs"])
                    call("prepare", "--source", str(source), "--run-id", run_id)
                    call("submit", script.name, "--agent", "agent one", "--prepared", run_id)
                    cancelled = call("submit", script.name, "--agent", "agent two", "--source", str(source))
                    call("cancel", cancelled, config=prefix)
                    cancelled_result = json.loads(call("result", cancelled))
                    self.assertEqual(cancelled_result["status"], "cancelled")
                    call("resume", "--agent", "lead")

                    result = wait_for(lambda: json.loads(call("result", run_id)),
                                      lambda run: run["status"] == "succeeded")
                    self.assertGreater(result["duration_s"], 0)
                    run_dir = Path(result["run_dir"])
                    self.assertTrue((run_dir / "source").is_dir())
                    self.assertEqual((run_dir / "artifacts/model").read_text().strip(), "/models/a checkpoint")
                    self.assertEqual(call("logs", run_id), "completed")

                    timeout = call("submit", "timeout.sh", "--agent", "agent one",
                                   "--source", str(source), "--timeout", ".15")
                    wait_for(lambda: json.loads(call("result", timeout)), lambda run: run["status"] == "timed_out")
                    self.assertEqual(queue()["state"], "READY")
                finally:
                    process.terminate()
                    process.wait(timeout=10)
