import argparse
from importlib.resources import files
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import uuid

from .messages import send_from_environment
from .snapshot import pack_snapshot
from .transport import ROOT, Transport, default_team_config, read_config


def snapshot(source, archive):
    """Retain the archive format used by older scripts that import this helper."""
    pack_snapshot(source, archive, legacy=True)


def prepare(transport, source, run_id, *, print_id=True):
    print(f"preparing {run_id}", file=sys.stderr, flush=True)
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as archive:
        pack_snapshot(source, archive, legacy=bool(transport.legacy_prepare))
        return subprocess.run(transport.prepare_command(run_id.hex), cwd=ROOT, stdin=archive,
                              stdout=None if print_id else subprocess.DEVNULL, check=False).returncode


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=default_team_config())
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("init", help="create missing project goals and collaboration guides")
    send = commands.add_parser("send", help="send separate private messages to one or more team agents")
    send.add_argument("recipients", help="one agent ID or comma-separated agent IDs")
    send.add_argument("message", nargs=argparse.REMAINDER, help="message text")
    preparation = commands.add_parser("prepare", help="upload and unpack a source snapshot without enqueuing it")
    preparation.add_argument("--source", type=Path, default=Path.cwd())
    preparation.add_argument("--run-id", type=uuid.UUID)
    submit = commands.add_parser("submit")
    submit.add_argument("script", type=Path)
    submit.add_argument("--agent", required=True)
    inputs = submit.add_mutually_exclusive_group()
    inputs.add_argument("--source", type=Path)
    inputs.add_argument("--prepared", type=uuid.UUID, metavar="RUN_ID")
    submit.add_argument("--timeout", type=float)
    submit.add_argument("--run-id", type=uuid.UUID)
    for operation in ("queue", "observe"):
        commands.add_parser(operation)
    for operation in ("cancel", "logs", "result"):
        commands.add_parser(operation).add_argument("run_id", type=uuid.UUID)
    commands.add_parser("resume").add_argument("--agent", required=True)
    args = parser.parse_args()
    try:
        if args.operation == "init":
            initialize_workspace(Path.cwd())
            return 0
        if args.operation == "send":
            return send_messages(args.recipients, " ".join(args.message))
        transport = Transport.from_config(args.config, read_config(args.config))
        return run(parser, args, transport)
    except (OSError, KeyError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"{exc}\n")


def initialize_workspace(workspace):
    modules = workspace / ".gitmodules"
    if (modules.is_file() and '[submodule "vanilla"]' in modules.read_text(encoding="utf-8")
            and not (workspace / "vanilla" / "pyproject.toml").is_file()):
        raise ValueError("Vanilla is required. Run git submodule update --init -- vanilla.")
    templates = files("agentinfer_team").joinpath("templates")
    for template in sorted(templates.iterdir(), key=lambda item: item.name):
        if not template.name.endswith(".md"):
            continue
        path = workspace / template.name
        content = template.read_bytes()
        try:
            with path.open("xb") as file:
                file.write(content)
        except FileExistsError:
            print(f"Kept {path.name}")
        else:
            print(f"Created {path.name}")


def send_messages(recipients, text):
    queued = []
    try:
        for message in send_from_environment(recipients, text):
            queued.append({key: message[key] for key in ("id", "to", "status")})
    except ValueError as exc:
        if not queued:
            raise
        print(json.dumps({"messages": queued, "error": str(exc)}))
        return 1
    print(json.dumps(queued[0] if len(queued) == 1 else {"messages": queued}))
    return 0


def run(parser, args, transport):
    if args.operation == "prepare":
        return prepare(transport, args.source.resolve(strict=True), args.run_id or uuid.uuid4())
    if args.operation == "submit":
        if args.prepared is not None:
            if args.run_id is not None:
                parser.error("--prepared already specifies the run ID")
            run_id = args.prepared
            script = args.script
        else:
            source = (args.source or Path.cwd()).resolve()
            launch = (source / args.script).resolve()
            if not launch.is_relative_to(source) or not launch.is_file():
                parser.error("launch script must be a file inside --source")
            script = launch.relative_to(source)
            run_id = args.run_id or uuid.uuid4()
            if code := prepare(transport, source, run_id, print_id=False):
                return code
        print(f"submitting {run_id}", file=sys.stderr, flush=True)
        command = ["submit", run_id.hex, args.agent, script.as_posix()]
        if args.timeout is not None:
            command.extend(["--timeout", str(args.timeout)])
    elif args.operation == "resume":
        command = ["resume", args.agent]
    else:
        command = [args.operation, *([args.run_id.hex] if hasattr(args, "run_id") else [])]
    return subprocess.run(transport.command(*command, interactive=True), cwd=ROOT,
                          stdin=subprocess.DEVNULL, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
