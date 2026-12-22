"""
Lidarr API client for artist management.

Provides artist search, addition, and monitoring capabilities.
"""

import logging
from typing import Any, Collection, Dict, List, NamedTuple, Optional

from ..config import Config
from .base import APIError, BaseAPIClient

logger = logging.getLogger(__name__)

QUEUE_PAGE_SIZE = 200

# Lidarr asks its metadata server while it answers, which can take a while.
LIDARR_TIMEOUT_S = 30

# Queue items that will not bring the album any more.
FAILED_QUEUE_STATES = ("downloadFailed", "downloadFailedPending", "importFailed", "ignored")


class QueuedTrack(NamedTuple):
    """A track of an album that Lidarr is downloading."""

    artist: str
    title: str
    recording_mbid: Optional[str]


class LidarrClient(BaseAPIClient):
    """
    Lidarr API client for artist management.
    
    Handles artist search, addition to library, and missing content monitoring.
    """

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        rate_limit_delay: float = Config.API_RATE_LIMIT_DELAY
    ):
        """
        Initialize LidarrClient.
        
        Args:
            url: Lidarr base URL
            api_key: Lidarr API key
            rate_limit_delay: Rate limit delay in seconds
        """
        self.url = (url or Config.LIDARR_URL).rstrip("/")
        self.api_key = api_key or Config.LIDARR_API_KEY
        
        headers: Dict[str, str] = {
            # An unset key becomes an empty header rather than None, which
            # requests rejects outright; Config.validate() refuses to start
            # without a key, so this only affects clients built by hand.
            "X-Api-Key": self.api_key or "",
            "Accept": "application/json"
        }
        
        super().__init__(self.url, headers=headers, rate_limit_delay=rate_limit_delay,
                         timeout=LIDARR_TIMEOUT_S)

    def get_existing_artists(self) -> Dict[str, str]:
        """
        Retrieve all artists currently in Lidarr.
        
        Returns:
            Artist names by MusicBrainz artist ID

        Raises:
            APIError: When Lidarr cannot be asked; an empty list would mean
                that every artist is new
        """
        logger.info("Fetching existing artists from Lidarr")
        data = self._get("/api/v1/artist")
        
        if not isinstance(data, list):
            raise APIError("Unexpected response format from Lidarr on GET /api/v1/artist")
        
        return {
            artist["foreignArtistId"]: artist["artistName"]
            for artist in data if artist.get("foreignArtistId") and artist.get("artistName")
        }

    def check_settings(self) -> None:
        """
        Compare the settings an artist is added with to what Lidarr has.

        Lidarr answers a wrong root folder or profile with the same status as an
        artist it refuses. Unchecked, no artist would ever be added, and nothing
        but the log would say so.

        Raises:
            APIError: When Lidarr does not know one of them, or cannot be asked
        """
        problems = []
        folders = [str(item.get("path") or "") for item in self._get("/api/v1/rootfolder") or []]
        if Config.LIDARR_ROOT_FOLDER_PATH.rstrip("/\\") not in [path.rstrip("/\\") for path in folders]:
            problems.append(
                f"LIDARR_ROOT_FOLDER_PATH={Config.LIDARR_ROOT_FOLDER_PATH} (Lidarr has {', '.join(folders) or 'none'})"
            )
        for setting, wanted, endpoint in (
            ("QUALITY_PROFILE_ID", Config.QUALITY_PROFILE_ID, "/api/v1/qualityprofile"),
            ("METADATA_PROFILE_ID", Config.METADATA_PROFILE_ID, "/api/v1/metadataprofile"),
        ):
            profiles = {item.get("id"): item.get("name") for item in self._get(endpoint) or []}
            if wanted not in profiles:
                known = ", ".join(f"{number} = {name}" for number, name in profiles.items())
                problems.append(f"{setting}={wanted} (Lidarr has {known or 'none'})")
        if problems:
            raise APIError(f"Lidarr does not know these settings: {'; '.join(problems)}")

    def get_queued_tracks(self, artists: Collection[str]) -> List[QueuedTrack]:
        """
        List the tracks of the albums Lidarr is downloading right now.

        The queue names albums, not tracks, so the track list of each album is
        asked for. That is one request per album, so only the albums of the
        artists in question are looked at.

        Args:
            artists: Artist names to look for, in any case

        Returns:
            The tracks of every queued album by one of these artists

        Raises:
            APIError: When Lidarr cannot be asked
        """
        wanted = {name.casefold() for name in artists}
        albums = {}
        for item in self._get_queue():
            artist = (item.get("artist") or {}).get("artistName") or ""
            if (
                item.get("albumId")
                and artist.casefold() in wanted
                and item.get("trackedDownloadState") not in FAILED_QUEUE_STATES
            ):
                albums[item["albumId"]] = artist

        return [
            QueuedTrack(artist, track.get("title") or "", track.get("foreignRecordingId"))
            for album_id, artist in albums.items()
            for track in self._get("/api/v1/track", params={"albumId": album_id}) or []
        ]

    def _get_queue(self) -> List[Dict[str, Any]]:
        """Read every page of the download queue."""
        items: List[Dict[str, Any]] = []
        page = 1
        while True:
            data = self._get("/api/v1/queue", params={
                "page": page, "pageSize": QUEUE_PAGE_SIZE, "includeArtist": "true"
            })
            if not isinstance(data, dict):
                raise APIError("Unexpected response format from Lidarr on GET /api/v1/queue")
            records = data.get("records") or []
            items += records
            if not records or len(items) >= data.get("totalRecords", 0):
                return items
            page += 1

    def add_artist(self, artist_name: str, artist_mbid: Optional[str] = None) -> Optional[str]:
        """
        Add a new artist to Lidarr.

        With an MBID, Lidarr is asked for exactly that artist, so two artists
        with the same name are not confused. Either way only a result with the
        requested MBID or name (ignoring case) is added: the lookup by name is
        fuzzy, and adding the wrong artist makes Lidarr search for that artist's
        whole discography.

        Args:
            artist_name: Name of artist to add
            artist_mbid: MusicBrainz artist ID (optional)

        Returns:
            The name Lidarr gives the artist when it was added, None if Lidarr
            does not know the artist or refuses it, which asking again will not
            change

        Raises:
            APIError: When Lidarr or its metadata server failed; a later try may work
        """
        logger.info(f"Searching Lidarr for artist: {artist_name}")
        term = f"lidarr:{artist_mbid}" if artist_mbid else artist_name
        search_results = self._get("/api/v1/artist/lookup", params={"term": term})

        if not search_results or not isinstance(search_results, list):
            logger.warning(f"Artist '{artist_name}' not found in Lidarr search")
            return None

        wanted = artist_name.strip().casefold()
        best_match = next(
            (
                result for result in search_results
                if (artist_mbid and result.get("foreignArtistId") == artist_mbid)
                or (result.get("artistName") or "").strip().casefold() == wanted
            ),
            None
        )
        if best_match is None:
            logger.warning(
                f"Lidarr search for '{artist_name}' returned no artist with that name "
                f"(first result: '{search_results[0].get('artistName')}'); not adding any"
            )
            return None

        payload = best_match.copy()
        payload.update({
            "qualityProfileId": Config.QUALITY_PROFILE_ID,
            "metadataProfileId": Config.METADATA_PROFILE_ID,
            "rootFolderPath": Config.LIDARR_ROOT_FOLDER_PATH,
            "monitored": True,
            "addOptions": {
                "searchForMissingAlbums": True,
                "monitor": "all"
            }
        })
        
        logger.info(f"Adding artist '{best_match.get('artistName')}' to Lidarr")
        try:
            self._post("/api/v1/artist", payload)
        except APIError as e:
            if e.status != 400:
                raise
            logger.error(str(e))
            return None
        logger.info(f"Successfully added artist '{best_match.get('artistName')}'")
        return str(best_match.get('artistName') or artist_name)
