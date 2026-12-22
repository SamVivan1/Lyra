"""
Fallback orchestrator for YouTube downloads.

Finds the tracks that Lidarr is not downloading and gets them from YouTube.
"""

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from ..api.base import APIError
from ..api.lidarr import LidarrClient
from ..api.musicbrainz import MusicBrainzClient
from ..config import Config
from ..database.connection import DatabaseConnection
from ..database.state import StateManager
from ..database.track_manager import TrackStateManager
from .downloader import Downloader

logger = logging.getLogger(__name__)

# The same error on this many tracks in a row is an outage: an outdated yt-dlp,
# a full disk, a folder nobody may write to.
OUTAGE_AFTER = 3

# Seconds between two downloads, because YouTube blocks addresses that hurry.
DOWNLOAD_PAUSE_S = 5

# File names and Lidarr spell the same name with other punctuation and case.
comparable = Downloader._comparable

# Errors that are about one video, however many tracks in a row have them.
TRACK_ERRORS = (
    "no matching video",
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
    Downloads the tracks Lidarr does not bring from YouTube.

    A track Lidarr is downloading right now waits, for ``FALLBACK_HOURS`` at
    most. Every other missing track is downloaded without delay.
    """

    def __init__(
        self,
        state_manager: Optional[StateManager] = None,
        downloader: Optional[Downloader] = None,
        db_connection: Optional[DatabaseConnection] = None,
        lidarr_client: Optional[LidarrClient] = None,
        musicbrainz_client: Optional[MusicBrainzClient] = None
    ):
        """
        Initialize FallbackOrchestrator.
        
        Args:
            state_manager: StateManager instance (creates new if None)
            downloader: Downloader instance (creates new if None)
            db_connection: DatabaseConnection instance
            lidarr_client: Asked what it is downloading. None means that there
                is no Lidarr, so nothing waits for it.
            musicbrainz_client: Asked how long a recording is. None means that
                videos are chosen by their title alone.
        """
        self.state_manager = state_manager or StateManager(db_connection)
        self.downloader = downloader or Downloader()
        self.lidarr_client = lidarr_client
        self.musicbrainz_client = musicbrainz_client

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

    def run_fallback(self, dry_run: bool = False, held_artists: Collection[str] = ()) -> bool:
        """
        Download the tracks that are missing and that Lidarr is not downloading.
        
        Args:
            dry_run: If True, don't perform actual downloads
            held_artists: Artists Lidarr was just given, or could not be given
                because it failed. Its queue says nothing about them yet, so
                their tracks stay as they are, for ``FALLBACK_HOURS`` at most.

        Returns:
            False when the library is missing or an outage stopped the run. A
            track that fails for a reason of its own is no failure of the run.

        Raises:
            APIError: When Lidarr cannot be asked what it is downloading.
                Nothing is downloaded then.
        """
        dry_run = dry_run or self._store_dry_run

        logger.info("Starting fallback check...")

        # The flag travels with the store: this manager is built for the run,
        # and so is a dry state manager if the injected one is not one already.
        track_manager = TrackStateManager(self.state_manager.db, dry_run=dry_run)
        state_writes = self.state_manager
        if dry_run and getattr(state_writes, "dry_run", False) is not True:
            state_writes = StateManager(self.state_manager.db, dry_run=True)

        abandoned = track_manager.requeue_abandoned()
        if abandoned:
            logger.warning(f"Queued {abandoned} tracks again whose download was interrupted")

        missing = []
        for track in track_manager.get_pending_tracked_tracks():
            if self.state_manager.track_exists(
                artist=track["artist"], title=track["title"], recording_mbid=track["recording_mbid"]
            ):
                logger.info(
                    f"Track '{track['artist']} - {track['title']}' is available locally. "
                    "Marking as completed."
                )
                track_manager.mark_tracked_track_completed(track_id=track["id"])
            else:
                missing.append(track)
        if not missing:
            logger.info("No pending tracks eligible for fallback")
            return True

        library = self.downloader.library_path
        if self.state_manager.library_is_missing(library):
            logger.error(
                f"None of the indexed files under {library} exists. Is the disk mounted? "
                "Nothing is downloaded. If you emptied the library on purpose, run lyra --rescan."
            )
            return False

        queued = self._queue_what_lidarr_does_not_bring(missing, held_artists, track_manager)
        batch = queued[:Config.FALLBACK_MAX_PER_RUN]
        logger.info(f"Downloading {len(batch)} of {len(queued)} tracks queued for fallback")
        succeeded = self._download(batch, track_manager, state_writes, dry_run)
        logger.info("Fallback check completed")
        return succeeded

    def _queue_what_lidarr_does_not_bring(
        self,
        tracks: List[Dict[str, Any]],
        held_artists: Collection[str],
        track_manager: TrackStateManager
    ) -> List[Dict[str, Any]]:
        """
        Sort the missing tracks into waiting and queued ones.

        Args:
            tracks: Rows of the missing tracks
            held_artists: See :meth:`run_fallback`
            track_manager: Store for the new statuses

        Returns:
            The tracks to download, in the given order
        """
        held = {name.casefold() for name in held_artists}
        may_wait = {
            track["id"] for track in tracks
            if track["lidarr_checked_at"] is None or self._is_recent(track["lidarr_checked_at"])
        } if Config.FALLBACK_HOURS > 0 else set()

        mbids: Set[str] = set()
        names: Set[Tuple[str, str]] = set()
        if self.lidarr_client is not None and may_wait:
            artists = {track["artist"] for track in tracks if track["id"] in may_wait}
            for coming in self.lidarr_client.get_queued_tracks(artists):
                names.add((comparable(coming.artist), comparable(coming.title)))
                if coming.recording_mbid:
                    mbids.add(coming.recording_mbid)

        queued = []
        for track in tracks:
            name = f"'{track['artist']} - {track['title']}'"
            if track["artist"].casefold() in held and self._is_recent(track["added_at"]):
                logger.info(f"Lidarr has not looked for {name} yet; leaving it for the next run")
            elif track["id"] in may_wait and (
                track["recording_mbid"] in mbids
                or (comparable(track["artist"]), comparable(track["title"])) in names
            ):
                logger.info(f"Lidarr is downloading {name}; waiting for it")
                track_manager.wait_for_lidarr(track["id"])
            else:
                if track["status"] != "QUEUED_FALLBACK":
                    track_manager.queue_for_fallback(track["id"])
                queued.append(track)
        return queued

    @staticmethod
    def _is_recent(timestamp: str) -> bool:
        """Whether this happened less than ``FALLBACK_HOURS`` ago."""
        try:
            moment = datetime.fromisoformat(timestamp)
        except ValueError:
            return False
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - moment < timedelta(hours=Config.FALLBACK_HOURS)

    def _length_of(self, recording_mbid: Optional[str]) -> Optional[float]:
        """
        Ask MusicBrainz how long a recording is.

        Args:
            recording_mbid: MusicBrainz recording ID, if known

        Returns:
            Seconds, or None when unknown. A MusicBrainz that is busy is no
            reason to stop: the video still has to have the right title.
        """
        if self.musicbrainz_client is None or not recording_mbid:
            return None
        try:
            recording = self.musicbrainz_client.get_recording(recording_mbid)
        except APIError as e:
            logger.warning(f"Choosing the video without the track length: {e}")
            return None
        milliseconds = (recording or {}).get("length")
        return milliseconds / 1000 if milliseconds else None

    def _download(
        self,
        tracks: List[Dict[str, Any]],
        track_manager: TrackStateManager,
        state_writes: StateManager,
        dry_run: bool
    ) -> bool:
        """
        Download the tracks one by one and record how each one ended.

        Args:
            tracks: Rows of the tracks to download
            track_manager: Store for the statuses
            state_writes: Store for the library index
            dry_run: If True, don't perform actual downloads

        Returns:
            False when an outage stopped the run before the last track
        """
        # Failures with one and the same error, not counted yet: they are either
        # the start of an outage or, once something else happens, plain failures.
        streak: List[Tuple[int, str]] = []
        claimed: Optional[int] = None
        outage = False

        def count_streak() -> None:
            while streak:
                failed_id, failure = streak.pop(0)
                track_manager.record_failed_attempt(
                    failed_id, failure, max_attempts=Config.FALLBACK_MAX_ATTEMPTS
                )

        def postpone_streak() -> None:
            while streak:
                track_manager.postpone(*streak.pop(0))

        try:
            for number, track in enumerate(tracks):
                track_id, artist, title = track["id"], track["artist"], track["title"]
                if not track_manager.claim(track_id):
                    logger.info(f"Another process has taken '{artist} - {title}'")
                    continue
                claimed = track_id
                if number and not dry_run:
                    time.sleep(DOWNLOAD_PAUSE_S)

                logger.info(f"Triggering fallback download for '{artist} - {title}'")

                # One path for both modes: the dry-run flag reaches the downloader,
                # whose own store decides whether the file is written, and the
                # manager above decides whether the row is completed.
                try:
                    length_s = None if dry_run else self._length_of(track["recording_mbid"])
                    success = self.downloader.download_track(
                        artist, title, dry_run=dry_run, length_s=length_s
                    )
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
                        recording_mbid=track["recording_mbid"],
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
                    track_manager.release(track_id)
                    postpone_streak()
                    claimed = None
                    outage = True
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
                        claimed = None
                        outage = True
                        break
                claimed = None
            count_streak()
        except BaseException:
            # Stopped halfway, by SIGTERM for one: nobody is working on these now.
            for abandoned_id in [failed_id for failed_id, _ in streak] + ([claimed] if claimed else []):
                track_manager.release(abandoned_id)
            raise
        return not outage
