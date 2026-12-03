import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import fcntl
import json
import math
from multiprocessing.connection import Client
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
import uuid

from .resources import cpu_snapshot, device_weight_cache, gpu_snapshot, host_weight_cache, memory_snapshot
from .snapshot import ARCHIVE_NAME, DIGEST_NAME, prepare, source_path, unpack_snapshot
from .transport import local_path, read_config


IDLE_SECONDS = 0.2
CLEANUP_SECONDS = 8
CACHE_SOCKETS = {"host": "host-weight-cache.sock", "device": "device-weight-cache.sock"}
PR_SET_CHILD_SUBREAPER = 36


class WorkerConfig:
    def __init__(self, path):
        config = read_config(path)
        legacy = "worker" not in config
        self.settings = config["team" if legacy else "worker"]
        self.root = local_path(path.parent, self.settings.get("state_dir", self.settings.get("root", ".team")))
        self.runtime = local_path(path.parent, self.settings["runtime_dir"]) if "runtime_dir" in self.settings else self.root
        self.cache = config.get("cache", {})
        self.required_caches = tuple(self.cache.get("required", CACHE_SOCKETS if legacy and self.cache else ()))
        if len(set(self.required_caches)) != len(self.required_caches) or not set(self.required_caches) <= CACHE_SOCKETS.keys():
            raise ValueError("cache.required must contain unique host or device names")
        self.cache_timeout_ms = float(self.cache.get("timeout_ms", self.settings.get("cache_timeout_ms", 100)))
        if not 0 < self.cache_timeout_ms <= 10000:
            raise ValueError("cache timeout must be between 0 and 10000 ms")

        resources = config.get("resources", {})
        devices = resources.get("devices", self.cache.get("gpu_uuids") if legacy else None)
        if devices is not None:
            if not isinstance(devices, list) or any(
                not isinstance(device, str) or not device or "," in device or device != device.strip()
                for device in devices
            ):
                raise ValueError("resources.devices must be a list of GPU indices or UUIDs")
        self.devices = None if devices is None else [
            dev if dev.isdecimal() or dev.startswith(("GPU-", "MIG-")) else f"GPU-{dev}"
            for dev in devices
        ]
        self.gpus = [dev.removeprefix("GPU-") for dev in self.devices or []]
        if len(set(self.gpus)) != len(self.gpus):
            raise ValueError("GPU allocation contains duplicate devices")
        self.env = resources.get("env", {})
        if not isinstance(self.env, dict) or any(not isinstance(value, str) for value in self.env.values()):
            raise ValueError("resources.env values must be strings")
        if self.required_caches:
            if not self.devices or any(not dev.startswith("GPU-") for dev in self.devices):
                raise ValueError("shared weight caches require explicitly assigned GPU UUIDs")
            self.checkpoint = str(local_path(path.parent, self.cache["checkpoint"]))
            if "device" in self.required_caches:
                tp = self.cache["tp_size"]
                if type(tp) is not int or tp <= 0 or len(self.gpus) % tp or not self.cache["deployment"]:
                    raise ValueError("invalid Device Weight Cache deployment or TP size")

    def job_env(self):
        env = self.env | {f"{name.upper()}_WEIGHT_CACHE_SOCKET": str(self.runtime / CACHE_SOCKETS[name])
                          for name in self.required_caches}
        if self.devices is not None:
            env["CUDA_VISIBLE_DEVICES"] = ",".join(self.devices)
        return env


def worker_alive(runtime):
    try:
        lock = (runtime / "worker.lock").open("rb")
    except FileNotFoundError:
        return False
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def queue_snapshot(db, runtime, leader):
    state = db.execute("SELECT stalled, probe_ms FROM control").fetchone()
    reason = state["stalled"] if worker_alive(runtime) else "worker_down"
    rows = db.execute("SELECT run_id, agent, status, started FROM jobs "
                      "WHERE status IN ('queued', 'running') ORDER BY seq")
    return {"state": "STALLED" if reason else "READY", "reason": reason,
            "leader": leader, "probe_ms": state["probe_ms"], "jobs": [dict(row) for row in rows]}


def experiment_record(row):
    record = dict(row)
    started, finished = record["started"], record["finished"]
    record["duration_s"] = (
        finished - started
        if started is not None and finished is not None and finished >= started
        else None
    )
    return record


