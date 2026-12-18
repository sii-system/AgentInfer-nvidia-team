"""Antigravity CLI (``agy``) harness backend."""

from contextlib import suppress
import json
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

from ..messages import Messages
from . import Harness, emit, register_harness


_AGY_FILE_TOOLS = {
    "write_to_file", "write_file", "replace_file_content",
    "multi_replace_file_content", "edit_file", "sed_file",
}


def _format_agy_tool_item(item_id: str, step: dict) -> dict:
    info = step.get("tool_info") or {}
    name = step.get("tool_name") or info.get("name") or "tool"
    params = info.get("parameters") or {}
    output = info.get("output")
    err = info.get("error")
    err_msg = err.get("message") if isinstance(err, dict) else (str(err) if err else None)
    done = step.get("state") == "DONE"
    status = "completed" if done else "in_progress"

    if name == "run_command":
        return {
            "id": item_id,
            "type": "command_execution",
            "command": params.get("CommandLine") or params.get("command") or "",
            "aggregated_output": err_msg or output,
            "exit_code": (1 if err else 0) if done else None,
            "status": status,
        }
    if name in _AGY_FILE_TOOLS:
        path = params.get("Path") or params.get("TargetFile") or params.get("path") or ""
        kind = "edit" if ("replace" in name or "edit" in name or "sed" in name) else "write"
        return {
            "id": item_id,
            "type": "file_change",
            "changes": [{"kind": kind, "path": path}] if path else [],
            "status": status,
        }
    if name == "search_web":
        return {
            "id": item_id,
            "type": "web_search",
            "query": params.get("query") or "",
            "status": status,
        }
    return {
        "id": item_id,
        "type": "tool_call",
        "tool": name,
        "arguments": params,
        "result": output,
        "error": err_msg,
        "status": status,
    }


def _writable_dirs(writable_roots: list[str] | None) -> list[str]:
    dirs = []
    seen = set()
    for raw in writable_roots or ():
        path = Path(raw)
        target = path.parent if (path.is_file() or (not path.is_dir() and path.suffix)) else path
        resolved = str(target.resolve())
        if resolved not in seen:
            seen.add(resolved)
            dirs.append(resolved)
    return dirs


