import json
import sys

from . import emit, get_harness


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        emit("error", message="Usage: python -m agentinfer_team.client.harnesses <name> <profile_json>")
        return 2
    name, profile_json = args
    harness = get_harness(name)
    profile = json.loads(profile_json)
    request = json.load(sys.stdin)
    return harness.run(profile, request)


if __name__ == "__main__":
    raise SystemExit(main())
