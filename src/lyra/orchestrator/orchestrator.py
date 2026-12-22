"""
Main application orchestrator.

Coordinates artist addition, track tracking, and fallback downloads.
"""

import logging
from typing import Optional, Set

from ..api import LidarrClient, ListenBrainzClient
from ..api.base import APIError
from ..api.listenbrainz import CreditedArtist
from ..config import Config
from ..database.connection import DatabaseConnection
from ..database.state import StateManager
from ..database.track_manager import TrackStateManager
from ..downloader import FallbackOrchestrator

logger = logging.getLogger(__name__)


class ApplicationOrchestrator:
    """
    Main application orchestrator.
    
    Coordinates:
    - Fetching recommendations from ListenBrainz
    - Adding artists to Lidarr
    - Tracking recommended tracks for fallback
    - Running fallback downloads
    """

    def __init__(
        self,
        db_connection: Optional[DatabaseConnection] = None,
        state_manager: Optional[StateManager] = None,
        dry_run: bool = False
    ):
        """
        Initialize ApplicationOrchestrator.

        The dry-run flag is handed to every store this orchestrator writes
        through, so the decision is made once here instead of at each call site.

        Args:
            db_connection: DatabaseConnection instance
            state_manager: StateManager instance. An injected store may not be
                wet while this orchestrator is dry.
            dry_run: If True, no row is written and no artist is posted to Lidarr

        Raises:
            ValueError: If ``dry_run=True`` is combined with an injected
                StateManager whose own ``dry_run`` is False. A dry orchestrator
                would then write through a wet store, which is the hole this
                flag exists to close; refusing the pair here means no method
                has to compensate for it.
        """
        self.db = db_connection or DatabaseConnection()

        if (
            state_manager is not None
            and dry_run
            and getattr(state_manager, "dry_run", False) is not True
        ):
            raise ValueError(
                "ApplicationOrchestrator(dry_run=True) was given a "
                "state_manager with dry_run=False: the orchestrator would "
                "write through a wet store. Build the StateManager with "
                "dry_run=True, or leave state_manager out so the orchestrator "
                "builds a dry one."
            )

        self.dry_run = dry_run
        self.state_manager = state_manager or StateManager(self.db, dry_run=self.dry_run)

        self.lb_client = ListenBrainzClient()
        self.lidarr_client = LidarrClient()
        self.track_manager = TrackStateManager(self.db, dry_run=self.dry_run)
        self.fallback_orchestrator = FallbackOrchestrator(self.state_manager)
        # Artists of the current run whose state in Lidarr is not known yet.
        self.held_artists: Set[str] = set()

    def _add_artist_to_lidarr(self, artist: CreditedArtist, dry_run: bool) -> Optional[str]:
        """
        Add one artist to Lidarr, or report the add a dry run would make.

        A dry run must not reach Lidarr: adding an artist is a POST to a system
        outside this one, and no later step can undo it.

        Args:
            artist: Artist to add
            dry_run: If True, log the intended add and stop

        Returns:
            The artist's name in Lidarr if it was added, or would have been
        """
        if dry_run:
            logger.info(f"[DRY RUN] would add '{artist.name}' to Lidarr")
            return artist.name
        return self.lidarr_client.add_artist(artist.name, artist_mbid=artist.mbid)

    def add_artists_from_recommendations(
        self,
        limit: int = Config.MAX_ARTISTS_PER_RUN,
        dry_run: bool = False
    ) -> int:
        """
        Add recommended artists to Lidarr and track their recommended tracks.

        One code path serves both modes. The stores decide what happens to a
        write: they are dry whenever this orchestrator is, and the constructor
        refuses the opposite pair. The call-level flag can therefore only gate
        the POST to Lidarr, which no store can intercept.

        Args:
            limit: Maximum number of artists to add per run, further
                limited by what ``MAX_ARTISTS_PER_DAY`` leaves
            dry_run: If True, don't post to Lidarr (or-ed with the
                orchestrator's own flag; the stores own every other write)
            
        Returns:
            Number of artists successfully added

        Raises:
            APIError: When ListenBrainz or Lidarr cannot be asked. Nothing is
                tracked then; the recommendations are still there next time.
        """
        dry_run = dry_run or self.dry_run
        self.held_artists = set()

        logger.info("Starting artist addition from ListenBrainz recommendations...")
        
        try:
            Config.validate()
        except ValueError as e:
            logger.error(f"Configuration error: {e}")
            return 0

        recommendations = self.lb_client.get_recommendations()
        if not recommendations:
            logger.info("No recommendations found from ListenBrainz")
            return 0

        # A recording credits an artist under any name ("Kenshi Yonezu"), and
        # Lidarr has one ("米津玄師"). Its name is the one the library uses.
        lidarr_names = self.lidarr_client.get_existing_artists()
        self.lidarr_client.check_settings()
        known_artists = {name.lower() for name in lidarr_names.values()}
        known_artists |= {name.lower() for name in self.state_manager.get_tracked_artists()}

        if Config.MAX_ARTISTS_PER_DAY > 0:
            left_today = max(0, Config.MAX_ARTISTS_PER_DAY - self.state_manager.count_artists_added_today())
            if left_today < limit:
                logger.info(f"{left_today} of {Config.MAX_ARTISTS_PER_DAY} artists per day left")
                limit = left_today

        added_count = 0
        for recommendation in recommendations:
            title = recommendation.title
            main = recommendation.artists[0]
            if main.name.lower() == "various artists":
                continue
            # A new artist waits for a later run, and its track with it. The
            # tracks of known artists go on: they cost Lidarr nothing.
            if (
                added_count >= limit
                and main.mbid not in lidarr_names
                and main.name.lower() not in known_artists
            ):
                logger.debug(f"Limit of new artists reached; '{main.name}' waits")
                continue

            for artist in recommendation.artists:
                if artist.mbid in lidarr_names or artist.name.lower() in known_artists:
                    logger.debug(f"Artist '{artist.name}' already in Lidarr or tracked")
                    continue
                if added_count >= limit:
                    break

                logger.info(f"Adding new artist: {artist.name}")
                # Known from here on even if the add fails: once per run is enough.
                known_artists.add(artist.name.lower())
                try:
                    added = self._add_artist_to_lidarr(artist, dry_run)
                except APIError as e:
                    logger.error(f"Could not add '{artist.name}' to Lidarr, trying again next run: {e}")
                    self.held_artists.add(artist.name)
                    continue
                if added:
                    if artist.mbid:
                        lidarr_names[artist.mbid] = added
                    self.held_artists.add(added)
                    self.state_manager.add_artist(
                        added,
                        recommended_tracks=[r.title for r in recommendations if artist in r.artists]
                    )
                    added_count += 1

            # One recording is one track, tracked under its main artist. Tracking
            # it under every credited artist downloaded a collaboration twice.
            main_artist = lidarr_names.get(main.mbid or "", main.name)
            if self.state_manager.track_exists(
                artist=main_artist, title=title, recording_mbid=recommendation.recording_mbid
            ):
                logger.debug(f"Track '{main_artist} - {title}' already exists locally")
                continue

            self.track_manager.add_tracked_track(
                recommendation.recording_mbid, main_artist, title, source='listenbrainz'
            )

        logger.info(
            f"Finished: added {added_count} artists, "
            f"tracking recommended tracks"
        )
        return added_count

    def run_fallback(self, dry_run: bool = False) -> bool:
        """
        Execute fallback download orchestration.
        
        Args:
            dry_run: If True, don't perform actual downloads

        Returns:
            False when an outage stopped the run, see FallbackOrchestrator

        Raises:
            APIError: When Lidarr cannot be asked what it is downloading
        """
        self.fallback_orchestrator.lidarr_client = self.lidarr_client
        self.fallback_orchestrator.musicbrainz_client = self.lb_client.musicbrainz
        return self.fallback_orchestrator.run_fallback(
            dry_run=dry_run or self.dry_run, held_artists=self.held_artists
        )

    def ensure_library_indexed(self, force_rescan: bool = False) -> None:
        """
        Ensure music library is indexed in database.
        
        Args:
            force_rescan: Force complete rescan and reindex
        """
        self.state_manager.ensure_library_indexed(force_rescan=force_rescan)
