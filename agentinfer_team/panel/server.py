import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import sys
import time
import tomllib
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..messages import Messages
from ..resources import cpu_utilization
from ..transport import ROOT, Transport, default_team_config, local_path, read_config
from .codex_goal import app_server_environment
from .sessions import session_router


WEB = Path(__file__).with_name("static")


class AgentTask(BaseModel):
    task: str = Field(min_length=1, max_length=12000)
    goal: str | None = Field(default=None, min_length=1, max_length=4000)
    resume_thread: uuid.UUID | None = None


class Panel:
    def __init__(self, path, state_dir):
        self.config_path = path.resolve()
        self.config = read_config(path)
        self.transport = Transport.from_config(path, self.config)
        self.team = self.config.get("team", {})
        self.control = self.config.get("control", {})
        self.agent_config = self.config.get("agents", {})
        self.agent_ids = self.agent_config.get("ids", [])
        self.poll = float(self.control.get("poll_seconds", 5))
        self.codex = shutil.which("codex")
        default = self.read_codex_profile(self.agent_config)
        self.agent_profiles = dict.fromkeys(self.agent_ids, default)
        assigned = set()
        for group in self.agent_config.get("profiles", []):
            profile = self.read_codex_profile(group)
            for agent in group["ids"]:
                if agent not in self.agent_profiles or agent in assigned:
                    raise ValueError(f"Invalid Codex profile assignment for {agent}")
                self.agent_profiles[agent] = profile
                assigned.add(agent)
        self.codex_profiles = list({(p["profile"], p["effort"]): p for p in self.agent_profiles.values()}.values())
        self.project_dir = ROOT if (ROOT / "team.py").is_file() else Path.cwd()
        legacy_state = self.project_dir / "tmp/control"
        if state_dir is None:
            if configured := self.control.get("state_dir"):
                state_dir = local_path(path.parent, configured)
            else:
                state_dir = legacy_state if legacy_state.is_dir() else self.project_dir / ".team/panel"
        self.state_dir = state_dir
        self.messages = Messages(state_dir / "messages", self.agent_ids)
        self.last_sample = None
        self.error = None
        self.running = {}
        self.db = None

    def read_codex_profile(self, settings):
        profile = settings.get("profile", "default")
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        path = codex_home / ("config.toml" if profile == "default" else f"{profile}.config.toml")
        config = {}
        if path.is_file():
            with path.open("rb") as handle:
                config = tomllib.load(handle)
        model, provider = config.get("model"), config.get("model_provider", "openai")
        return {"profile": profile, "model": model, "provider": provider, "effort": settings.get("reasoning_effort", "high"),
                "available": bool(self.codex and model), "service_tier": "default"}

    async def open(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.state_dir / "control.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS transitions (
                id INTEGER PRIMARY KEY, at REAL, phase TEXT, agent TEXT, run_id TEXT, reason TEXT
            );
            CREATE INDEX IF NOT EXISTS transition_time ON transitions(at);
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, agent TEXT, task TEXT, started REAL, finished REAL,
                state TEXT, activity TEXT, thread_id TEXT
            );
        """)
        with self.db:
            self.db.execute("UPDATE sessions SET state='interrupted', finished=? WHERE state='running'", (time.time(),))
        self.record_transition("unknown", reason="collector_start")

    def record_transition(self, phase, agent=None, run_id=None, reason=None):
        phase_info = (phase, agent, run_id, reason)
        previous = self.db.execute("SELECT phase, agent, run_id, reason FROM transitions ORDER BY id DESC LIMIT 1").fetchone()
        if previous is None or tuple(previous) != phase_info:
            with self.db:
                self.db.execute("INSERT INTO transitions(at, phase, agent, run_id, reason) VALUES (?, ?, ?, ?, ?)",
                                (time.time(), *phase_info))

    async def call_runner(self, *arguments):
        process = await asyncio.create_subprocess_exec(
            *self.transport.command(*arguments), cwd=ROOT,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
        except (asyncio.CancelledError, TimeoutError):
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise RuntimeError(stderr.decode(errors="replace").strip()[:500] or f"Runner command exited with {process.returncode}")
        return stdout

    async def collect(self):
        while True:
            begin = time.monotonic()
            try:
                sample = json.loads(await self.call_runner("observe"))
                cpu = sample.get("cpu")
                if cpu:
                    cpu["utilization_pct"] = cpu_utilization((self.last_sample or {}).get("cpu"), cpu)
                self.last_sample = sample
                self.error = None
                phase, active, reason = current_phase(self.last_sample)
                self.record_transition(phase, active.get("agent"), active.get("run_id"), reason)
            except (OSError, RuntimeError, ValueError) as exc:
                self.error = str(exc) or "Runner sample timed out"
                self.record_transition("offline", reason="runner_unavailable")
            await asyncio.sleep(max(0.25, self.poll - (time.monotonic() - begin)))

    def timeline(self, start, end, snapshot):
        before = self.db.execute("SELECT * FROM transitions WHERE at <= ? ORDER BY at DESC LIMIT 1", (start,)).fetchone()
        events = self.db.execute("SELECT * FROM transitions WHERE at > ? AND at < ? ORDER BY at", (start, end)).fetchall()
        initial = dict(before) if before else {"phase": "unknown", "agent": None, "run_id": None, "reason": None}
        points = [(start, initial), *((row["at"], dict(row)) for row in events), (end, {})]
        archives = [(max(start, run["started"]), min(end, run["finished"]), run)
                    for run in snapshot.get("experiments", [])
                    if run["started"] is not None and run["finished"] is not None
                    and run["started"] < end and run["finished"] > start]
        segments = []
        for (left, event), (right, _) in zip(points, points[1:]):
            cuts = sorted({left, right, *(cut for a, b, _ in archives for cut in (a, b) if left < cut < right)})
            for a, b in zip(cuts, cuts[1:]):
                run = next((entry for low, high, entry in archives if low <= a < high), None)
                if run is not None and event["phase"] != "stalled":
                    phase = {"phase": "running", "agent": run["agent"], "run_id": run["run_id"], "reason": None}
                else:
                    phase = {key: event[key] for key in ("phase", "agent", "run_id", "reason")}
                previous = segments[-1] if segments else None
                if previous and all(previous[key] == value for key, value in phase.items()):
                    previous["end"] = b
                else:
                    segments.append(phase | {"start": a, "end": b})
        return segments

    def workdir(self, agent):
        if path := self.agent_config.get("workspaces", {}).get(agent):
            return local_path(self.config_path.parent, path)
        return self.project_dir / "agents" / agent / "AgentInfer-nvidia-vanilla"

    def snapshot(self, hours):
        sample = self.last_sample or {"gpus": [], "queue": {"state": "CONNECTING", "jobs": []},
                                      "experiments": [], "notes": {}, "assigned_gpu_uuids": []}
        phase, active, reason = current_phase(sample) if not self.error else ("offline", {}, "runner_unavailable")
        now = time.time()
        start = now - hours * 3600
        sessions = self.db.execute("SELECT * FROM sessions ORDER BY started DESC LIMIT 160").fetchall()
        leader = sample["queue"].get("leader") or self.team.get("leader_agent")
        cutoff = self.control.get("campaign_started_at")
        if cutoff is not None:
            experiments = [run for run in sample["experiments"] if run["status"] in {"queued", "running"}
                           or (run["started"] or run["finished"] or 0) >= cutoff]
            sample = sample | {"experiments": experiments}
            sessions = [row for row in sessions if row["started"] >= cutoff]
        agent_names = dict.fromkeys([*self.agent_ids, *(run["agent"] for run in sample["experiments"]),
                                     *([] if cutoff is not None else sample["notes"])])
        agents = []
        for agent in agent_names:
            history = [dict(row) for row in sessions if row["agent"] == agent]
            jobs = [run for run in sample["experiments"] if run["agent"] == agent]
            agents.append({"id": agent, "leader": agent == leader, "configured": agent in self.agent_ids,
                           "workspace_ready": self.workdir(agent).is_dir() if agent in self.agent_ids else False,
                           "codex": self.agent_profiles.get(agent),
                           "active": agent in self.running, "sessions": history[:12], "experiments": jobs,
                           "note": sample["notes"].get(agent)})
        return sample | {"now": now, "window_start": start, "segments": self.timeline(start, now, sample),
                         "phase": phase, "active_run": active or None, "phase_reason": reason,
                         "connection_error": self.error, "ssh_error": self.error,
                         "poll_seconds": self.poll, "resource_name": self.control.get("resource_name", "执行端"),
                         "expected_gpus": self.control.get("expected_gpus"), "agents": agents,
                         "codex": {"profiles": self.codex_profiles,
                                   "available": any(profile["available"] for profile in self.codex_profiles)}}

    async def start_agent(self, agent, task, goal=None, resume_thread=None):
        if agent not in self.agent_ids:
            raise HTTPException(404, "未配置该 agent")
        if agent in self.running:
            raise HTTPException(409, "该 agent 已有会话在运行")
        profile = self.agent_profiles[agent]
        if not profile["available"]:
            raise HTTPException(409, "Codex 或模型 profile 未就绪")
        workdir = self.workdir(agent)
        if not workdir.is_dir():
            raise HTTPException(409, "该 agent 的工作区不存在")
        if resume_thread and not self.db.execute("SELECT 1 FROM sessions WHERE agent=? AND thread_id=? LIMIT 1",
                                                (agent, str(resume_thread))).fetchone():
            raise HTTPException(404, "该 agent 没有这个会话")
        writable_roots = []
        if chat_room := self.agent_config.get("chat_room"):
            writable_roots.append(str((self.project_dir / chat_room).resolve()))
        self.messages.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        writable_roots.append(str(self.messages.directory.resolve()))
        identifier = uuid.uuid4().hex
        if (self.project_dir / "team.py").is_file():
            command = [sys.executable, str(self.project_dir / "team.py")]
        else:
            command = [sys.executable, "-m", "agentinfer_team.cli"]
        team_command = shlex.join([*command, "--config", str(self.config_path)])
        send_command = shlex.join(command)
        prompt = (f"你是 AgentInfer Team 的 {agent}。当前目录是你的独立工作区。"
                  "构建、benchmark 和验证通过实验队列在执行端运行。"
                  f"请用 {team_command} 提交，并指定你的 agent 名称。"
                  f"私聊用 `{send_command} send <agent> \"消息\"`，多个收件人用逗号分隔。"
                  f"团队说明在 {self.project_dir}。\n\n本轮任务\n{task}")
        command = [sys.executable, "-m", "agentinfer_team.panel.codex_goal", self.codex, profile["profile"],
                   profile["model"], profile["effort"], profile["provider"]]
        prompt = json.dumps({"task": prompt, "goal": goal, "writable_roots": writable_roots,
                             "resume_thread": str(resume_thread) if resume_thread else None,
                             "messages": {"agent": agent, "agents": self.agent_ids,
                                          "directory": str(self.messages.directory.resolve())}}, ensure_ascii=False)
        env = app_server_environment(profile["provider"])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
        self.running[agent] = {"id": identifier, "process": None, "task": None, "stopping": False}
        try:
            process = await asyncio.create_subprocess_exec(*command, cwd=workdir, start_new_session=True,
                                                          env=env,
                                                          stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                          stderr=asyncio.subprocess.STDOUT, limit=2**20)
        except OSError as exc:
            self.running.pop(agent, None)
            raise HTTPException(500, str(exc)) from exc
        with self.db:
            self.db.execute("INSERT INTO sessions (id, agent, task, started, state) VALUES (?, ?, ?, ?, 'running')",
                            (identifier, agent, task, time.time()))
        session = self.running[agent]
        session["process"] = process
        session["task"] = asyncio.create_task(self.track_agent(agent, session, prompt))
        return {"id": identifier}

    async def track_agent(self, agent, session, prompt):
        process = session["process"]
        identifier = session["id"]
        status = "failed"
        try:
            process.stdin.write(prompt.encode())
            await process.stdin.drain()
            process.stdin.close()
            with (self.state_dir / f"{identifier}.jsonl").open("ab") as log:
                async for line in process.stdout:
                    log.write(line)
                    log.flush()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    self.agent_event(identifier, event)
            code = await process.wait()
            status = "stopped" if session["stopping"] else ("completed" if code == 0 else "failed")
        finally:
            if process.returncode is None:
                await terminate(process)
            with self.db:
                self.db.execute("UPDATE sessions SET state=?, finished=? WHERE id=?", (status, time.time(), identifier))
            self.running.pop(agent, None)

    def agent_event(self, identifier, event):
        event_type = event.get("type")
        if event_type == "thread.started":
            with self.db:
                self.db.execute("UPDATE sessions SET thread_id=? WHERE id=?", (event.get("thread_id"), identifier))
        activity = None
        if event_type == "goal.updated":
            activity = f"Goal · {event['goal']['status']}"
        if event_type in {"item.started", "item.completed"}:
            item = event.get("item", {})
            if item.get("type") == "agent_message":
                activity = item.get("text")
            elif item.get("type") == "error":
                activity = item.get("message")
            elif item.get("type") == "command_execution" and event_type == "item.started":
                activity = "执行命令"
            elif item.get("type") == "file_change":
                activity = "修改文件"
        if event_type in {"error", "turn.failed"}:
            activity = event.get("message") or event.get("error", {}).get("message")
        if activity:
            with self.db:
                self.db.execute("UPDATE sessions SET activity=? WHERE id=?", (activity[:1000], identifier))

    async def stop_agent(self, agent):
        session = self.running.get(agent)
        if not session or not session["process"]:
            raise HTTPException(409, "该 agent 没有正在运行的会话")
        session["stopping"] = True
        await terminate(session["process"])
        await session["task"]


async def terminate(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


def current_phase(snapshot):
    queue = snapshot["queue"]
    state = queue["state"]
    if state == "STALLED":
        return "stalled", {}, queue.get("reason")
    if state != "READY":
        return {"UNCONFIGURED": "unconfigured", "UNAVAILABLE": "offline"}.get(state, "unknown"), {}, queue.get("reason")
    active = next((job for job in queue["jobs"] if job["status"] == "running"), None)
    return ("running", active, None) if active else ("idle", {}, None)


def local_request(request):
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(403, "仅接受本机页面发起的操作")
    if request.headers.get("x-control-pane") != "1":
        raise HTTPException(403, "缺少控制面板请求头")


def make_app(config_path, state_dir=None):
    panel = Panel(config_path, state_dir)

    @asynccontextmanager
    async def lifespan(app):
        await panel.open()
        collector = asyncio.create_task(panel.collect())
        try:
            yield
        finally:
            collector.cancel()
            with suppress(asyncio.CancelledError):
                await collector
            await asyncio.gather(*(panel.stop_agent(agent) for agent in list(panel.running)), return_exceptions=True)
            panel.db.close()

    app = FastAPI(title="AgentInfer Control Pane", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=WEB), name="static")
    app.include_router(session_router(panel.state_dir))

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(WEB / "index.html")

    @app.get("/api/state")
    async def state(hours: int = 1):
        if hours not in {1, 6, 24}:
            raise HTTPException(422, "支持 1、6 或 24 小时")
        return panel.snapshot(hours)

    @app.get("/api/messages")
    def messages(request: Request, first: str = "", second: str = "", version: str = ""):
        local_request(request)
        conversations = panel.messages.conversations()
        if not first and not second and conversations:
            _, first, second = conversations[0]
        history = None
        selected_version = ""
        if first or second:
            try:
                path = panel.messages.path(first, second)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
            try:
                with path.open(encoding="utf-8") as handle:
                    selected_version = str(os.fstat(handle.fileno()).st_mtime_ns)
                    if selected_version != version:
                        history = json.load(handle)
            except FileNotFoundError:
                history = []
        return {"conversations": [[a, b] for _, a, b in conversations], "selected": [first, second],
                "version": selected_version, "messages": history}

    @app.post("/api/queue/{run_id}/cancel")
    async def cancel(run_id: uuid.UUID, request: Request):
        local_request(request)
        try:
            await panel.call_runner("cancel", run_id.hex)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(409, str(exc) or "执行端未响应") from exc
        return {"status": "cancelled"}

    @app.post("/api/agents/{agent}/start", status_code=202)
    async def start_agent(agent: str, task: AgentTask, request: Request):
        local_request(request)
        if not task.task.strip():
            raise HTTPException(422, "输入本轮任务")
        return await panel.start_agent(agent, task.task.strip(), task.goal, task.resume_thread)

    @app.post("/api/agents/{agent}/stop")
    async def stop_agent(agent: str, request: Request):
        local_request(request)
        await panel.stop_agent(agent)
        return {"status": "stopped"}

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser()
    legacy_config = ROOT / "config/panel.toml"
    parser.add_argument("--config", type=Path, default=legacy_config if legacy_config.is_file() else default_team_config())
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(make_app(args.config, args.state_dir), host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
