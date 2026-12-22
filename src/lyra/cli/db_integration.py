"""
CLI database integration utilities.

Handles database updates from CLI operations.
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from ..database.connection import DatabaseConnection
from ..database.state import StateManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LibraryOverview:
    """What the home screen says about the library."""

    tracks: int = 0
    waiting: int = 0
    given_up: int = 0
    recent: List[Tuple[str, str]] = field(default_factory=list)


class CLIDatabaseIntegration:
    """
    Integrates CLI operations with database.
    
    Updates local library when user downloads tracks manually.
    """

    def __init__(
        self,
        state_manager: Optional[StateManager] = None,
        db_connection: Optional[DatabaseConnection] = None,
        dry_run: bool = False
    ):
        """
        Initialize CLIDatabaseIntegration.
        
        Args:
            state_manager: StateManager instance
            db_connection: DatabaseConnection instance
            dry_run: If True, the state manager it builds reports success and
                writes nothing, so a simulated download cannot enter the library.
                A state_manager injected together with dry_run=True must itself
                be dry; the contradiction is refused below.
        """
        if (
            state_manager is not None
            and dry_run
            and getattr(state_manager, "dry_run", False) is not True
        ):
            raise ValueError(
                "CLIDatabaseIntegration(dry_run=True) was given a state_manager "
                "with dry_run=False: it would record a simulated download in a "
                "wet store. Build the StateManager with dry_run=True, or leave "
                "state_manager out so the integration builds a dry one."
            )
        self.state_manager = state_manager or StateManager(db_connection, dry_run=dry_run)

    def record_manual_download(
        self,
        artist: str,
        title: str,
        album: Optional[str] = None,
        file_path: Optional[str] = None
    ) -> bool:
        """
        Record a manually downloaded track in the database.
        
        Args:
            artist: Artist name
            title: Track title
            album: Album name (optional)
            file_path: Path to downloaded file (optional)
            
        Returns:
            True if successfully recorded
        """
        logger.info(f"Recording manual download: '{artist} - {title}'")
        
        result = self.state_manager.add_local_track(
            artist,
            title,
            album=album,
            file_path=file_path,
            added_at=self.state_manager._now_iso()
        )
        # False means "refreshed a row that was already there"; only None is a failure.
        success = result is not None

        if success:
            logger.info(f"Recorded download in local library: '{artist} - {title}'")
        else:
            logger.warning(f"Failed to record download: '{artist} - {title}'")
        
        return success

    def library_overview(self, recent: int = 4) -> LibraryOverview:
        """
        Summarise the library and the download queue. Reads only.

        Args:
            recent: How many of the newest tracks to include

        Returns:
            The overview, empty when the database cannot be read: a summary
            must not stand between the operator and a download.
        """
        try:
            with self.state_manager.db.get_connection() as conn:
                tracks = conn.execute("SELECT COUNT(*) FROM local_library").fetchone()[0]
                queue = dict(
                    tuple(row) for row in
                    conn.execute("SELECT status, COUNT(*) FROM tracked_tracks GROUP BY status")
                )
                newest = conn.execute(
                    "SELECT artist, title FROM local_library ORDER BY added_at DESC, id DESC LIMIT ?",
                    (recent,)
                ).fetchall()
        except sqlite3.Error as e:
            logger.warning(f"Could not read the library overview: {e}")
            return LibraryOverview()
        return LibraryOverview(
            tracks=tracks,
            waiting=sum(n for status, n in queue.items() if status not in ("COMPLETED", "DEAD")),
            given_up=queue.get("DEAD", 0),
            recent=[(row["artist"], row["title"]) for row in newest]
        )

    def in_library(self, artist: str, title: str) -> bool:
        """Whether the library index already holds this track."""
        return self.state_manager.track_exists(artist=artist, title=title)

    def library_is_missing(self, root: Path) -> bool:
        """Whether every indexed file under this root is gone, as on an unmounted disk."""
        return self.state_manager.library_is_missing(root)
