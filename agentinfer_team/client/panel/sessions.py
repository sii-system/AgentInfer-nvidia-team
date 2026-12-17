import argparse
import json
import os
from pathlib import Path
import re
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware


PAGE_BYTES = 192 * 1024
MAX_RECORD = 2 * 1024 * 1024
SECRET = re.compile(r'(?i)(\bbearer\s+|\b(?:api[-_]?key|access_token|password|secret)\s*[:=]\s*["\']?)([^\s"\',;]+)')


def display_text(value, limit=12000):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    value = SECRET.sub(r"\1[已隐藏]", value)
    return value if len(value) <= limit else value[:limit] + "\n… 后续内容已截断"


def visible_event(event, offset):
    event_type = event.get("type")
    if event_type == "goal.updated":
        goal = event.get("goal") or {}
        return {"key": f"goal-{goal.get('status')}", "offset": offset, "kind": "goal",
                "text": display_text(f"{goal.get('status', '')} · {goal.get('objective', '')}")}
    if event_type in {"error", "turn.failed"}:
        failure = event.get("error")
        message = event.get("message") or (failure.get("message") if isinstance(failure, dict) else failure)
        return {"key": f"event-{offset}", "offset": offset, "kind": "error", "text": display_text(message)}
    if event_type not in {"item.started", "item.updated", "item.completed"}:
        return None
    item = event.get("item") or {}
    kind = item.get("type")
    entry = {"key": str(item.get("id") or f"event-{offset}"), "offset": offset, "kind": kind,
             "state": item.get("status") or ("completed" if event_type == "item.completed" else "in_progress")}
    if kind in {"agent_message", "error"}:
        entry["text"] = display_text(item.get("text") or item.get("message"), 24000)
    elif kind == "command_execution":
        entry.update(title="执行命令", command=display_text(item.get("command"), 5000),
                     output=display_text(item.get("aggregated_output")), exit_code=item.get("exit_code"))
    elif kind == "file_change":
        entry.update(title="修改文件", output="\n".join(
            f"{change.get('kind', '')} {display_text(change.get('path'), 500)}".strip()
            for change in item.get("changes", [])[:80]))
    elif kind in {"mcp_tool_call", "tool_call", "collab_tool_call"}:
        tool = item.get("tool") or item.get("tool_name") or item.get("name")
        title = " · ".join(display_text(part, 100) for part in (item.get("server"), tool) if part)
        result = item.get("result")
        if isinstance(result, dict) and "content" in result:
            result = [block.get("text") for block in result["content"]
                      if isinstance(block, dict) and block.get("type") == "text"]
        entry.update(title=title or "调用工具", command=display_text(item.get("arguments"), 5000),
                     output=display_text(item.get("error") or result or item.get("output")))
    elif kind == "web_search":
        entry.update(title="网页搜索", command=display_text(item.get("query"), 5000))
    elif kind == "todo_list":
        entry.update(title="任务清单", output="\n".join(
            f"{'✓' if task.get('completed') else '○'} {display_text(task.get('text'), 600)}"
            for task in item.get("items", [])[:40]))
    else:
        return None
    return entry


def line_start(log, position):
    left = max(0, position - MAX_RECORD)
    log.seek(left)
    newline = log.read(position - left).rfind(b"\n")
    return left + newline + 1 if newline >= 0 else 0


def read_event_page(path, after, before):
    with path.open("rb") as log:
        size = os.fstat(log.fileno()).st_size
        end = min(before, size) if before is not None else size
        start = min(after, end) if after is not None else line_start(log, max(0, end - PAGE_BYTES))
        end = min(end, start + PAGE_BYTES + MAX_RECORD)
        log.seek(start)
        events = []
        cursor = start
        while cursor < end:
            line = log.readline(MAX_RECORD + 1)
            if not line.endswith(b"\n"):
                break
            offset = cursor
            cursor += len(line)
            try:
                entry = visible_event(json.loads(line), offset)
            except (AttributeError, TypeError, ValueError):
                continue
            if entry:
                events.append(entry)
    return {"start": start, "next": cursor, "more": cursor < end and cursor < size, "events": events}


def session_router(state_dir):
    router = APIRouter()

    @router.get("/api/sessions/{session_id}/events")
    def events(session_id: UUID, after: int | None = Query(None, ge=0), before: int | None = Query(None, ge=0)):
        if after is not None and before is not None:
            raise HTTPException(422, "after 和 before 需分别使用")
        path = state_dir / f"{session_id.hex}.jsonl"
        try:
            return read_event_page(path, after, before)
        except FileNotFoundError:
            return {"start": 0, "next": 0, "more": False, "events": []}

    return router


def main():
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--panel-port", type=int, default=8765)
    args = parser.parse_args()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.add_middleware(CORSMiddleware, allow_origins=[f"http://{name}:{args.panel_port}" for name in ("127.0.0.1", "localhost")],
                       allow_methods=["GET"])
    app.include_router(session_router(args.state_dir))
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
