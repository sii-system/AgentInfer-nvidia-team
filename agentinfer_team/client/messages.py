from collections import defaultdict
from contextlib import contextmanager
import fcntl
from itertools import combinations
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid


AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


class Messages:
    def __init__(self, directory, agents):
        self.directory = Path(directory)
        self.agents = tuple(sorted(set(agents)))
        if any(not AGENT_ID.fullmatch(agent) for agent in self.agents):
            raise ValueError("invalid agent ID for private messages")
        self.cached = {}

    def path(self, first, second):
        if first == second or first not in self.agents or second not in self.agents:
            raise ValueError("choose two different configured agents")
        names = (agent.replace("--", "%2D%2D") for agent in sorted((first, second)))
        return self.directory / ("--".join(names) + ".json")

    @staticmethod
    def read(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    @staticmethod
    def version(info):
        return f"{info.st_ino:x}-{info.st_mtime_ns:x}-{info.st_ctime_ns:x}"

    @contextmanager
    def edit(self, path):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self.read(path)

    def write(self, path, messages):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as handle:
                temp = Path(handle.name)
                json.dump(messages, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(path)
            self.cached.pop(path, None)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def send(self, sender, recipient, text):
        return next(self.send_many(sender, (recipient,), text))

    def send_many(self, sender, recipients, text):
        text = text.strip()
        if not text or len(text) > 8000:
            raise ValueError("message must contain 1–8000 characters")
        targets = {}
        for recipient in dict.fromkeys(recipients):
            try:
                targets[recipient] = self.path(sender, recipient)
            except ValueError as exc:
                raise ValueError(f"invalid recipient {recipient!r}: {exc}") from exc
        if not targets:
            raise ValueError("at least one recipient is required")
        sent_at = time.time()
        for recipient, path in targets.items():
            message = {"id": uuid.uuid4().hex, "from": sender, "to": recipient, "text": text,
                       "sent_at": sent_at, "status": "queued"}
            try:
                with self.edit(path) as messages:
                    messages.append(message)
                    self.write(path, messages)
            except (OSError, ValueError) as exc:
                raise ValueError(f"could not save message to {recipient!r}: {exc}") from exc
            yield message

    def received(self, agent, status):
        messages = []
        for peer in self.agents:
            if agent == peer:
                continue
            path = self.path(agent, peer)
            try:
                version = self.version(path.stat())
            except FileNotFoundError:
                continue
            if path not in self.cached or self.cached[path][0] != version:
                self.cached[path] = version, self.read(path)
            messages.extend(item for item in self.cached[path][1]
                            if item["to"] == agent and item["status"] == status)
        return sorted(messages, key=lambda item: item["sent_at"])

    def update(self, messages, **fields):
        by_path = defaultdict(dict)
        for message in messages:
            by_path[self.path(message["from"], message["to"])][message["id"]] = message
        updated = []
        for path, originals in by_path.items():
            with self.edit(path) as entries:
                changed = []
                for entry in entries:
                    original = originals.get(entry["id"])
                    if original is not None and entry == original:
                        entry.update(fields)
                        changed.append(entry)
                if changed:
                    self.write(path, entries)
                    updated.extend(changed)
        return updated

    def conversations(self):
        conversations = []
        for first, second in combinations(self.agents, 2):
            path = self.path(first, second)
            try:
                modified = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            conversations.append((modified, first, second))
        return sorted(conversations, reverse=True)


def send_from_environment(recipients, text):
    sender = os.environ.get("AGENTINFER_AGENT_ID")
    directory = os.environ.get("AGENTINFER_MESSAGES_DIR")
    if not sender or not directory:
        raise ValueError("send is available inside a team agent session")
    agents = json.loads(os.environ["AGENTINFER_AGENT_IDS"])
    return Messages(directory, agents).send_many(sender, (name.strip() for name in recipients.split(",")), text)
