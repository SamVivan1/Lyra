"""
Fallback orchestrator for YouTube downloads.

Manages the fallback process when tracks are not found in Lidarr after 24 hours.
"""

import logging
import re
from typing import List, Optional, Tuple

from ..database.connection import DatabaseConnection
from ..database.state import StateManager
from .downloader import Downloader

logger = logging.getLogger(__name__)

# The same error on this many tracks in a row is an outage: an outdated yt-dlp,
# a full disk, a folder nobody may write to.
OUTAGE_AFTER = 3

# Errors that are about one video, however many tracks in a row have them.
TRACK_ERRORS = (
    "produced no file",
    "Video unavailable",
    "Private video",
    "This video is not available",
    "confirm your age",
    "available in your country",
)


def _error_kind(error: str) -> str:
    """Reduce an error to the part that is the same for every track it hits."""
    lines = error.splitlines()
    line = ([line for line in lines if line.startswith("ERROR:")] or lines or [""])[-1]
    line = re.sub(r"\[[\w:]+\] [\w-]+: ", "", line)  # "[youtube] <video id>: "
    return re.sub(r"(['\"]).*\1", "", line)  # quoted paths and titles


class FallbackOrchestrator:
    """
    Orchestrates fallback YouTube downloads for missing tracks.
    
    Checks pending tracks after 24 hours and downloads via YouTube if not found locally.
    """

    def __init__(
        self,
        state_manager: Optional[StateManager] = None,
        downloader: Optional[Downloader] = None,
        db_connection: Optional[DatabaseConnection] = None
    ):
        """
        Initialize FallbackOrchestrator.
        
        Args:
            state_manager: StateManager instance (creates new if None)
            downloader: Downloader instance (creates new if None)
            db_connection: DatabaseConnection instance
        """
        self.state_manager = state_manager or StateManager(db_connection)
        self.downloader = downloader or Downloader()

    @property
    def _store_dry_run(self) -> bool:
        """
        Whether the objects this orchestrator writes through are in dry-run mode.

        The flag belongs to the store, so this only reports what those objects
        already decided; the constructor has no flag of its own. ``is True`` and
        not a plain truthiness test: a test double answers any attribute with a
        truthy mock, and that must not turn a real run into a dry one.
        """
        return (
            getattr(self.state_manager, "dry_run", False) is True
            or getattr(self.downloader, "dry_run", False) is True
        )

    def run_fallback(self, dry_run: bool = False) -> None:
        """
        Execute fallback download logic for pending tracks.
        
        Args:
            dry_run: If True, don't perform actual downloads
        """
        dry_run = dry_run or self._store_dry_run

        logger.info("Starting fallback check...")

        # Import TrackStateManager locally to avoid circular imports
        from ..config import Config
        from ..database.track_manager import TrackStateManager

        # The flag travels with the store: this manager is built for the run,
        # and so is a dry state manager if the injected one is not one already.
        track_manager = TrackStateManager(self.state_manager.db, dry_run=dry_run)
        state_writes = self.state_manager
        if dry_run and getattr(state_writes, "dry_run", False) is not True:
            state_writes = StateManager(self.state_manager.db, dry_run=True)
        pending_tracks = track_manager.get_pending_tracked_tracks(hours=Config.FALLBACK_HOURS)
        if not pending_tracks:
            logger.info("No pending tracks eligible for fallback")
            return

        library = self.downloader.library_path
        if self.state_manager.library_is_missing(library):
            logger.error(
                f"None of the indexed files under {library} exists. Is the disk mounted? "
                "Nothing is downloaded. If you emptied the library on purpose, run lyra --rescan."
            )
            return

        logger.info(f"Found {len(pending_tracks)} pending tracks for fallback")

        # Failures with one and the same error, not counted yet: they are either
        # the start of an outage or, once something else happens, plain failures.
        streak: List[Tuple[int, str]] = []

        def count_streak() -> None:
            for failed_id, failure in streak:
                track_manager.record_failed_attempt(
                    failed_id, failure, max_attempts=Config.FALLBACK_MAX_ATTEMPTS
                )
            streak.clear()

        def postpone_streak() -> None:
            for failed_id, failure in streak:
                track_manager.postpone(failed_id, failure)
            streak.clear()

        for track_info in pending_tracks:
            track_id = track_info["id"]
            artist = track_info["artist"]
            title = track_info["title"]
            recording_mbid = track_info.get("recording_mbid")

            # Check if track exists locally
            if self.state_manager.track_exists(
                artist=artist,
                title=title,
                recording_mbid=recording_mbid
            ):
                logger.info(
                    f"Track '{artist} - {title}' is available locally. "
                    "Marking as completed."
                )
                track_manager.mark_tracked_track_completed(track_id=track_id)
                continue

            logger.info(f"Triggering fallback download for '{artist} - {title}'")

            # One path for both modes: the dry-run flag reaches the downloader,
            # whose own store decides whether the file is written, and the
            # manager above decides whether the row is completed.
            try:
                success = self.downloader.download_track(artist, title, dry_run=dry_run)
                blocked = not success and self.downloader.blocked
                error = self.downloader.last_error or "unknown error"
            except Exception as e:
                # One track must not keep every later one from being tried.
                logger.error(f"Unexpected error for '{artist} - {title}': {e}", exc_info=True)
                success, blocked, error = False, False, f"{type(e).__name__}: {e}"

            if success:
                count_streak()
                # Add to local library
                state_writes.add_local_track(
                    artist,
                    title,
                    recording_mbid=recording_mbid,
                    file_path=self.downloader.last_downloaded_path,
                    added_at=state_writes._now_iso()
                )
                track_manager.mark_tracked_track_completed(track_id=track_id)
                logger.info(
                    f"{'[DRY RUN] Would have completed' if dry_run else 'Fallback completed'}"
                    f" for '{artist} - {title}'"
                )
            elif blocked:
                # Every other track would fail the same way, and counting that
                # would use up the attempts of the whole queue during one outage.
                logger.error(
                    "YouTube is refusing or unreachable; stopping this fallback run. "
                    f"No attempt was counted. Last error: {error}"
                )
                postpone_streak()
                break
            else:
                if streak and _error_kind(streak[-1][1]) != _error_kind(error):
                    count_streak()
                streak.append((track_id, error))
                if any(marker in error for marker in TRACK_ERRORS):
                    count_streak()
                elif len(streak) >= OUTAGE_AFTER:
                    logger.error(
                        f"The last {len(streak)} downloads failed with the same error; stopping "
                        "this fallback run. No attempt was counted. If this goes on, update yt-dlp "
                        f"(rebuild the image) and check the disk. Last error: {error}"
                    )
                    postpone_streak()
                    break

        count_streak()
        logger.info("Fallback check completed")
