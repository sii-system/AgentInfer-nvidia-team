"""Compatibility entry point for existing worker deployments."""

from .snapshot import ARCHIVE_LIMIT, ARCHIVE_NAME, DIGEST_NAME, LEGACY_SOURCE_NAME as SOURCE_NAME
from .snapshot import legacy_main as main, prepare as receive, unpack_snapshot, verify_retry

__all__ = ["ARCHIVE_LIMIT", "ARCHIVE_NAME", "DIGEST_NAME", "SOURCE_NAME", "main", "prepare",
           "unpack_snapshot", "verify_retry"]


def prepare(runs, run_id, stream):
    return receive(runs, run_id, stream, source_name=SOURCE_NAME)


if __name__ == "__main__":
    main()
