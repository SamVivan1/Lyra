"""
ListenBrainz API client with full recording_mbid support.

Provides methods to fetch recommendations and resolve metadata.
"""

import logging
from typing import List, NamedTuple, Optional, Tuple

from ..config import Config
from .base import BaseAPIClient
from .musicbrainz import MusicBrainzClient

logger = logging.getLogger(__name__)

# The MBIDs travel in the URL, which must not grow too long.
METADATA_BATCH_SIZE = 50


class CreditedArtist(NamedTuple):
    """An artist credited on a recording."""

    name: str
    mbid: Optional[str]


class Recommendation(NamedTuple):
    """A recommended recording. The first credited artist is the main one."""

    recording_mbid: str
    title: str
    artists: Tuple[CreditedArtist, ...]


class ListenBrainzClient(BaseAPIClient):
    """
    ListenBrainz API client for fetching music recommendations.
    
    Fetches recommendation data with recording MBIDs and resolves
    artist/track information in batches.
    """

    def __init__(
        self,
        username: Optional[str] = None,
        token: Optional[str] = None,
        base_url: str = Config.LISTENBRAINZ_API_URL,
        rate_limit_delay: float = Config.API_RATE_LIMIT_DELAY
    ):
        """
        Initialize ListenBrainzClient.
        
        Args:
            username: ListenBrainz username
            token: ListenBrainz API token
            base_url: API base URL
            rate_limit_delay: Rate limit delay in seconds
        """
        self.username = username or Config.LISTENBRAINZ_USERNAME
        self.token = token or Config.LISTENBRAINZ_API_TOKEN
        
        headers = {
            "Accept": "application/json",
            "User-Agent": "Lyra/1.0 (Music Automation)"
        }
        if self.token:
            headers["Authorization"] = f"Token {self.token}"
        
        super().__init__(base_url, headers=headers, rate_limit_delay=rate_limit_delay)
        self.musicbrainz = MusicBrainzClient()

    def get_recommended_recording_mbids(
        self,
        count: int = 10,
        offset: int = 0
    ) -> List[str]:
        """
        Fetch recommended recording MBIDs from ListenBrainz.
        
        Args:
            count: Number of recommendations to fetch
            offset: Offset for pagination
            
        Returns:
            List of recording MBIDs

        Raises:
            APIError: When ListenBrainz cannot be asked
        """
        if not self.username:
            logger.error("ListenBrainz username not configured")
            return []

        url = f"/cf/recommendation/user/{self.username}/recording"
        params = {"count": count, "offset": offset}
        
        logger.debug(f"Fetching {count} recording recommendations from ListenBrainz")
        
        response = self._get(url, params=params)
        if not response or not response.get("payload"):
            logger.info("ListenBrainz returned empty payload")
            return []

        mbids = [
            item.get("recording_mbid")
            for item in response["payload"].get("mbids", [])
            if item.get("recording_mbid")
        ]
        logger.debug(f"Fetched {len(mbids)} recording MBIDs")
        return mbids

    def get_recommendations(self) -> List[Recommendation]:
        """
        Fetch the recommended recordings with their title and credited artists.

        The titles and artists come from ListenBrainz too, which answers for many
        recordings at once. MusicBrainz answers for one at a time and is often
        busy, so asking it lost recommendations and took minutes.

        Returns:
            One entry per recording, whatever the number of artists on it

        Raises:
            APIError: When ListenBrainz cannot be asked
        """
        mbids = self.get_recommended_recording_mbids(Config.RECOMMENDATIONS_PER_RUN)
        recommendations = []
        for start in range(0, len(mbids), METADATA_BATCH_SIZE):
            batch = mbids[start:start + METADATA_BATCH_SIZE]
            found = self._get(
                "/metadata/recording/", params={"recording_mbids": ",".join(batch), "inc": "artist"}
            ) or {}
            for mbid in batch:
                metadata = found.get(mbid) or {}
                title = (metadata.get("recording") or {}).get("name")
                artists = tuple(
                    CreditedArtist(artist["name"], artist.get("artist_mbid"))
                    for artist in (metadata.get("artist") or {}).get("artists") or []
                    if artist.get("name")
                )
                if title and artists:
                    recommendations.append(Recommendation(mbid, title, artists))
                else:
                    logger.warning(f"ListenBrainz does not know recording {mbid}; skipping it")

        if not recommendations:
            logger.info("No recommendations found")
        return recommendations
