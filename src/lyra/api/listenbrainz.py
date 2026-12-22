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
    artist/track information via MusicBrainz.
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
        """
        if not self.username:
            logger.error("ListenBrainz username not configured")
            return []

        url = f"/cf/recommendation/user/{self.username}/recording"
        params = {"count": count, "offset": offset}
        
        logger.debug(f"Fetching {count} recording recommendations from ListenBrainz")
        
        try:
            response = self._get(url, params=params)
            if response is None:
                return []
            
            if not response.get("payload"):
                logger.info("ListenBrainz returned empty payload")
                return []
            
            mbids = [
                item.get("recording_mbid")
                for item in response["payload"].get("mbids", [])
                if item.get("recording_mbid")
            ]
            logger.debug(f"Fetched {len(mbids)} recording MBIDs")
            return mbids
        except Exception as e:
            logger.error(f"Error fetching recommendations: {e}")
            return []

    def get_recommendations(self) -> List[Recommendation]:
        """
        Fetch the recommended recordings with their title and credited artists.

        The titles and artists come from MusicBrainz, through the client that
        keeps its rate limit: it refuses requests that come faster, and a refused
        lookup drops that recommendation from this run.

        Returns:
            One entry per recording, whatever the number of artists on it
        """
        recommendations = []
        for mbid in self.get_recommended_recording_mbids():
            recording = self.musicbrainz.get_recording(mbid)
            if not recording:
                logger.warning(f"Could not resolve recording {mbid}; skipping it in this run")
                continue

            title = recording.get("title")
            artists = tuple(
                CreditedArtist(name, credit.get("artist", {}).get("id"))
                for credit in recording.get("artist-credit", [])
                if (name := credit.get("artist", {}).get("name") or credit.get("name"))
            )
            if title and artists:
                recommendations.append(Recommendation(mbid, title, artists))

        if not recommendations:
            logger.info("No recommendations found")
        return recommendations

    def get_top_tracks_for_artist(
        self,
        artist_name: str,
        limit: int = 5
    ) -> List[str]:
        """
        Fetch user's top tracks for a specific artist from listening history.
        
        Args:
            artist_name: Artist name
            limit: Maximum number of tracks to return
            
        Returns:
            List of track titles
        """
        if not self.username:
            logger.error("ListenBrainz username not configured")
            return []

        url = f"/user/{self.username}/listens"
        params = {"count": 100}
        
        logger.debug(f"Fetching listening history for artist '{artist_name}'")
        
        try:
            response = self._get(url, params=params)
            if not response:
                return []
            
            tracks = set()
            listens = response.get("payload", {}).get("listens", [])
            
            for listen in listens:
                track_meta = listen.get("track_metadata", {})
                current_artist = track_meta.get("artist_name")
                
                if current_artist and current_artist.lower() == artist_name.lower():
                    track_name = track_meta.get("track_name")
                    if track_name:
                        tracks.add(track_name)
                        if len(tracks) >= limit:
                            break
            
            return list(tracks)
        except Exception as e:
            logger.error(f"Error fetching listening history: {e}")
            return []
