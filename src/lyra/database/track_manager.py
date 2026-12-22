"""
Track state management for fallback orchestration.

Manages tracked_tracks table for per-track fallback status and completion.
"""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .connection import DatabaseConnection

logger = logging.getLogger(__name__)


class TrackStateManager:
    """
    Manages individual track fallback state and completion tracking.
    
    Responsibilities:
    - Add and query tracked tracks
    - Mark tracks as completed
    - Retrieve pending tracks for fallback
    """

    def __init__(
        self,
        db_connection: Optional[DatabaseConnection] = None,
        dry_run: bool = False
    ) -> None:
        """
        Initialize TrackStateManager.

        Args:
            db_connection: DatabaseConnection instance. Creates new if None.
            dry_run: If True, no write reaches the database
        """
        self.db = db_connection or DatabaseConnection()
        self.dry_run = dry_run

    @staticmethod
    def _now_iso() -> str:
        """Return current UTC timestamp in ISO format."""
        return datetime.now(timezone.utc).isoformat()

    def add_tracked_track(
        self,
        recording_mbid: Optional[str],
        artist: str,
        title: str,
        source: str = 'listenbrainz'
    ) -> bool:
        """
        Add a track to the tracked_tracks table, once.

        Duplicate detection is the statement's job, not a separate read: the
        unique index on ``artist COLLATE NOCASE, title COLLATE NOCASE`` decides,
        so two processes inserting the same track at the same time cannot both
        believe the track was absent. A row already in the table is left exactly
        as it is -- it may be mid-retry, and re-adding it must not reset that.

        Args:
            recording_mbid: Optional MusicBrainz recording ID (an attribute, not
                part of the key: the same recording id does not make two
                different artist + title pairs the same track)
            artist: Artist name
            title: Track title
            source: Where the track came from ('listenbrainz' or 'manual')

        Returns:
            True if the row was inserted, False if the track was already tracked
        """
        if self.dry_run:
            logger.info(f"[DRY RUN] Not tracking '{artist} - {title}'")
            return True

        try:
            with self.db.get_connection() as conn:
                cursor = conn.cursor()
                now = self._now_iso()
                cursor.execute('''
                    INSERT INTO tracked_tracks
                    (recording_mbid, artist, title, source, status, added_at, updated_at)
                    VALUES (?, ?, ?, ?, 'NEW', ?, ?)
                    ON CONFLICT DO NOTHING
                ''', (recording_mbid, artist, title, source, now, now))
                conn.commit()
                inserted = cursor.rowcount > 0
        except sqlite3.IntegrityError:
            logger.debug(f"Track failed the constraints of tracked_tracks: '{artist} - {title}'")
            return False
        except sqlite3.Error as e:
            logger.error(f"Failed to add tracked track '{artist} - {title}': {e}")
            return False
        if inserted:
            logger.debug(f"Added tracked track: '{artist} - {title}'")
        else:
            logger.debug(f"Track '{artist} - {title}' already being tracked")
        return inserted

    def get_pending_tracked_tracks(self, hours: int = 24) -> List[Dict[str, Any]]:
        """
        Get tracked tracks that are new (queued) and older than specified hours.

        A track that failed before is left out until its backoff has elapsed.
        Tracks never tried come first, then the ones tried longest ago, so a
        track that keeps failing cannot hold back the rest.

        Args:
            hours: Number of hours to check against (default: 24)
            
        Returns:
            List of pending track dictionaries with id, recording_mbid, artist, title, source, added_at
        """
        pending_tracks: List[Dict[str, Any]] = []
        try:
            with self.db.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT id, recording_mbid, artist, title, source, added_at 
                    FROM tracked_tracks 
                    WHERE status = 'NEW'
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY last_attempt_at ASC, added_at ASC
                ''', (self._now_iso(),))
                rows = cursor.fetchall()

                now = datetime.now(timezone.utc)
                for row in rows:
                    track_id, recording_mbid, artist, title, source, added_at_str = row
                    try:
                        added_at = datetime.fromisoformat(added_at_str)
                        if added_at.tzinfo is None:
                            added_at = added_at.replace(tzinfo=timezone.utc)
                        
                        delta = now - added_at
                        if delta.total_seconds() > hours * 3600:
                            pending_tracks.append({
                                'id': track_id,
                                'recording_mbid': recording_mbid,
                                'artist': artist,
                                'title': title,
                                'source': source,
                                'added_at': added_at_str
                            })
                    except ValueError as e:
                        logger.error(f"Error parsing timestamp for track id={track_id}: {e}")
                
                logger.debug(f"Found {len(pending_tracks)} pending tracks")
                return pending_tracks
        except sqlite3.Error as e:
            logger.error(f"Failed to get pending tracked tracks: {e}")
            return []

    def record_failed_attempt(self, track_id: int, error: str, max_attempts: int) -> None:
        """
        Count a failed download and schedule the next one, or give the track up.

        The wait doubles from one hour up to a day. After ``max_attempts`` the
        track becomes ``DEAD``, which no queue reads.

        Args:
            track_id: Primary key ID
            error: What went wrong, for the operator
            max_attempts: Number of failures after which the track is given up
        """
        if self.dry_run:
            logger.info("[DRY RUN] Not recording a failed attempt")
            return

        now = datetime.now(timezone.utc)
        try:
            with self.db.get_connection() as conn:
                row = conn.execute(
                    "SELECT attempts, artist, title FROM tracked_tracks WHERE id = ?", (track_id,)
                ).fetchone()
                if row is None:
                    return
                attempts = row["attempts"] + 1
                dead = attempts >= max_attempts
                wait_hours = min(2 ** (attempts - 1), 24)
                next_retry_at = None if dead else (now + timedelta(hours=wait_hours)).isoformat()
                conn.execute('''
                    UPDATE tracked_tracks
                    SET status = ?, attempts = ?, last_attempt_at = ?, next_retry_at = ?,
                        last_error = ?, updated_at = ?
                    WHERE id = ?
                ''', (
                    'DEAD' if dead else 'NEW', attempts, now.isoformat(), next_retry_at,
                    error[:500], now.isoformat(), track_id
                ))
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to record a failed attempt for track id={track_id}: {e}")
            return

        name = f"'{row['artist']} - {row['title']}'"
        if dead:
            logger.error(f"Giving up on {name} after {attempts} failed attempts: {error}")
        else:
            logger.warning(
                f"Fallback download failed for {name} (attempt {attempts} of {max_attempts}). "
                f"Next try in {wait_hours} h."
            )

    def postpone(self, track_id: int, error: str) -> None:
        """
        Schedule a track for the next hour without counting an attempt.

        Args:
            track_id: Primary key ID
            error: What went wrong, for the operator
        """
        if self.dry_run:
            logger.info("[DRY RUN] Not postponing the tracked track")
            return

        now = datetime.now(timezone.utc)
        try:
            with self.db.get_connection() as conn:
                conn.execute('''
                    UPDATE tracked_tracks
                    SET last_attempt_at = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                ''', (
                    now.isoformat(), (now + timedelta(hours=1)).isoformat(),
                    error[:500], now.isoformat(), track_id
                ))
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"Failed to postpone track id={track_id}: {e}")

    def retry_dead_tracks(self) -> int:
        """
        Queue every given-up track again, with its attempts reset.

        Returns:
            Number of tracks queued, or that would be in a dry run
        """
        try:
            with self.db.get_connection() as conn:
                if self.dry_run:
                    row = conn.execute("SELECT COUNT(*) FROM tracked_tracks WHERE status = 'DEAD'")
                    return int(row.fetchone()[0])
                cursor = conn.execute('''
                    UPDATE tracked_tracks
                    SET status = 'NEW', attempts = 0, next_retry_at = NULL, updated_at = ?
                    WHERE status = 'DEAD'
                ''', (self._now_iso(),))
                conn.commit()
                return cursor.rowcount
        except sqlite3.Error as e:
            logger.error(f"Failed to queue the given-up tracks again: {e}")
            return 0

    def mark_tracked_track_completed(
        self,
        track_id: Optional[int] = None,
        recording_mbid: Optional[str] = None,
        artist: Optional[str] = None,
        title: Optional[str] = None
    ) -> bool:
        """
        Mark a tracked track as completed.

        The identifiers are tried in this order, and the natural key comes before
        the MBID on purpose: two rows may legitimately share one ``recording_mbid``
        (the unique index is on artist + title, and an MBID is an attribute), so a
        caller that supplies artist + title must not have the other row completed
        as well. The MBID is the fallback for the callers that have nothing else.

        Args:
            track_id: Primary key ID (prioritized)
            artist: Artist name (second priority, requires title)
            title: Track title (second priority, requires artist)
            recording_mbid: MusicBrainz recording ID (third priority: it can be
                shared by several tracked tracks)
            
        Returns:
            True if successfully updated, False otherwise
        """
        if not (track_id or recording_mbid or (artist and title)):
            logger.warning("mark_tracked_track_completed: No identifier provided")
            return False

        if self.dry_run:
            logger.info("[DRY RUN] Not marking the tracked track as completed")
            return True

        try:
            with self.db.get_connection() as conn:
                cursor = conn.cursor()
                now = self._now_iso()
                
                if track_id:
                    cursor.execute('''
                        UPDATE tracked_tracks 
                        SET status = "COMPLETED", updated_at = ? 
                        WHERE id = ?
                    ''', (now, track_id))
                elif artist and title:
                    cursor.execute('''
                        UPDATE tracked_tracks 
                        SET status = "COMPLETED", updated_at = ? 
                        WHERE artist = ? COLLATE NOCASE AND title = ? COLLATE NOCASE
                    ''', (now, artist, title))
                else:
                    cursor.execute('''
                        UPDATE tracked_tracks 
                        SET status = "COMPLETED", updated_at = ? 
                        WHERE recording_mbid = ?
                    ''', (now, recording_mbid))
                
                conn.commit()
                affected = cursor.rowcount
                if affected > 0:
                    logger.debug(f"Marked {affected} track(s) as completed")
                return affected > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to mark tracked track as completed: {e}")
            return False
