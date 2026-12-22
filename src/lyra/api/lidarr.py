"""
Lidarr API client for artist management.

Provides artist search, addition, and monitoring capabilities.
"""

import logging
from typing import Dict, List, Optional

from ..config import Config
from .base import BaseAPIClient

logger = logging.getLogger(__name__)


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
        
        super().__init__(self.url, headers=headers, rate_limit_delay=rate_limit_delay)

    def get_existing_artists(self) -> List[str]:
        """
        Retrieve all artists currently in Lidarr.
        
        Returns:
            List of artist names
        """
        logger.info("Fetching existing artists from Lidarr")
        data = self._get("/api/v1/artist")
        
        if data is None:
            return []
        
        if not isinstance(data, list):
            logger.warning("Unexpected response format from Lidarr")
            return []
        
        return [artist.get("artistName", "") for artist in data if artist.get("artistName")]

    def add_artist(self, artist_name: str, artist_mbid: Optional[str] = None) -> bool:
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
            True if successfully added, False otherwise
        """
        logger.info(f"Searching Lidarr for artist: {artist_name}")
        term = f"lidarr:{artist_mbid}" if artist_mbid else artist_name
        search_results = self._get("/api/v1/artist/lookup", params={"term": term})

        if not search_results or not isinstance(search_results, list):
            logger.warning(f"Artist '{artist_name}' not found in Lidarr search")
            return False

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
            return False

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
        result = self._post("/api/v1/artist", payload)
        
        if result:
            logger.info(f"Successfully added artist '{best_match.get('artistName')}'")
            return True
        return False

    def get_missing_artists(self) -> List[str]:
        """
        Get artists with missing content in Lidarr.
        
        Returns:
            List of artist names with missing albums/tracks
        """
        logger.info("Fetching missing content from Lidarr")
        data = self._get("/api/v1/wanted/missing", params={"pageSize": 1000})
        
        if data is None:
            return []
        
        records = data.get("records", [])
        missing_artists = set()
        
        for record in records:
            artist = record.get("artist", {})
            artist_name = artist.get("artistName")
            if artist_name:
                missing_artists.add(artist_name)
        
        return list(missing_artists)
