"""
MusicBrainz API client for metadata resolution.

Provides recording search and metadata extraction capabilities.
"""

import logging
import re
from typing import Any, Dict, List, Optional

from ..config import Config
from .base import APIError, BaseAPIClient

logger = logging.getLogger(__name__)


class MusicBrainzClient(BaseAPIClient):
    """
    MusicBrainz API client for metadata resolution.
    
    Searches recordings and extracts comprehensive release metadata.
    """

    def __init__(
        self,
        base_url: str = "https://musicbrainz.org/ws/2",
        rate_limit_delay: float = 1.0
    ):
        """
        Initialize MusicBrainzClient.
        
        Args:
            base_url: MusicBrainz API base URL
            rate_limit_delay: Rate limit delay (MusicBrainz requires slow requests)
        """
        headers = {
            "Accept": "application/json",
            "User-Agent": Config.user_agent()
        }
        super().__init__(base_url, headers=headers, rate_limit_delay=rate_limit_delay)

    def get_recording(self, recording_mbid: str) -> Optional[Dict[str, Any]]:
        """
        Look up one recording by its MBID.

        Args:
            recording_mbid: MusicBrainz recording ID

        Returns:
            Recording object with its artist credits

        Raises:
            APIError: When MusicBrainz cannot be asked or does not know the MBID
        """
        return self._get(
            f"/recording/{recording_mbid}", params={"fmt": "json", "inc": "artist-credits"}
        )

    def search_recording(
        self,
        artist: str,
        title: str,
        limit: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Search for recordings by artist and title.

        Both have to match: a hit for the title alone is another artist's song.
        Without a result the names are tried once more without parentheticals,
        which a video title is full of.

        Args:
            artist: Artist name
            title: Recording title
            limit: Maximum results
            
        Returns:
            List of recording objects from MusicBrainz
        """
        titles = self._normalize_search_terms(title)
        artists = self._normalize_search_terms(artist)
        if not titles or not artists:
            return []

        # The first of each is the name as given, the last the shortened one.
        for query in dict.fromkeys(
            f'recording:"{self._escape_query(t)}" AND artist:"{self._escape_query(a)}"'
            for t, a in ((titles[0], artists[0]), (titles[-1], artists[-1]))
        ):
            params = {
                "fmt": "json",
                "query": query,
                "limit": limit,
                "inc": "artist-credits+releases"
            }
            try:
                response = self._get("/recording", params=params)
                if response and response.get("recordings"):
                    return response["recordings"]
            except APIError as e:
                logger.warning(f"MusicBrainz search failed for query '{query}': {e}")
                return []

        return []

    def get_best_release_metadata(
        self,
        artist: str,
        title: str
    ) -> Optional[Dict[str, Any]]:
        """
        Get best release metadata for an artist/title combination.
        
        Args:
            artist: Artist name
            title: Track title
            
        Returns:
            Dictionary with album, year, release_date, etc. or None
        """
        recordings = self.search_recording(artist, title, limit=5)
        if not recordings:
            return None

        match = self._select_best_recording(artist, title, recordings)
        if not match:
            match = recordings[0]

        return self._extract_release_metadata(match)

    @staticmethod
    def _normalize_search_terms(text: Optional[str]) -> List[str]:
        """Normalize search terms by removing parentheticals."""
        if not text:
            return []
        
        cleaned = text.strip()
        stripped = MusicBrainzClient._strip_parenthetical(cleaned).strip()
        results = [cleaned]
        if stripped and stripped != cleaned:
            results.append(stripped)
        return list(dict.fromkeys(results))

    @staticmethod
    def _strip_parenthetical(text: str) -> str:
        """Remove parenthetical content from text."""
        return re.sub(r"\([^()]*\)", "", text).strip()

    @staticmethod
    def _escape_query(text: Optional[str]) -> str:
        """Escape the two characters that are special inside a quoted Lucene phrase."""
        if not text:
            return ""
        return text.replace("\\", "\\\\").replace('"', '\\"').strip()

    @staticmethod
    def _normalize(text: Optional[str]) -> str:
        """Normalize text for comparison."""
        if not text:
            return ""
        return text.lower().strip()

    def _select_best_recording(
        self,
        artist: str,
        title: str,
        recordings: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Select best matching recording from list."""
        title_norm = self._normalize(title)
        artist_norm = self._normalize(artist)

        for recording in recordings:
            if self._normalize(recording.get("title")) != title_norm:
                continue

            credits = recording.get("artist-credit", [])
            if any(
                self._normalize(self._artist_credit_name(ac)) == artist_norm
                for ac in credits
            ):
                return recording

        return None

    @staticmethod
    def _artist_credit_name(credit: Any) -> str:
        """Extract artist name from credit structure."""
        if isinstance(credit, dict):
            artist = credit.get("artist", {})
            return artist.get("name") or credit.get("name") or ""
        return str(credit or "")

    @staticmethod
    def _join_artist_credit(credits: Optional[List[Any]]) -> Optional[str]:
        """Join artist credits into single string."""
        if not credits:
            return None

        names = []
        for credit in credits:
            name = MusicBrainzClient._artist_credit_name(credit)
            if name:
                names.append(name)

        return ", ".join(names) if names else None

    @staticmethod
    def _extract_release_metadata(
        recording: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Extract metadata from recording object."""
        metadata = {
            "recording_mbid": recording.get("id"),
            "recording_title": recording.get("title"),
            "album": None,
            "album_artist": None,
            "year": None,
            "release_date": None,
            "track_position": None
        }

        releases = recording.get("releases", [])
        if not releases:
            return metadata

        releases = sorted(
            releases,
            key=lambda r: r.get("date") or "9999-99-99"
        )
        release = releases[0]

        metadata["album"] = release.get("title")
        release_date = release.get("date")
        metadata["release_date"] = release_date
        metadata["year"] = release_date.split("-")[0] if release_date else None
        metadata["album_artist"] = MusicBrainzClient._join_artist_credit(
            release.get("artist-credit") or recording.get("artist-credit", [])
        )

        # A search result lists only the matching track of each medium. Its place
        # is the medium's offset, because "number" is what the sleeve says ("A1").
        for medium in release.get("media", []):
            if medium.get("track") and medium.get("track-offset") is not None:
                metadata["track_position"] = medium["track-offset"] + 1
                break

        return metadata
