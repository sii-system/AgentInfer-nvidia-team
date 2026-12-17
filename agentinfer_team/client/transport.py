from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import shlex
import sys

from ..shared import ROOT, local_path


def default_client_config():
    for directory in (ROOT / "config", Path("config")):
        path = directory / "client.toml"
        if path.is_file():
            return path
    return Path("config/client.toml")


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

    @classmethod
    def from_config(cls, path, config):
        connection = config["connection"]
        mode = connection.get("transport", "local")
        if mode == "local":
            server_config = str(local_path(path.parent, connection["config"]))
        else:
            server_config = connection["config"]
            if not PurePosixPath(server_config).is_absolute():
                raise ValueError("the server configuration must be an absolute path on the execution machine")

        worker = (connection.get("python", sys.executable if mode == "local" else "python3"),
                  "-m", "agentinfer_team.server.worker", "--config", server_config)
        if mode == "local":
            return cls((), worker)
        if mode == "ssh":
            return cls(ssh_prefix(connection["host"], connection.get("port")), worker, ssh=True)
        if mode == "command":
            prefix = connection["prefix"]
            if not isinstance(prefix, list) or not prefix or any(not isinstance(part, str) or not part for part in prefix):
                raise ValueError("the connection prefix must be a non-empty list of arguments")
            return cls(tuple(prefix), worker)
        raise ValueError(f"Unknown transport {mode!r}")

    def wrap(self, command, *, interactive=False):
        if self.ssh:
            options = () if interactive else ("-o", "BatchMode=yes", "-o", "UpdateHostKeys=no")
            return (self.prefix[0], *options, *self.prefix[1:], shlex.join(command))
        return (*self.prefix, *command)

    def command(self, *arguments, interactive=False):
        return self.wrap((*self.worker, *arguments), interactive=interactive)

    def prepare_command(self, run_id):
        return self.command("prepare", run_id, interactive=True)
