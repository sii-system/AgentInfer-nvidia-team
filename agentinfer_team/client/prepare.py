import gzip
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from ..shared import ARCHIVE_LIMIT, ROOT


EXCLUDED = {"tmp", "build", ".venv", ".git", ".team", "__pycache__", ".pytest_cache",
            ".DS_Store", "REMOTE.md", ".env"}


def pack_snapshot(source, archive):
    def include(member):
        if any(part in EXCLUDED for part in Path(member.name).parts):
            return None
        return member if member.isfile() or member.isdir() or member.issym() else None

    with gzip.GzipFile(fileobj=archive, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as tar:
        for path in sorted(source.iterdir()):
            tar.add(path, arcname=path.name, filter=include)
    if archive.tell() > ARCHIVE_LIMIT:
        raise ValueError("source snapshot exceeds 64 MiB")
    archive.seek(0)


def prepare(transport, source, run_id, *, print_id=True):
    print(f"preparing {run_id}", file=sys.stderr, flush=True)
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as archive:
        pack_snapshot(source, archive)
        return subprocess.run(transport.prepare_command(run_id.hex), cwd=ROOT, stdin=archive,
                              stdout=None if print_id else subprocess.DEVNULL, check=False).returncode