def observe(config_path):
    snapshot = {"sampled_at": time.time(), "gpus": [], "gpu_error": None, "experiments": [], "notes": {},
                "cpu": cpu_snapshot(), "memory": memory_snapshot(), "weight_caches": {},
                "assigned_gpu_uuids": [], "queue": {"state": "UNCONFIGURED", "jobs": [], "reason": "runner_config_missing"}}
    try:
        snapshot["gpus"] = gpu_snapshot()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        snapshot["gpu_error"] = str(exc)
    root = config_path.parent
    if config_path.exists():
        config = WorkerConfig(config_path)
        settings = config.settings
        root, runtime = config.root, config.runtime
        visible = config.devices
        inherited = config.env.get("CUDA_VISIBLE_DEVICES", os.environ.get("CUDA_VISIBLE_DEVICES"))
        if visible is None and inherited is not None:
            visible = inherited.split(",")
        snapshot["assigned_gpu_uuids"] = [
            gpu["uuid"] for gpu in snapshot["gpus"]
            if visible is None or gpu["uuid"] in visible or str(gpu["index"]) in visible
        ]
        for name in config.required_caches:
            try:
                with probe_deadline(min(config.cache_timeout_ms, 100) / 1000):
                    status = cache_status(runtime, name)
                cache = host_weight_cache(status) if name == "host" else device_weight_cache(status, config.cache)
            except (OSError, EOFError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                cache = {"error": str(exc)}
            snapshot["weight_caches"][name] = cache
        snapshot["queue"] = {"state": "STALLED", "jobs": [], "reason": "worker_down", "leader": settings["leader_agent"]}
        database = runtime / "queue.db"
        if database.is_file():
            try:
                with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=1) as db:
                    db.row_factory = sqlite3.Row
                    snapshot["queue"] = queue_snapshot(db, runtime, settings["leader_agent"])
                    rows = db.execute("SELECT seq, run_id, agent, script, status, detail, started, finished FROM jobs "
                                      "ORDER BY (status IN ('queued', 'running')) DESC, seq DESC LIMIT 400")
                    snapshot["experiments"] = [experiment_record(row) for row in rows]
            except sqlite3.Error as exc:
                snapshot["queue"].update(state="UNAVAILABLE", reason=str(exc))
    for note in sorted((root / "notes").glob("*.md"))[:24]:
        with note.open("rb") as handle:
            handle.seek(max(0, note.stat().st_size - 4096))
            snapshot["notes"][note.stem] = handle.read(4096).decode("utf-8", errors="replace").strip()
    return snapshot


class CacheUnavailable(RuntimeError):
    pass


