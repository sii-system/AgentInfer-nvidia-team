"""Live per-agent LLM token usage and output speed metrics for AgentInfer Panel.

Reads active/latest sessions from the Panel's ``control.db`` and incrementally parses
Codex rollout JSONL logs under ``~/.codex/sessions`` (falling back to Panel session
JSONL logs for non-Codex harnesses). Works both mounted inside ``panel/app.py`` and
as a standalone read-only CORS sidecar (same pattern as ``panel/sessions.py``) so
the UI can be upgraded without restarting a running Panel or active agents.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware


def _parse_iso(ts: str | None) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


class RolloutTracker:
    """Incrementally parses Codex rollout JSONL files by byte offset."""

    def __init__(self, codex_home: Path | None = None):
        self.codex_home = codex_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        self._lock = threading.Lock()
        self._paths: dict[str, Path] = {}
        self._states: dict[str, dict] = {}
        self._last_scan = 0.0

    def _find_rollout(self, thread_id: str) -> Path | None:
        cached = self._paths.get(thread_id)
        if cached is not None and cached.is_file():
            return cached
        sessions_dir = self.codex_home / "sessions"
        if not sessions_dir.is_dir():
            return None
        # Check today's directory first for O(1) lookup, then fall back to rglob.
        now = time.localtime()
        today_dir = sessions_dir / f"{now.tm_year:04d}" / f"{now.tm_mon:02d}" / f"{now.tm_mday:02d}"
        if today_dir.is_dir():
            for path in today_dir.glob(f"*{thread_id}.jsonl"):
                self._paths[thread_id] = path
                return path
        if time.monotonic() - self._last_scan > 3.0:
            self._last_scan = time.monotonic()
            for path in sessions_dir.rglob(f"*{thread_id}.jsonl"):
                self._paths[thread_id] = path
                return path
        return None

    def _empty_state(self, path: Path) -> dict:
        return {
            "path": str(path),
            "offset": 0,
            "inode": None,
            "calls": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
            "total_tokens": 0,
            "context_tokens": 0,
            "context_window": None,
            "last_input_ts": None,
            "last_usage_ts": None,
            "first_ts": None,
            "llm_time_s": 0.0,
            "llm_out_tokens": 0,
            "recent_calls": [],  # list of (out_tokens, dt_s)
        }

    def read_thread(self, thread_id: str) -> dict | None:
        if not thread_id:
            return None
        with self._lock:
            path = self._find_rollout(thread_id)
            if path is None:
                return None
            try:
                stat = path.stat()
            except OSError:
                return None
            state = self._states.get(thread_id)
            if state is None or state["inode"] != stat.st_ino or stat.st_size < state["offset"]:
                state = self._empty_state(path)
                state["inode"] = stat.st_ino
                self._states[thread_id] = state

            if stat.st_size > state["offset"]:
                with path.open("rb") as handle:
                    handle.seek(state["offset"])
                    while True:
                        line = handle.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        state["offset"] += len(line)
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        self._consume(state, ev)

            return self._summarize(state)

    def _consume(self, state: dict, ev: dict) -> None:
        ts = _parse_iso(ev.get("timestamp"))
        if ts is not None and state["first_ts"] is None:
            state["first_ts"] = ts
        ev_type = ev.get("type")
        payload = ev.get("payload") or {}
        if not isinstance(payload, dict):
            return
        ptype = payload.get("type")

        # Mark timestamps right before a new LLM call starts (user turn or tool result delivered).
        if ev_type == "response_item" and ptype in {"function_call_output", "custom_tool_call_output", "message"}:
            if ptype != "message" or payload.get("role") == "user":
                if ts is not None:
                    state["last_input_ts"] = ts
        elif ev_type == "event_msg" and ptype in {"task_started", "user_message"}:
            if ts is not None:
                state["last_input_ts"] = ts

        if ev_type == "event_msg" and ptype == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                if info.get("model_context_window"):
                    state["context_window"] = int(info["model_context_window"])
                lu = info.get("last_token_usage") or {}
                if isinstance(lu, dict) and lu.get("input_tokens"):
                    state["context_tokens"] = int(lu["input_tokens"])
                tu = info.get("total_token_usage") or {}
                if isinstance(tu, dict) and tu.get("total_tokens"):
                    self._apply_totals(state, tu)

        elif ev_type == "token_usage_record":
            usage = payload.get("usage") or {}
            totals = payload.get("thread_token_usage") or payload.get("turn_token_usage") or {}
            if isinstance(totals, dict) and totals.get("total_tokens"):
                self._apply_totals(state, totals)
            if isinstance(usage, dict):
                state["calls"] += 1
                if usage.get("input_tokens"):
                    state["context_tokens"] = int(usage["input_tokens"])
                out_toks = int(usage.get("output_tokens") or 0) + int(usage.get("reasoning_output_tokens") or 0)
                # Prefer explicit output_tokens when reasoning is already included (Codex sets reasoning_output_tokens=0 for DeepSeek).
                if usage.get("output_tokens") is not None and not usage.get("reasoning_output_tokens"):
                    out_toks = int(usage["output_tokens"])
                start_ts = state["last_input_ts"] or state["last_usage_ts"]
                if ts is not None and start_ts is not None and out_toks > 0:
                    dt = ts - start_ts
                    if 0.05 <= dt <= 600.0:
                        state["llm_time_s"] += dt
                        state["llm_out_tokens"] += out_toks
                        recent = state["recent_calls"]
                        recent.append((out_toks, dt))
                        if len(recent) > 5:
                            del recent[:-5]
                if ts is not None:
                    state["last_usage_ts"] = ts
                    state["last_input_ts"] = None

    @staticmethod
    def _apply_totals(state: dict, totals: dict) -> None:
        state["input_tokens"] = max(state["input_tokens"], int(totals.get("input_tokens") or 0))
        state["cached_input_tokens"] = max(state["cached_input_tokens"], int(totals.get("cached_input_tokens") or 0))
        state["cache_write_input_tokens"] = max(
            state["cache_write_input_tokens"], int(totals.get("cache_write_input_tokens") or 0)
        )
        state["output_tokens"] = max(state["output_tokens"], int(totals.get("output_tokens") or 0))
        state["reasoning_output_tokens"] = max(
            state["reasoning_output_tokens"], int(totals.get("reasoning_output_tokens") or 0)
        )
        state["total_tokens"] = max(state["total_tokens"], int(totals.get("total_tokens") or 0))

    @staticmethod
    def _summarize(state: dict) -> dict:
        inp = state["input_tokens"]
        cached = state["cached_input_tokens"]
        cache_write = state["cache_write_input_tokens"]
        uncached = max(0, inp - cached - cache_write)
        hit_rate = (cached / inp * 100.0) if inp > 0 else None
        avg_tps = (state["llm_out_tokens"] / state["llm_time_s"]) if state["llm_time_s"] > 0 else None
        recent = state["recent_calls"]
        recent_tps = None
        last_tps = None
        if recent:
            r_tok = sum(x[0] for x in recent)
            r_dt = sum(x[1] for x in recent)
            recent_tps = (r_tok / r_dt) if r_dt > 0 else None
            last_tps = (recent[-1][0] / recent[-1][1]) if recent[-1][1] > 0 else None
        ctx_win = state["context_window"]
        ctx_tok = state["context_tokens"]
        ctx_pct = (ctx_tok / ctx_win * 100.0) if (ctx_win and ctx_win > 0 and ctx_tok > 0) else None
        return {
            "source": "codex_rollout",
            "calls": state["calls"],
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": cache_write,
            "uncached_input_tokens": uncached,
            "cache_hit_rate_pct": round(hit_rate, 2) if hit_rate is not None else None,
            "output_tokens": state["output_tokens"],
            "reasoning_output_tokens": state["reasoning_output_tokens"],
            "total_tokens": state["total_tokens"],
            "context_tokens": ctx_tok,
            "context_window": ctx_win,
            "context_pct": round(ctx_pct, 1) if ctx_pct is not None else None,
            "avg_output_tok_s": round(avg_tps, 1) if avg_tps is not None else None,
            "recent_output_tok_s": round(recent_tps, 1) if recent_tps is not None else None,
            "last_output_tok_s": round(last_tps, 1) if last_tps is not None else None,
            "llm_time_s": round(state["llm_time_s"], 1),
            "llm_out_tokens": state["llm_out_tokens"],
            "updated_at": state["last_usage_ts"],
        }


def _read_goal_fallback(state_dir: Path, session_id: str) -> dict | None:
    path = state_dir / f"{session_id}.jsonl"
    if not path.is_file():
        return None
    last_goal = None
    try:
        # Read tail 64 KiB for fast fallback
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 65536))
            chunk = handle.read().decode("utf-8", errors="replace")
        for line in chunk.splitlines():
            if '"goal.updated"' in line:
                try:
                    ev = json.loads(line)
                    if ev.get("type") == "goal.updated" and isinstance(ev.get("goal"), dict):
                        last_goal = ev["goal"]
                except ValueError:
                    continue
    except OSError:
        return None
    if not last_goal:
        return None
    tokens_used = int(last_goal.get("tokensUsed") or 0)
    time_used = float(last_goal.get("timeUsedSeconds") or 0)
    return {
        "source": "goal_summary",
        "calls": None,
        "input_tokens": None,
        "cached_input_tokens": None,
        "cache_write_input_tokens": None,
        "uncached_input_tokens": None,
        "cache_hit_rate_pct": None,
        "output_tokens": None,
        "reasoning_output_tokens": None,
        "total_tokens": tokens_used,
        "context_tokens": None,
        "context_window": None,
        "context_pct": None,
        "avg_output_tok_s": None,
        "recent_output_tok_s": None,
        "last_output_tok_s": None,
        "llm_time_s": round(time_used, 1),
        "llm_out_tokens": 0,
        "updated_at": last_goal.get("updatedAt"),
    }


def collect_agents_usage(state_dir: Path, tracker: RolloutTracker, agent_ids: list[str] | None = None) -> dict:
    db_path = state_dir / "control.db"
    sessions_by_agent: dict[str, dict] = {}
    if db_path.is_file():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, agent, started, finished, state, thread_id "
                "FROM sessions ORDER BY started DESC"
            ).fetchall()
            for row in rows:
                ag = row["agent"]
                prev = sessions_by_agent.get(ag)
                if prev is None or (row["state"] == "running" and prev["state"] != "running"):
                    sessions_by_agent[ag] = dict(row)
        finally:
            conn.close()

    ordered_ids = list(agent_ids) if agent_ids else sorted(sessions_by_agent.keys())
    for ag in sorted(sessions_by_agent.keys()):
        if ag not in ordered_ids:
            ordered_ids.append(ag)

    agents_out = []
    tot_inp = tot_cached = tot_cwrite = tot_uncached = tot_out = tot_reason = tot_all = tot_calls = 0
    tot_llm_out = 0
    tot_llm_time = 0.0
    sum_recent_tps = 0.0
    recent_active_count = 0

    for ag in ordered_ids:
        sess = sessions_by_agent.get(ag)
        metrics = None
        if sess:
            if sess.get("thread_id"):
                metrics = tracker.read_thread(sess["thread_id"])
            if metrics is None:
                metrics = _read_goal_fallback(state_dir, sess["id"])
        item = {
            "id": ag,
            "session_id": sess["id"] if sess else None,
            "thread_id": sess.get("thread_id") if sess else None,
            "state": sess["state"] if sess else "idle",
            "started": sess["started"] if sess else None,
            "metrics": metrics,
        }
        agents_out.append(item)
        if metrics and metrics["source"] == "codex_rollout":
            tot_inp += metrics["input_tokens"] or 0
            tot_cached += metrics["cached_input_tokens"] or 0
            tot_cwrite += metrics["cache_write_input_tokens"] or 0
            tot_uncached += metrics["uncached_input_tokens"] or 0
            tot_out += metrics["output_tokens"] or 0
            tot_reason += metrics["reasoning_output_tokens"] or 0
            tot_all += metrics["total_tokens"] or 0
            tot_calls += metrics["calls"] or 0
            tot_llm_out += metrics["llm_out_tokens"] or 0
            tot_llm_time += metrics["llm_time_s"] or 0.0
            if sess and sess["state"] == "running" and metrics.get("recent_output_tok_s"):
                sum_recent_tps += metrics["recent_output_tok_s"]
                recent_active_count += 1

    totals = {
        "calls": tot_calls,
        "input_tokens": tot_inp,
        "cached_input_tokens": tot_cached,
        "cache_write_input_tokens": tot_cwrite,
        "uncached_input_tokens": tot_uncached,
        "cache_hit_rate_pct": round(tot_cached / tot_inp * 100.0, 2) if tot_inp > 0 else None,
        "output_tokens": tot_out,
        "reasoning_output_tokens": tot_reason,
        "total_tokens": tot_all,
        "avg_output_tok_s": round(tot_llm_out / tot_llm_time, 1) if tot_llm_time > 0 else None,
        "aggregate_recent_output_tok_s": round(sum_recent_tps, 1) if recent_active_count > 0 else None,
        "active_agents": recent_active_count,
    }
    return {"sampled_at": time.time(), "totals": totals, "agents": agents_out}


def usage_router(state_dir: Path, agent_ids: list[str] | None = None) -> APIRouter:
    router = APIRouter()
    tracker = RolloutTracker()

    @router.get("/api/agents/usage")
    def agents_usage():
        return collect_agents_usage(state_dir, tracker, agent_ids)

    return router


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Standalone read-only AgentInfer token usage sidecar")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--agents", default="", help="Comma-separated ordered agent ids")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--panel-port", type=int, default=8765)
    args = parser.parse_args()
    agent_ids = [item.strip() for item in args.agents.split(",") if item.strip()] or None

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://{host}:{args.panel_port}" for host in ("127.0.0.1", "localhost")],
        allow_methods=["GET"],
    )
    app.include_router(usage_router(args.state_dir, agent_ids))
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
