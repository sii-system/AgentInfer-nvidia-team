from contextlib import suppress
import csv
import os
from pathlib import Path
import subprocess
import time


CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
MIB = 1024 * 1024


def gpu_snapshot():
    fields = "index,uuid,name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw"
    result = subprocess.run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, check=True, timeout=4)
    devices = []
    for index, identity, name, *numbers in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        metrics = [float(value) if not value.startswith("[") and value != "N/A" else None for value in numbers]
        used, total, utilization, temperature, power = metrics
        devices.append({"index": int(index), "uuid": identity, "name": name, "memory_used_mib": used,
                        "memory_total_mib": total, "utilization_pct": utilization,
                        "temperature_c": temperature, "power_w": power})
    return sorted(devices, key=lambda device: device["index"])


def memory_snapshot():
    for usage, limit in (
        (CGROUP / "memory.current", CGROUP / "memory.max"),
        (CGROUP / "memory/memory.usage_in_bytes", CGROUP / "memory/memory.limit_in_bytes"),
    ):
        with suppress(OSError, ValueError):
            total = int(limit.read_text())
            if 0 < total < 1 << 60:
                return {"scope": "container", "used_mib": int(usage.read_text()) / MIB,
                        "total_mib": total / MIB}
    with suppress(OSError, ValueError, KeyError):
        fields = {}
        with (PROC / "meminfo").open() as stream:
            for line in stream:
                name, _, value = line.partition(":")
                if name in {"MemTotal", "MemAvailable"}:
                    fields[name] = int(value.split()[0]) / 1024
        return {"scope": "host", "used_mib": fields["MemTotal"] - fields["MemAvailable"],
                "total_mib": fields["MemTotal"]}
    return None


def container_cpu_sample(used_seconds, quota, period):
    cores = len(os.sched_getaffinity(0))
    if quota > 0 and period > 0:
        cores = min(cores, quota / period)
    return {"scope": "container", "capacity_cores": cores, "used_seconds": used_seconds,
            "capacity_seconds": time.monotonic() * cores}


def cpu_snapshot():
    with suppress(OSError, ValueError, KeyError):
        fields = dict(line.split() for line in (CGROUP / "cpu.stat").read_text().splitlines())
        quota, period = (CGROUP / "cpu.max").read_text().split()
        return container_cpu_sample(int(fields["usage_usec"]) / 1e6,
                                    -1 if quota == "max" else int(quota), int(period))
    with suppress(OSError, ValueError):
        used = int((CGROUP / "cpuacct/cpuacct.usage").read_text()) / 1e9
        quota = int((CGROUP / "cpu/cpu.cfs_quota_us").read_text())
        period = int((CGROUP / "cpu/cpu.cfs_period_us").read_text())
        return container_cpu_sample(used, quota, period)
    with suppress(OSError, ValueError, IndexError):
        with (PROC / "stat").open() as stream:
            fields = [int(value) for value in stream.readline().split()[1:9]]
        ticks = os.sysconf("SC_CLK_TCK")
        total = sum(fields)
        return {"scope": "host", "capacity_cores": os.cpu_count(),
                "used_seconds": (total - fields[3] - fields[4]) / ticks,
                "capacity_seconds": total / ticks}
    return None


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


def host_weight_cache(status):
    return {"model": Path(status["checkpoint"]).name, "memory_mib": status["registered_bytes"] / MIB}


def device_weight_cache(status, expected):
    model = None
    if status.get("deployment") == expected["deployment"] and expected["deployment"]:
        model = Path(expected["checkpoint"]).name
    shards = {uuid.removeprefix("GPU-"): shard["bytes"] / MIB
              for uuid, shard in status["shards"].items()}
    return {"model": model, "memory_mib": sum(shards.values()), "shards": shards}
