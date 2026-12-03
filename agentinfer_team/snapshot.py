import argparse
import errno
import gzip
import hashlib
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import uuid


ARCHIVE_LIMIT = 64 * 1024 * 1024
ARCHIVE_NAME = "source.tar.gz"
DIGEST_NAME = "source.sha256"
SOURCE_NAME = "source"
LEGACY_SOURCE_NAME = "AgentInfer-nvidia-vanilla"
EXCLUDED = {"tmp", "build", ".venv", ".git", "__pycache__", ".pytest_cache",
            ".DS_Store", "REMOTE.md", ".env"}


def pack_snapshot(source, archive, *, legacy=False):
    excluded = EXCLUDED | ({"third_party", "assets"} if legacy else {".team"})

    def include(member):
        if any(part in excluded for part in Path(member.name).parts):
            return None
        return member if member.isfile() or member.isdir() or member.issym() else None

    with gzip.GzipFile(fileobj=archive, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as tar:
        for path in sorted(source.iterdir()):
            tar.add(path, arcname=path.name, filter=include)
        readme = source / "third_party/README.md"
        if legacy and readme.is_file():
            tar.add(readme, arcname="third_party/README.md")
    if archive.tell() > ARCHIVE_LIMIT:
        raise ValueError("source snapshot exceeds 64 MiB")
    archive.seek(0)


def source_path(run_dir):
    source = run_dir / SOURCE_NAME
    legacy = run_dir / LEGACY_SOURCE_NAME
    return legacy if not source.exists() and legacy.exists() else source


def unpack_snapshot(archive, source):
    with tarfile.open(archive, "r:gz") as contents:
        contents.extractall(source, filter="data")


def verify_retry(destination, digest):
    marker = destination / DIGEST_NAME
    if marker.is_file():
        existing = marker.read_text().strip()
    else:
        # Run IDs issued before the split still identify the original archive.
        with (destination / ARCHIVE_NAME).open("rb") as original:
            existing = hashlib.file_digest(original, "sha256").hexdigest()
    if existing != digest:
        raise ValueError("run ID already belongs to a different source snapshot")


def prepare(runs, run_id, stream, *, source_name=SOURCE_NAME):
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
        source = stage / source_name
        source.mkdir()
        unpack_snapshot(archive, source)
        (stage / DIGEST_NAME).write_text(checksum + "\n")
        try:
            stage.rename(destination)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            verify_retry(destination, checksum)


def legacy_main():
    parser = argparse.ArgumentParser(description="Prepare a run snapshot on the execution machine")
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("run_id", type=uuid.UUID)
    args = parser.parse_args()
    try:
        prepare(args.runs, args.run_id.hex, sys.stdin.buffer, source_name=LEGACY_SOURCE_NAME)
    except (OSError, ValueError, EOFError, tarfile.TarError) as error:
        parser.exit(1, f"{error}\n")
    print(args.run_id)
