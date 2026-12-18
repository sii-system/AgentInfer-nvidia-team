"""Unified agent harness abstraction for AgentInfer Team.

Every harness backend lives in its own module under ``agentinfer_team.client.harnesses``
and implements three methods:
  - ``resolve_profile(settings)``: parse model/effort/availability from client.toml.
  - ``environment(profile, request)``: build subprocess environment variables.
  - ``run(profile, request)``: drive the agent process and emit standard JSONL events on stdout.

Add a new harness (e.g. Claude Code, Gemini CLI, OpenCode) by creating a new module in this
package, subclassing ``Harness``, decorating with ``@register_harness``, and importing it below.
"""

from abc import ABC, abstractmethod
import json
import os
from pathlib import Path
import sys


HARNESSES: dict[str, "Harness"] = {}


def emit(event_type: str, **fields) -> None:
    """Emit one standard Panel JSONL event line on stdout."""
    print(json.dumps({"type": event_type, **fields}, ensure_ascii=False), flush=True)


def register_harness(cls):
    instance = cls()
    HARNESSES[instance.name] = instance
    return cls


def get_harness(name: str) -> "Harness":
    key = (name or "codex").strip().lower()
    if key not in HARNESSES:
        available = ", ".join(sorted(HARNESSES))
        raise ValueError(f"Unsupported harness {name!r}; available: {available}")
    return HARNESSES[key]


def resolve_harness_profile(settings: dict) -> dict:
    harness = get_harness(settings.get("harness", "codex"))
    profile = harness.resolve_profile(settings)
    profile.setdefault("harness", harness.name)
    profile.setdefault("label", harness.label)
    profile.setdefault("service_tier", "default")
    return profile


def harness_launch(profile: dict, *, root: Path) -> tuple[list[str], dict[str, str]]:
    """Build subprocess command and base environment for ``Panel.start_agent``."""
    harness = get_harness(profile.get("harness", "codex"))
    command = [
        sys.executable, "-m", "agentinfer_team.client.harnesses",
        harness.name, json.dumps(profile, ensure_ascii=False),
    ]
    env = harness.environment(profile, {})
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(root), env.get("PYTHONPATH"))))
    return command, env


def mailbox_env(request: dict) -> dict[str, str]:
    mailbox = request.get("messages")
    if not mailbox:
        return {}
    return {
        "AGENTINFER_AGENT_ID": mailbox["agent"],
        "AGENTINFER_MESSAGES_DIR": mailbox["directory"],
        "AGENTINFER_AGENT_IDS": json.dumps(mailbox["agents"]),
    }


class Harness(ABC):
    name: str
    label: str

    @abstractmethod
    def resolve_profile(self, settings: dict) -> dict:
        """Resolve agent profile metadata and binary/model availability."""

    def environment(self, profile: dict, request: dict) -> dict[str, str]:
        env = os.environ.copy()
        env.update(mailbox_env(request))
        return env

    @abstractmethod
    def run(self, profile: dict, request: dict) -> int:
        """Run one agent session until completion or termination and return exit code."""


# Register built-in harness backends.
from . import agy as _agy  # noqa: E402, F401
from . import codex as _codex  # noqa: E402, F401

__all__ = [
    "HARNESSES",
    "Harness",
    "emit",
    "get_harness",
    "harness_launch",
    "mailbox_env",
    "register_harness",
    "resolve_harness_profile",
]
