"""
Health of the loop, for the health check of the container.

The loop outlives a failed job, so a running process proves nothing. After
every job it records here how the job ended, next to the database.
"""

import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Optional

from .config import Config

logger = logging.getLogger(__name__)

OK = "ok"
FAILED = "failed"


def status_file() -> Path:
    """The file that holds how the last job ended."""
    return Path(Config.DB_PATH).with_name("lyra.health")


def last_succeeded() -> Optional[bool]:
    """How the last recorded job ended, None when no job is recorded."""
    try:
        return status_file().read_text(encoding="utf-8") == OK
    except OSError:
        return None


def clear() -> None:
    """Forget the last job, so a restarted loop does not start out unhealthy."""
    try:
        status_file().unlink(missing_ok=True)
    except OSError as e:
        logger.error(f"Could not remove {status_file()}: {e}")


def record(succeeded: bool) -> None:
    """
    Record how a job ended.

    Args:
        succeeded: False when a step of the job could not do its work
    """
    try:
        status_file().write_text(OK if succeeded else FAILED, encoding="utf-8")
    except OSError as e:
        # The loop goes on: the next job may find the disk working again.
        logger.error(f"Could not write {status_file()}: {e}")


def main() -> int:
    """
    Check the database and the last job.

    Returns:
        0 when healthy, 1 otherwise. No job having ended yet is healthy: the
        first one may take long.
    """
    database = Path(Config.DB_PATH)
    try:
        # Read-only, because connecting would create a missing database.
        with closing(sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as e:
        print(f"Cannot read the database at {database}: {e}")
        return 1

    try:
        status = status_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        print("No job has ended yet")
        return 0
    except OSError as e:
        print(f"Cannot read {status_file()}: {e}")
        return 1
    if status != OK:
        print("The last job failed, see the log")
        return 1
    print("The last job succeeded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
