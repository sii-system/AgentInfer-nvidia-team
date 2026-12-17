from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_LIMIT = 64 * 1024 * 1024


def read_config(path):
    with path.open("rb") as file:
        return tomllib.load(file)


def local_path(base, value):
    return (base / Path(value).expanduser()).resolve()


def cpu_utilization(previous, current):
    if not previous or not current:
        return None
    if any(previous[key] != current[key] for key in ("scope", "capacity_cores")):
        return None
    used = current["used_seconds"] - previous["used_seconds"]
    capacity = current["capacity_seconds"] - previous["capacity_seconds"]
    if used < 0 or capacity <= 0:
        return None
    return round(min(100, 100 * used / capacity), 2)
