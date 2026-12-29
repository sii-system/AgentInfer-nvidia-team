"""Read the local optimization snapshots without querying the GPU worker."""

from datetime import datetime
import json
from pathlib import Path
import time
from typing import Literal

from pydantic import BaseModel, Field


# Explicit fields keep prompts, source paths and raw failure logs out of the API.
class Throughput(BaseModel):
    concurrency: int = Field(gt=0)
    output_tps: float = Field(gt=0, allow_inf_nan=False)


class Quality(BaseModel):
    passed: bool
    regular_kl: float = Field(allow_inf_nan=False)
    regular_top1: float = Field(ge=0, le=1)
    high_top1: float = Field(ge=0, le=1)
    kl: float = Field(allow_inf_nan=False)
    nonfinite: int = Field(ge=0)


class Metrics(BaseModel):
    score: float = Field(gt=0, allow_inf_nan=False)
    perf: list[Throughput]
    quality: Quality | None = None


class Baseline(Metrics):
    title: str = "优化进展"
    workload: str = ""


class Evaluation(BaseModel):
    run_id: str
    member: str
    round: int
    time: datetime
    tag: Literal["candidate", "confirmation"]
    decision: str
    # Failed evaluations have no throughput measurements.
    score: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    perf: list[Throughput] = Field(default_factory=list)
    quality: Quality | None = None


class Status(BaseModel):
    phase: str
    round: int
    started: datetime
    ends: datetime
    updated: datetime
    member: str | None = None
    run_id: str | None = None
    tag: str | None = None
    baseline_id: str
    best_run: str
    history: list[Evaluation]


def _controller_alive(path):
    # Snapshot-only integrations may have no POSIX controller lock.
    try:
        import fcntl
        with path.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except (ImportError, FileNotFoundError):
        return None


def _promotions(status):
    """Map confirmation indices to the lower scoring run in each accepted pair."""
    promotions, pending = {}, {}
    if status.best_run == status.baseline_id:
        return promotions
    for index, row in enumerate(status.history):
        key = row.round, row.member
        if row.tag == "candidate":
            pending[key] = index
            continue
        first = pending.pop(key, None)
        if first is None:
            continue
        pair = (first, index)
        if any(status.history[i].decision != "retest" or status.history[i].score is None for i in pair):
            continue
        winner = min(pair, key=lambda i: status.history[i].score)
        promotions[index] = winner
        # The controller writes the confirmation before advancing best_run.
        if status.history[winner].run_id == status.best_run:
            return promotions
    raise ValueError("Missing confirmed mainline")


def progress_snapshot(directory: Path):
    baseline = Baseline(**json.loads((directory / "baseline.json").read_text(encoding="utf-8")))
    status = Status(**json.loads((directory / "status.json").read_text(encoding="utf-8")))
    if status.ends <= status.started:
        raise ValueError("Invalid budget")
    levels = sorted(p.concurrency for p in baseline.perf)
    if not levels or len(set(levels)) != len(levels):
        raise ValueError("Missing or duplicate concurrency")
    for row in status.history:
        if row.score is not None and sorted(p.concurrency for p in row.perf) != levels:
            raise ValueError("Inconsistent workload")

    promotions = _promotions(status)
    result = status.model_dump()
    best = baseline
    for index, winner in promotions.items():
        result["history"][index]["promoted"] = winner
        best = status.history[winner]
    result.update(baseline=baseline, best=best, now=time.time(), alive=_controller_alive(directory / "lock"))
    return result
