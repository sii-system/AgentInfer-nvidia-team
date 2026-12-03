from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import shlex
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def default_team_config():
    checkout = ROOT / "config/team.toml"
    return checkout if checkout.is_file() else Path("config/team.toml")


def read_config(path):
    with path.open("rb") as file:
        return tomllib.load(file)


def local_path(base, value):
    return (base / Path(value).expanduser()).resolve()


def ssh_prefix(host, port=None):
    prefix = ("ssh", "-T", "-o", "ConnectTimeout=5")
    if port is not None:
        prefix += ("-p", str(port))
    return (*prefix, "--", host)


@dataclass(frozen=True)
class Transport:
    prefix: tuple[str, ...]
    worker: tuple[str, ...]
    ssh: bool = False
    legacy_prepare: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, path, config):
        if reference := config.get("team_config"):
            path = local_path(path.parent, reference)
            config = read_config(path)
        if "runner" not in config:
            ssh = config["ssh"]
            root = PurePosixPath(config["team"]["root"])
            python = ssh.get("python", "python3")
            return cls(ssh_prefix(ssh["host"], ssh.get("port")),
                       (python, str(root / "worker.py"), "--config", str(root / "team.toml")),
                       ssh=True, legacy_prepare=(python, str(root / "prepare_run.py"), "--runs", str(root / "runs")))

        runner = config["runner"]
        mode = runner.get("transport", "local")
        if mode == "local":
            runner_config = str(local_path(path.parent, runner["config"]))
        else:
            runner_config = runner["config"]
            if not PurePosixPath(runner_config).is_absolute():
                raise ValueError("runner.config must be an absolute path on the execution machine")

        worker = (runner.get("python", sys.executable if mode == "local" else "python3"),
                  "-m", "agentinfer_team.worker", "--config", runner_config)
        if mode == "local":
            return cls((), worker)
        if mode == "ssh":
            return cls(ssh_prefix(runner["host"], runner.get("port")), worker, ssh=True)
        if mode == "command":
            prefix = runner["prefix"]
            if not isinstance(prefix, list) or not prefix or any(not isinstance(part, str) or not part for part in prefix):
                raise ValueError("runner.prefix must be a non-empty list of arguments")
            return cls(tuple(prefix), worker)
        raise ValueError(f"Unknown runner transport {mode!r}")

    def wrap(self, command, *, interactive=False):
        if self.ssh:
            options = () if interactive else ("-o", "BatchMode=yes", "-o", "UpdateHostKeys=no")
            return (self.prefix[0], *options, *self.prefix[1:], shlex.join(command))
        return (*self.prefix, *command)

    def command(self, *arguments, interactive=False):
        return self.wrap((*self.worker, *arguments), interactive=interactive)

    def prepare_command(self, run_id):
        if self.legacy_prepare:
            return self.wrap((*self.legacy_prepare, run_id), interactive=True)
        return self.command("prepare", run_id, interactive=True)
