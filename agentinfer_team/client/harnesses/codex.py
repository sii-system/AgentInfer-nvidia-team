"""Codex app-server harness backend."""

from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
import tomllib
from urllib.request import getproxies
import uuid

from ..messages import Messages
from . import Harness, emit, mailbox_env, register_harness


ITEM_TYPES = {
    "agentMessage": "agent_message", "commandExecution": "command_execution", "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call", "dynamicToolCall": "tool_call", "webSearch": "web_search",
    "plan": "agent_message",
}


def app_server_environment(provider):
    env = os.environ.copy()
    if provider == "openai":
        proxies = getproxies()
        for scheme in ("http", "https"):
            key = f"{scheme}_proxy"
            if key not in env and key.upper() not in env and scheme in proxies:
                env[key.upper()] = proxies[scheme]
        if "no_proxy" not in env and "NO_PROXY" not in env:
            env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    return env


class AppServer:
    def __init__(self, process, delivery=None):
        self.process = process
        self.lines = queue.Queue()
        self.sequence = 0
        self.turn_active = False
        self.turn_id = None
        self.turn_completed = False
        self.goal = None
        self.turn_error = None
        self.delivery = delivery
        threading.Thread(target=self.read_lines, daemon=True).start()

    def read_lines(self):
        try:
            for line in self.process.stdout:
                self.lines.put(json.loads(line))
        finally:
            self.lines.put(None)

    def write(self, data):
        self.process.stdin.write(json.dumps(data, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def next_message(self, timeout=None):
        message = self.lines.get(timeout=timeout)
        if message is None:
            raise RuntimeError(f"Codex app-server disconnected (exit {self.process.poll()})")
        self.notification(message)
        return message

    def call(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        self.write({"id": identifier, "method": method, "params": params})
        while True:
            reply = self.next_message(timeout=60)
            if reply.get("id") == identifier and "method" not in reply:
                if "error" in reply:
                    raise RpcError(f"{method}: {reply['error'].get('message', reply['error'])}")
                return reply["result"]

    def notification(self, message):
        method = message.get("method")
        if method and "id" in message:
            self.write({"id": message["id"], "error": {"code": -32000, "message": "Requires interactive client"}})
            return
        params = message.get("params") or {}
        if method == "turn/started":
            self.turn_active = True
            self.turn_id = (params.get("turn") or {}).get("id")
            self.turn_completed = False
            self.turn_error = None
            emit("turn.started")
        elif method == "turn/completed":
            self.turn_active = False
            self.turn_id = None
            self.turn_completed = True
            turn = params.get("turn", {})
            error = turn.get("error")
            self.turn_error = error or turn.get("status") == "failed"
            if self.delivery:
                self.delivery.record(self.delivery.complete_turn, turn.get("id"))
            emit("turn.failed" if error else "turn.completed", error=error)
        elif method == "thread/goal/updated":
            self.report_goal(params["goal"])
        elif method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            if self.delivery and item.get("type") == "userMessage":
                self.delivery.record(self.delivery.confirm, item.get("clientId"))
            kind = ITEM_TYPES.get(item.get("type"))
            if kind:
                status = item.get("status")
                changes = [{**entry, "kind": entry["kind"].get("type") if isinstance(entry.get("kind"), dict)
                            else entry.get("kind")} for entry in item.get("changes", [])]
                emit(method.replace("/", "."), item={
                    "id": item.get("id"), "type": kind, "text": item.get("text"), "command": item.get("command"),
                    "status": "in_progress" if status == "inProgress" else status,
                    "aggregated_output": item.get("aggregatedOutput"), "exit_code": item.get("exitCode"),
                    "changes": changes, "server": item.get("server"), "tool": item.get("tool"),
                    "arguments": item.get("arguments"), "result": item.get("result"), "query": item.get("query"),
                })
        elif method == "error":
            emit("error", message=params.get("error", {}).get("message", "Codex app-server error"))

    def report_goal(self, goal):
        if self.goal != goal:
            self.goal = goal
            emit("goal.updated", goal=goal)


class RpcError(RuntimeError):
    pass


class MailDelivery:
    def __init__(self, agent, messages):
        self.agent = agent
        self.messages = messages
        self.thread = None
        self.error = None

    def pending(self):
        return self.messages.received(self.agent, "pending")

    def wait_to_retry(self, messages):
        self.messages.update(messages, status="queued", delivery_id=None, thread_id=None, turn_id=None)

    def confirm(self, client_id):
        if client_id and client_id.startswith("team-message-"):
            pending = [item for item in self.pending() if item.get("delivery_id") == client_id]
            self.messages.update(pending, status="delivered", delivered_at=time.time())

    def complete_turn(self, turn_id):
        if turn_id:
            self.wait_to_retry([item for item in self.pending()
                                if item.get("thread_id") == self.thread and item.get("turn_id") == turn_id])

    def recover(self, client):
        pending = self.pending()
        for thread in {item["thread_id"] for item in pending}:
            try:
                history = client.call("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
            except RpcError as exc:
                self.report_error(exc)
                continue
            seen = {item.get("clientId") for turn in history["turns"] for item in turn["items"]
                    if item["type"] == "userMessage"}
            accepted = [item for item in pending if item["thread_id"] == thread and item["delivery_id"] in seen]
            unresolved = [item for item in pending if item["thread_id"] == thread and item["delivery_id"] not in seen]
            self.messages.update(accepted, status="delivered", delivered_at=time.time())
            self.wait_to_retry(unresolved)

    def report_error(self, exc):
        if str(exc) != self.error:
            self.error = str(exc)
            emit("message.delivery_error", message=self.error)

    def record(self, operation, *args):
        try:
            return operation(*args)
        except (OSError, ValueError) as exc:
            self.report_error(exc)

    def submit(self, client, method, params, prefix=""):
        rows = self.record(self.messages.received, self.agent, "queued") or []
        rows = rows[:8]
        if method == "turn/steer" and not rows and not prefix:
            return
        if not rows:
            return client.call(method, params | {"input": [{"type": "text", "text": prefix}]})
        client_id = "team-message-" + uuid.uuid4().hex
        turn_id = params.get("expectedTurnId")
        try:
            rows = self.messages.update(rows, status="pending", thread_id=self.thread,
                                        turn_id=turn_id, delivery_id=client_id)
        except (OSError, ValueError) as exc:
            self.report_error(exc)
            self.record(self.finish_submission, client_id, None)
            rows = []
        if not rows:
            if prefix:
                return client.call(method, params | {"input": [{"type": "text", "text": prefix}]})
            return
        blocks = [prefix] if prefix else []
        blocks.extend(f"【Agent 私聊 · 来自 {row['from']}】\n{row['text']}" for row in rows)
        params = params | {"input": [{"type": "text", "text": "\n\n".join(blocks)}]}
        try:
            result = client.call(method, params | {"clientUserMessageId": client_id})
        except RpcError as exc:
            self.record(self.finish_submission, client_id, None)
            if method != "turn/steer" or prefix:
                raise
            self.report_error(exc)
            return
        self.error = None
        if method == "turn/start":
            self.record(self.finish_submission, client_id, result["turn"]["id"])
            if client.turn_completed:
                self.record(self.complete_turn, result["turn"]["id"])
        return result

    def finish_submission(self, client_id, turn_id):
        pending = [item for item in self.pending() if item["delivery_id"] == client_id]
        if turn_id:
            self.messages.update(pending, turn_id=turn_id)
        else:
            self.wait_to_retry(pending)


def run_session(codex, profile, model, effort, provider, request):
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    profile_path = codex_home / ("config.toml" if profile == "default" else f"{profile}.config.toml")
    with profile_path.open("rb") as handle:
        settings = tomllib.load(handle)
    overrides = {"model": model, "model_provider": provider, "model_reasoning_effort": effort,
                 "service_tier": "default", "sandbox_workspace_write.network_access": True}
    delivery = None
    if mailbox := request.get("messages"):
        delivery = MailDelivery(mailbox["agent"], Messages(mailbox["directory"], mailbox["agents"]))
        for name, value in {
            "AGENTINFER_AGENT_ID": mailbox["agent"],
            "AGENTINFER_MESSAGES_DIR": mailbox["directory"],
            "AGENTINFER_AGENT_IDS": json.dumps(mailbox["agents"]),
        }.items():
            overrides[f"shell_environment_policy.set.{name}"] = value
    if writable_roots := request.get("writable_roots"):
        overrides["sandbox_workspace_write.writable_roots"] = writable_roots
    if settings.get("model_catalog_json"):
        overrides["model_catalog_json"] = settings["model_catalog_json"]
    for key in ("default_subagent_model", "default_subagent_reasoning_effort"):
        if value := settings.get("agents", {}).get(key):
            overrides[f"agents.{key}"] = value
    command = [codex, "app-server"]
    for key, value in overrides.items():
        command.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
                          env=app_server_environment(provider)) as process:
        try:
            client = AppServer(process, delivery)
            client.call("initialize", {"clientInfo": {"name": "agentinfer-team", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
            client.write({"method": "initialized", "params": {}})
            identity = {"cwd": str(Path.cwd()), "model": model, "modelProvider": provider,
                        "approvalPolicy": "never", "sandbox": "workspace-write", "serviceTier": "default"}
            existing = request.get("resume_thread")
            if existing:
                reply = client.call("thread/resume", identity | {"threadId": existing, "excludeTurns": True})
            else:
                reply = client.call("thread/start", identity)
            thread = reply["thread"]["id"]
            if delivery:
                delivery.thread = thread
                delivery.record(delivery.recover, client)
            emit("thread.started", thread_id=thread, model=reply.get("model"),
                 provider=reply.get("modelProvider"), service_tier=reply.get("serviceTier"),
                 effort=reply.get("reasoningEffort"))
            goal = client.call("thread/goal/get", {"threadId": thread})["goal"] if existing else None
            preserve_active_goal = goal is not None and goal["status"] == "active"
            has_goal = goal is not None or request.get("goal") is not None
            if preserve_active_goal:
                client.report_goal(goal)
            elif has_goal:
                setup = {"threadId": thread, "status": "paused"}
                if goal is None:
                    setup["objective"] = request["goal"]
                client.call("thread/goal/set", setup)

            def submit(method, params, text=""):
                if delivery:
                    return delivery.submit(client, method, params, text)
                return client.call(method, params | {"input": [{"type": "text", "text": text}]})

            def start_turn(text):
                submit("turn/start", {"threadId": thread, "effort": effort, "serviceTier": "default"}, text)

            if client.turn_id:
                submit("turn/steer", {"threadId": thread, "expectedTurnId": client.turn_id}, request["task"])
            else:
                start_turn(request["task"])
            emit("prompt.accepted", thread_id=thread)
            if has_goal and not preserve_active_goal:
                reply = client.call("thread/goal/set", {"threadId": thread, "status": "active"})
                client.report_goal(reply["goal"])
            terminal = {"complete": 0, "blocked": 2, "paused": 2, "usageLimited": 2, "budgetLimited": 2}
            next_check = 0.0
            continue_at = None
            while True:
                now = time.monotonic()
                if client.turn_active:
                    continue_at = None
                    if delivery and now >= next_check:
                        next_check = now + .4
                        submit("turn/steer", {"threadId": thread, "expectedTurnId": client.turn_id})
                elif client.turn_completed:
                    if not has_goal:
                        return int(bool(client.turn_error))
                    if client.goal["status"] in terminal:
                        return terminal[client.goal["status"]]
                    if continue_at is None:
                        continue_at = now + 18
                    elif now >= continue_at:
                        reply = client.call("thread/goal/get", {"threadId": thread})
                        client.report_goal(reply["goal"])
                        if client.goal["status"] == "active" and not client.turn_active:
                            start_turn("继续当前优化目标，按真实 benchmark 和已有轮次证据推进下一步。")
                        continue
                try:
                    client.next_message(timeout=.4)
                except queue.Empty:
                    continue
        except (RuntimeError, OSError, ValueError, queue.Empty) as error:
            emit("error", message=str(error) or type(error).__name__)
            return 1
        finally:
            with suppress(ProcessLookupError):
                process.terminate()


@register_harness
class CodexHarness(Harness):
    name = "codex"
    label = "Codex"

    def resolve_profile(self, settings: dict) -> dict:
        binary = shutil.which(settings.get("binary", "codex"))
        profile = settings.get("profile", "default")
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        path = codex_home / ("config.toml" if profile == "default" else f"{profile}.config.toml")
        config = {}
        if path.is_file():
            with path.open("rb") as handle:
                config = tomllib.load(handle)
        model = settings.get("model") or config.get("model")
        provider = settings.get("provider") or config.get("model_provider", "openai")
        return {
            "harness": self.name,
            "label": self.label,
            "binary": binary,
            "profile": profile,
            "model": model,
            "provider": provider,
            "effort": settings.get("reasoning_effort", "high"),
            "available": bool(binary and model),
            "service_tier": "default",
        }

    def environment(self, profile: dict, request: dict) -> dict[str, str]:
        env = app_server_environment(profile.get("provider", "openai"))
        env.update(mailbox_env(request))
        return env

    def run(self, profile: dict, request: dict) -> int:
        binary = profile.get("binary") or shutil.which("codex")
        if not binary:
            emit("error", message="codex binary not found in PATH")
            return 1
        return run_session(
            codex=binary,
            profile=profile.get("profile", "default"),
            model=profile["model"],
            effort=profile.get("effort", "high"),
            provider=profile.get("provider", "openai"),
            request=request,
        )
