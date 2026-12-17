import errno
import hashlib
import os
from pathlib import Path
import tarfile
import tempfile

from ..shared import ARCHIVE_LIMIT


ARCHIVE_NAME = "source.tar.gz"
DIGEST_NAME = "source.sha256"
SOURCE_NAME = "source"


def source_path(run_dir):
    return run_dir / SOURCE_NAME


def unpack_snapshot(archive, source):
    with tarfile.open(archive, "r:gz") as contents:
        contents.extractall(source, filter="data")


def verify_retry(destination, digest):
    existing = (destination / DIGEST_NAME).read_text().strip()
    if existing != digest:
        raise ValueError("run ID already belongs to a different source snapshot")


def prepare(runs, run_id, stream):
    runs.mkdir(parents=True, exist_ok=True)
    destination = runs / run_id
    with tempfile.TemporaryDirectory(dir=runs, prefix=".prepare-") as workspace:
        stage = Path(workspace) / run_id
        stage.mkdir()
        archive = stage / ARCHIVE_NAME
        digest = hashlib.sha256()
        with archive.open("wb") as target:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                if target.tell() + len(block) > ARCHIVE_LIMIT:
                    raise ValueError("source snapshot exceeds 64 MiB")
                target.write(block)
                digest.update(block)
            target.flush()
            os.fsync(target.fileno())
        checksum = digest.hexdigest()
        if destination.exists():
            verify_retry(destination, checksum)
            return
        source = stage / SOURCE_NAME
        source.mkdir()
        unpack_snapshot(archive, source)
        (stage / DIGEST_NAME).write_text(checksum + "\n")
        try:
            stage.rename(destination)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            verify_retry(destination, checksum)