@register_harness
class AgyHarness(Harness):
    name = "agy"
    label = "AGY"

    def resolve_profile(self, settings: dict) -> dict:
        binary = shutil.which(settings.get("binary", "agy"))
        model = settings.get("model") or "gemini-4-neon-high"
        effort = settings.get("reasoning_effort") or settings.get("effort") or ""
        return {
            "harness": self.name,
            "label": self.label,
            "binary": binary,
            "profile": settings.get("profile") or model,
            "model": model,
            "provider": settings.get("provider", "antigravity"),
            "effort": effort or "default",
            "effort_override": bool(effort),
            "mode": settings.get("mode"),
            "agent": settings.get("agent"),
            "available": bool(binary and model),
            "service_tier": "default",
        }

    def run(self, profile: dict, request: dict) -> int:
        binary = profile.get("binary") or shutil.which("agy")
        if not binary:
            emit("error", message="agy binary not found in PATH")
            return 1

        command = [
            binary,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
        ]
        if model := profile.get("model"):
            command.extend(["--model", model])
        if profile.get("effort_override") and profile.get("effort"):
            command.extend(["--effort", profile["effort"]])
        if mode := profile.get("mode"):
            command.extend(["--mode", mode])
        if custom_agent := profile.get("agent"):
            command.extend(["--agent", custom_agent])
        if resume := request.get("resume_thread"):
            command.extend(["--conversation", str(resume)])
        for directory in _writable_dirs(request.get("writable_roots")):
            command.extend(["--add-dir", directory])

        messages = None
        agent_id = None
        if mailbox := request.get("messages"):
            agent_id = mailbox["agent"]
            messages = Messages(mailbox["directory"], mailbox["agents"])

        env = self.environment(profile, request)
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        ) as process:
            lines: queue.Queue = queue.Queue()
            stderr_tail: list[str] = []

            def read_stdout():
                try:
                    for raw in process.stdout:
                        text = raw.strip()
                        if not text:
                            continue
                        try:
                            lines.put(json.loads(text))
                        except ValueError:
                            continue
                finally:
                    lines.put(None)

            def read_stderr():
                for raw in process.stderr:
                    line = raw.strip()
                    if line:
                        stderr_tail.append(line)
                        if len(stderr_tail) > 20:
                            del stderr_tail[:-20]

            threading.Thread(target=read_stdout, daemon=True).start()
            threading.Thread(target=read_stderr, daemon=True).start()

            thread_id = request.get("resume_thread")
            announced = False
            goal_text = request.get("goal")
            turn_index = 0

            def drain_mail() -> list[dict]:
                if not messages or not agent_id:
                    return []
                try:
                    rows = messages.received(agent_id, "queued")[:8]
                    if rows:
                        messages.update(rows, status="delivered", thread_id=thread_id, delivered_at=time.time())
                    return rows
                except (OSError, ValueError) as exc:
                    emit("message.delivery_error", message=str(exc))
                    return []

            def send_turn(prompt_text: str) -> None:
                nonlocal turn_index
                turn_index += 1
                mail = drain_mail()
                blocks = [prompt_text] if prompt_text else []
                blocks.extend(f"【Agent 私聊 · 来自 {row['from']}】\n{row['text']}" for row in mail)
                payload = {"event": "user", "message": {"content": "\n\n".join(blocks)}}
                emit("turn.started")
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                process.stdin.flush()

            try:
                initial_prompt = request["task"]
                if goal_text:
                    emit("goal.updated", goal={"status": "active", "objective": goal_text})
                    initial_prompt = f"持续目标：{goal_text}\n\n{initial_prompt}"
                send_turn(initial_prompt)

                while True:
                    step_texts: dict[int, str] = {}
                    started_steps: set[int] = set()
                    turn_ok = False

                    while True:
                        msg = lines.get()
                        if msg is None:
                            err_text = " | ".join(stderr_tail[-3:]) or f"agy exited with {process.poll()}"
                            emit("error", message=err_text)
                            return 1
                        ev = msg.get("event")
                        if ev == "init":
                            thread_id = msg.get("conversation_id") or thread_id
                            init_info = msg.get("init") or {}
                            if not announced:
                                announced = True
                                emit(
                                    "thread.started",
                                    thread_id=thread_id,
                                    model=init_info.get("model") or profile.get("model"),
                                    provider=profile.get("provider", "antigravity"),
                                    service_tier="default",
                                    effort=profile.get("effort", "default"),
                                )
                                emit("prompt.accepted", thread_id=thread_id)
                        elif ev == "step_update":
                            su = msg.get("step_update") or {}
                            if not announced and su.get("conversation_id"):
                                announced = True
                                thread_id = su["conversation_id"]
                                emit(
                                    "thread.started",
                                    thread_id=thread_id,
                                    model=profile.get("model"),
                                    provider=profile.get("provider", "antigravity"),
                                    service_tier="default",
                                    effort=profile.get("effort", "default"),
                                )
                                emit("prompt.accepted", thread_id=thread_id)
                            idx = su.get("step_index")
                            stype = su.get("step_type")
                            state = su.get("state")
                            item_id = f"agy-{turn_index}-{idx}"
                            if stype == "agent_response":
                                delta = su.get("text_delta") or ""
                                step_texts[idx] = step_texts.get(idx, "") + delta
                                text = step_texts[idx]
                                if text.strip() and idx not in started_steps:
                                    started_steps.add(idx)
                                    emit("item.started", item={"id": item_id, "type": "agent_message", "text": text, "status": "in_progress"})
                                if state == "DONE" and text.strip():
                                    emit("item.completed", item={"id": item_id, "type": "agent_message", "text": text, "status": "completed"})
                            elif stype == "tool":
                                item = _format_agy_tool_item(item_id, su)
                                if state == "DONE":
                                    if idx not in started_steps:
                                        started_steps.add(idx)
                                        emit("item.started", item=item | {"status": "in_progress"})
                                    emit("item.completed", item=item)
                                elif idx not in started_steps:
                                    started_steps.add(idx)
                                    emit("item.started", item=item)
                        elif ev == "result":
                            res = msg.get("result") or {}
                            if not announced and res.get("conversation_id"):
                                announced = True
                                thread_id = res["conversation_id"]
                                emit("thread.started", thread_id=thread_id, model=profile.get("model"),
                                     provider=profile.get("provider", "antigravity"), service_tier="default",
                                     effort=profile.get("effort", "default"))
                                emit("prompt.accepted", thread_id=thread_id)
                            status = (res.get("status") or "").upper()
                            turn_ok = status == "SUCCESS"
                            if turn_ok:
                                emit("turn.completed")
                            else:
                                err_msg = res.get("error") or f"AGY turn finished with status {status or 'UNKNOWN'}"
                                emit("turn.failed", error={"message": err_msg})
                            break

                    if not turn_ok:
                        return 1

                    if messages and agent_id and messages.received(agent_id, "queued"):
                        send_turn("请查收以下队友私聊并继续推进：")
                        continue
                    if not goal_text:
                        return 0

                    deadline = time.monotonic() + 12.0
                    mail_arrived = False
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            return 1
                        if messages and agent_id and messages.received(agent_id, "queued"):
                            mail_arrived = True
                            break
                        time.sleep(0.5)
                    if mail_arrived:
                        send_turn("请查收以下队友私聊并继续当前优化目标：")
                    else:
                        send_turn("继续当前优化目标，按真实 benchmark 和已有轮次证据推进下一步。")
            except (RuntimeError, OSError, ValueError) as exc:
                emit("error", message=str(exc) or type(exc).__name__)
                return 1
            finally:
                with suppress(OSError, ValueError):
                    if process.stdin and not process.stdin.closed:
                        process.stdin.close()
                with suppress(ProcessLookupError):
                    process.terminate()