class Team:
    def __init__(self, config_path):
        self.config = WorkerConfig(config_path)
        self.settings = self.config.settings
        self.cache = self.config.cache
        self.gpus = self.config.gpus
        self.root, self.runtime = self.config.root, self.config.runtime
        self.runs = self.root / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        for directory in ("notes", "service-logs"):
            (self.root / directory).mkdir(exist_ok=True)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.runtime / "queue.db", timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                seq INTEGER PRIMARY KEY, run_id TEXT UNIQUE, agent TEXT, script TEXT,
                timeout REAL, digest TEXT, status TEXT DEFAULT 'queued', detail TEXT,
                started REAL, finished REAL
            );
            CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(seq) WHERE status = 'queued';
            CREATE TABLE IF NOT EXISTS control (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                stalled TEXT, caches TEXT, probe_ms REAL
            );
            INSERT OR IGNORE INTO control (singleton, stalled) VALUES (1, 'worker has not started');
        """)

    def submit(self, run_id, agent, script, timeout):
        if timeout is None:
            timeout = self.settings.get("timeout_s", 1800)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if not agent or not script or Path(script).is_absolute() or ".." in Path(script).parts:
            raise ValueError("submit requires an agent and a relative launch script")
        submission = (agent, script, timeout)
        run_dir = self.runs / run_id
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute("SELECT agent, script, timeout FROM jobs WHERE run_id = ?", (run_id,)).fetchone()
            if prior is not None:
                if tuple(prior) != submission:
                    raise ValueError("run ID already belongs to a different submission")
                return
            marker = run_dir / DIGEST_NAME
            if not marker.is_file():
                raise ValueError("source snapshot is not prepared; run team.py prepare first")
            source = source_path(run_dir).resolve()
            launch = (source / script).resolve()
            if not source.is_relative_to(run_dir.resolve()) or not launch.is_relative_to(source) or not launch.is_file():
                raise ValueError("launch script must be a file in the prepared source snapshot")
            digest = marker.read_text().strip()
            self.db.execute("INSERT INTO jobs (run_id, agent, script, timeout, digest) VALUES (?, ?, ?, ?, ?)",
                            (run_id, *submission, digest))

    def control(self):
        return self.db.execute("SELECT stalled, caches, probe_ms FROM control").fetchone()

    def stall(self, reason):
        with self.db:
            self.db.execute("UPDATE control SET stalled = ?", (reason,))

    def resume(self, agent):
        if agent != self.settings["leader_agent"]:
            raise ValueError(f"resume is assigned to {self.settings['leader_agent']}")
        if not worker_alive(self.runtime):
            raise ValueError("start the worker before resuming")
        caches, elapsed = probe_caches(self)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.control()["stalled"] is None:
                raise ValueError("the queue is already running")
            if self.db.execute("SELECT 1 FROM jobs WHERE status = 'running'").fetchone():
                raise ValueError("wait for the worker to recover the interrupted run")
            self.db.execute("UPDATE control SET stalled = NULL, caches = ?, probe_ms = ?",
                            (json.dumps(caches), elapsed))

    def queue(self):
        return queue_snapshot(self.db, self.runtime, self.settings["leader_agent"])

    def claim(self, elapsed):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("UPDATE control SET probe_ms = ?", (elapsed,))
            return self.db.execute("""
                UPDATE jobs SET status = 'running', started = ? WHERE seq = (
                    SELECT seq FROM jobs WHERE status = 'queued' ORDER BY seq LIMIT 1
                ) AND (SELECT stalled FROM control) IS NULL RETURNING *
            """, (time.time(),)).fetchone()

    def cancel(self, run_id):
        with self.db:
            changed = self.db.execute("UPDATE jobs SET status = 'cancelled', finished = ? "
                                      "WHERE run_id = ? AND status = 'queued'", (time.time(), run_id)).rowcount
        if not changed:
            raise ValueError("only a queued run can be cancelled")

    def finish(self, run_id, status, detail, stalled=None):
        with self.db:
            self.db.execute("UPDATE jobs SET status = ?, detail = ?, finished = ? WHERE run_id = ?",
                            (status, detail, time.time(), run_id))
            if stalled:
                self.db.execute("UPDATE control SET stalled = ?", (stalled,))


@contextmanager
def probe_deadline(seconds):
    def expired(signum, frame):
        raise TimeoutError("cache status deadline exceeded")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def cache_status(runtime, name):
    try:
        import msgpack
    except ImportError as exc:
        raise RuntimeError("shared weight caches require the msgpack package") from exc
    with Client(str(runtime / CACHE_SOCKETS[name]), family="AF_UNIX") as conn:
        conn.send_bytes(msgpack.packb({"operation": "status"}, use_bin_type=True))
        return msgpack.unpackb(conn.recv_bytes(maxlength=65536), raw=False)


def probe_caches(team):
    required = team.config.required_caches
    if not required:
        return {}, 0.0
    expected = team.cache
    begin = time.monotonic()
    identities = {}
    try:
        with probe_deadline(team.config.cache_timeout_ms / 1000):
            replies = {}
            for name in required:
                replies[name] = cache_status(team.runtime, name)
        for name, status in replies.items():
            pid = status["pid"]
            if type(pid) is not int or pid <= 0:
                raise ValueError("invalid cache process ID")
            identities[name] = {"pid": pid}
            if name == "host":
                if (status["checkpoint"] != team.config.checkpoint or status["registered_bytes"] <= 0
                        or status["active"] != 0
                        or not set(team.gpus).issubset(gpu.removeprefix("GPU-") for gpu in status["devices"])):
                    raise ValueError("checkpoint, registered memory, devices or active sessions do not match")
            else:
                if "deployment" not in status:
                    raise ValueError("cache status is missing its deployment identifier")
                expected_ranks = {gpu: index % expected["tp_size"] for index, gpu in enumerate(team.gpus)}
                shards = status["shards"]
                if (status["deployment"] != expected["deployment"] or status["active"] != 0
                        or {gpu.removeprefix("GPU-"): shard["rank"] for gpu, shard in shards.items()} != expected_ranks
                        or any(shard["bytes"] <= 0 for shard in shards.values())):
                    raise ValueError("deployment, GPU shards or active leases do not match")
                identities[name]["cache_id"] = status["cache_id"]
        return identities, round((time.monotonic() - begin) * 1000, 3)
    except (OSError, EOFError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        raise CacheUnavailable(f"{name} cache: {exc}") from exc


def subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def cleanup_children():
    # Subreaper 接管孤儿进程，包括另建 session 的 rank。
    pid = os.getpid()
    children = Path(f"/proc/{pid}/task/{pid}/children")
    deadline = time.monotonic() + CLEANUP_SECONDS
    while time.monotonic() < deadline:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        for child in children.read_text().split():
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                continue
        time.sleep(0.01)
    raise RuntimeError("experiment processes did not exit during cleanup")


def supervise(run_dir, script, slot_fd):
    subreaper()
    parent = sys.stdin.fileno()
    exit_code = None
    try:
        if not select.select([parent], [], [], 0)[0]:
            with (run_dir / "run.log").open("ab", buffering=0) as log:
                process = subprocess.Popen(["bash", "--", script], cwd=source_path(run_dir),
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            with ExitStack() as stack:
                fd = os.pidfd_open(process.pid)
                stack.callback(os.close, fd)
                ready, _, _ = select.select([parent, fd], [], [])
                exit_code = process.wait() if fd in ready else None
    finally:
        cleanup_children()
    print(json.dumps({"exit_code": exit_code}), flush=True)
    os.close(slot_fd)


def run_job(team, job, watches):
    run_dir = team.runs / job["run_id"]
    source = source_path(run_dir)
    artifacts = run_dir / "artifacts"
    try:
        if not (run_dir / DIGEST_NAME).is_file():
            # Compatibility for jobs that were already queued before the upgrade.
            source.mkdir()
            unpack_snapshot(run_dir / ARCHIVE_NAME, source)
        if not source.is_dir():
            return "failed", "prepared source directory is missing", None
        artifacts.mkdir()
    except (tarfile.TarError, EOFError, OSError) as exc:
        return "failed", f"initialize experiment directory: {exc}", None

    env = os.environ | team.config.job_env() | {
        "RUN_ID": job["run_id"], "RUN_DIR": str(run_dir), "ARTIFACTS_DIR": str(artifacts),
    }
    with (team.runtime / "slot.lock").open("a") as slot:
        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Worker 退出后 pipe 变为 EOF。监督进程清理结束前一直持有 slot.lock。
        supervisor = subprocess.Popen([sys.executable, "-m", "agentinfer_team.worker", "_supervise",
                                       str(run_dir), job["script"], str(slot.fileno())], env=env,
                                      cwd=Path(__file__).resolve().parents[1],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=(slot.fileno(),),
                                      start_new_session=True)
    with ExitStack() as stack:
        child_fd = os.pidfd_open(supervisor.pid)
        stack.callback(os.close, child_fd)
        ready, _, _ = select.select([*watches, child_fd], [], [], job["timeout"])
        dead = next((watches[fd] for fd in ready if fd in watches), None)
        supervisor.stdin.close()
        try:
            supervisor.wait(timeout=CLEANUP_SECONDS + 2)
        except subprocess.TimeoutExpired:
            supervisor.kill()
            supervisor.wait()
            cleanup_children()
            raise RuntimeError("experiment supervisor timed out during cleanup") from None
        with supervisor.stdout:
            result = supervisor.stdout.read()
        if supervisor.returncode:
            cleanup_children()
            raise RuntimeError(f"experiment supervisor exited with {supervisor.returncode}")
    if dead:
        return "failed", "shared cache exited during run", f"{dead} cache exited during run"
    if not ready:
        return "timed_out", f"timeout after {job['timeout']:g} seconds", None
    code = json.loads(result)["exit_code"]
    return ("succeeded" if code == 0 else "failed"), f"exit code {code}", None


def serve(team):
    if sys.platform != "linux" or not hasattr(os, "pidfd_open"):
        raise RuntimeError("the worker requires Linux with pidfd support")
    subreaper()
    with (team.runtime / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        team.stall("worker started; leader resume required")
        try:
            with (team.runtime / "slot.lock").open("a") as slot:
                deadline = time.monotonic() + CLEANUP_SECONDS + 2
                while True:
                    try:
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("previous experiment supervisor still holds the slot") from None
                        time.sleep(0.05)
                with team.db:
                    team.db.execute("UPDATE jobs SET status = 'interrupted', detail = 'worker exited', finished = ? "
                                    "WHERE status = 'running'", (time.time(),))
            while True:
                state = team.control()
                if state["stalled"]:
                    time.sleep(IDLE_SECONDS)
                    continue
                try:
                    expected = json.loads(state["caches"])
                    with ExitStack() as stack:
                        watches = {}
                        for name, cache in expected.items():
                            try:
                                fd = os.pidfd_open(cache["pid"])
                            except ProcessLookupError:
                                raise CacheUnavailable(f"{name} cache exited") from None
                            stack.callback(os.close, fd)
                            watches[fd] = name
                        while team.control()["stalled"] is None:
                            pending = team.db.execute("SELECT 1 FROM jobs WHERE status = 'queued'").fetchone()
                            exited, _, _ = select.select(list(watches), [], [], 0 if pending else IDLE_SECONDS)
                            if exited:
                                raise CacheUnavailable(f"{watches[exited[0]]} cache exited")
                            if pending:
                                identities, elapsed = probe_caches(team)
                                if identities != expected:
                                    raise CacheUnavailable("cache instance changed; leader resume required")
                                job = team.claim(elapsed)
                                if job is not None:
                                    status, detail, stalled = run_job(team, job, watches)
                                    team.finish(job["run_id"], status, detail, stalled)
                                    if stalled:
                                        break
                except CacheUnavailable as exc:
                    team.stall(str(exc))
        except Exception as exc:
            team.stall(f"worker error: {exc}")
            cleanup_children()
            raise


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "_supervise":
        supervise(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("serve", "queue", "probe", "observe"):
        commands.add_parser(operation)
    submit = commands.add_parser("submit")
    for operation in (submit, *(commands.add_parser(name) for name in ("prepare", "cancel", "logs", "result"))):
        operation.add_argument("run_id", type=uuid.UUID)
    submit.add_argument("agent")
    submit.add_argument("script")
    submit.add_argument("--timeout", type=float)
    commands.add_parser("resume").add_argument("agent")
    args = parser.parse_args()
    operation = args.operation
    team = None
    try:
        if operation == "observe":
            print(json.dumps(observe(args.config), ensure_ascii=False))
            return
        if operation == "prepare":
            config = WorkerConfig(args.config)
            prepare(config.root / "runs", args.run_id.hex, sys.stdin.buffer)
            print(args.run_id)
            return
        team = Team(args.config)
        if operation == "serve":
            serve(team)
        elif operation == "submit":
            team.submit(args.run_id.hex, args.agent, args.script, args.timeout)
            print(args.run_id)
        elif operation == "cancel":
            team.cancel(args.run_id.hex)
        elif operation == "resume":
            team.resume(args.agent)
        elif operation == "queue":
            print(json.dumps(team.queue(), ensure_ascii=False, indent=2))
        elif operation == "probe":
            identities, elapsed = probe_caches(team)
            print(json.dumps({"caches": identities, "probe_ms": elapsed}))
        else:
            run_id = args.run_id.hex
            job = team.db.execute("SELECT * FROM jobs WHERE run_id = ?", (run_id,)).fetchone()
            if job is None:
                raise ValueError("unknown run ID")
            run_dir = team.runs / run_id
            if operation == "logs":
                with (run_dir / "run.log").open("rb") as log:
                    for block in iter(lambda: log.read(65536), b""):
                        sys.stdout.buffer.write(block)
            else:
                print(json.dumps(experiment_record(job) | {"run_dir": str(run_dir)}, ensure_ascii=False, indent=2))
    except (OSError, EOFError, ValueError, TypeError, RuntimeError, tarfile.TarError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")
    finally:
        if team is not None:
            team.db.close()


if __name__ == "__main__":
    main()
