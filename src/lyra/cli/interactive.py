"""
Interactive downloader CLI.

The flow of the manual mode: find a track, check its tags, download it. How it
looks is up to ``io`` and ``views``.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from ..api import MusicBrainzClient
from ..downloader import Downloader
from .db_integration import CLIDatabaseIntegration
from .io import InteractiveIO, create_io
from .views import METADATA_FIELDS, HomeView, MessageView, ResultsView, ReviewView, clean, count

logger = logging.getLogger(__name__)

SEARCH_LIMIT = 8

# Where the flow goes after a track is dealt with.
AGAIN = "again"
BACK = "back"
MENU = "menu"


def _check_required(value: str) -> Union[bool, str]:
    return True if value.strip() else "This cannot be empty"


def _check_track_number(value: str) -> Union[bool, str]:
    value = value.strip()
    return True if not value or (value.isdecimal() and int(value) > 0) else "Use a number, such as 7"


def _check_date(value: str) -> Union[bool, str]:
    value = value.strip()
    return True if not value or re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", value) else "Use 1965 or 1965-06-01"


def _check_url(value: str) -> Union[bool, str]:
    # Also keeps a value that starts with "-" from reaching yt-dlp as an option.
    value = value.strip()
    return True if not value or re.match(r"https?://\S+$", value) else "A link starts with http:// or https://"


VALIDATORS = {
    "artist": _check_required,
    "title": _check_required,
    "track_number": _check_track_number,
    "release_date": _check_date,
}


class InteractiveDownloader:
    """
    Interactive CLI for manual track downloads.

    Provides the flow for:
    - YouTube search and download
    - Direct URL download
    - Metadata review and correction
    - Database integration
    """

    def __init__(
        self,
        downloader: Optional[Downloader] = None,
        db_integration: Optional[CLIDatabaseIntegration] = None,
        io: Optional[InteractiveIO] = None,
        dry_run: bool = False
    ):
        """
        Initialize InteractiveDownloader.

        Every collaborator that touches the network, the database or the
        terminal can be injected, so a test exercises the real class without
        them. The arguments are keyword-friendly on purpose: the CLI passes the
        database integration it has already initialised.

        Args:
            downloader: Downloader instance. Creates one if None, carrying the
                dry-run flag so a simulation reaches no subprocess.
            db_integration: CLIDatabaseIntegration instance. Creates one if None.
            io: Terminal interface. Chosen to fit the terminal if None.
            dry_run: If True, nothing is downloaded, tagged or recorded
        """
        self.dry_run = dry_run
        self.io = io if io is not None else create_io()
        self.downloader = (
            downloader if downloader is not None else Downloader(dry_run=dry_run)
        )
        self.musicbrainz_client = MusicBrainzClient()
        self.db_integration = (
            db_integration if db_integration is not None
            else CLIDatabaseIntegration(dry_run=dry_run)
        )
        self.saved: List[str] = []

    def _parse_artist_title_from_label(
        self,
        label: str,
        uploader: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Parse artist and title from YouTube video title.
        
        Args:
            label: Video title
            uploader: Video uploader name (optional)
            
        Returns:
            Tuple of (artist, title) or (None, None)
        """
        label = label.strip()
        for delim in [" - ", " – ", " — "]:
            if delim in label:
                left, right = (self._clean_label_text(part) for part in label.split(delim, 1))
                return left, right
        return None, None

    @staticmethod
    def _clean_label_text(text: str) -> str:
        """Remove common suffixes from video title."""
        if not text:
            return text
        
        cleaned = re.sub(r"\([^)]*\)", "", text)
        
        for suffix in [
            'official lyric video',
            'official video',
            'official audio',
            'lyrics',
            'lyric video'
        ]:
            cleaned = cleaned.replace(suffix, '')
        
        return ' '.join(cleaned.split()).strip()

    def _guess_artist_title(self, video: Dict[str, Any]) -> Tuple[str, str]:
        """Artist and title of a video, from its title or else from its channel."""
        artist, title = self._parse_artist_title_from_label(
            video.get("title") or "", video.get("uploader")
        )
        if artist and title:
            return artist, title
        return video.get("uploader") or "Unknown Artist", video.get("title") or "Unknown Title"

    def _lookup_metadata(self, artist: str, title: str) -> Dict[str, Any]:
        """Tags for a track, completed from MusicBrainz where it knows the track."""
        metadata: Dict[str, Any] = {
            "artist": artist,
            "title": title,
            "album": None,
            "track_number": None,
            "album_artist": None,
            "year": None,
            "release_date": None,
            "matched": False
        }

        try:
            mb_data = self.musicbrainz_client.get_best_release_metadata(artist, title)
            if mb_data:
                metadata["matched"] = True
                metadata["artist"] = mb_data.get("album_artist") or metadata["artist"]
                metadata["title"] = mb_data.get("recording_title") or metadata["title"]
                metadata["album"] = mb_data.get("album")
                metadata["track_number"] = mb_data.get("track_position")
                metadata["album_artist"] = mb_data.get("album_artist")
                metadata["year"] = mb_data.get("year")
                metadata["release_date"] = mb_data.get("release_date")
        except Exception as e:
            logger.debug(f"MusicBrainz metadata lookup failed: {e}")

        return metadata

    def run(self) -> None:
        """Run the interactive downloader until the operator quits."""
        self.io.open(self.dry_run)
        try:
            while True:
                choice = self.io.pick(self._home())
                if choice == 0:
                    self._search_and_download()
                elif choice == 1:
                    self._download_from_url()
                else:
                    break
        except (KeyboardInterrupt, EOFError):
            # Ctrl-C at a menu, or the end of piped input: both mean "leave".
            pass
        finally:
            self.io.close(self._farewell())

    def _home(self) -> HomeView:
        library = self.downloader.library_path
        warning = None
        if not library.is_dir():
            warning = f"The library folder {library} does not exist yet. The first download creates it."
        return HomeView(self.db_integration.library_overview(), warning)

    def _farewell(self) -> List[str]:
        if not self.saved:
            return []
        return [f"Saved {count(len(self.saved), 'track')}:", *(f"  {path}" for path in self.saved)]

    def _search_and_download(self) -> None:
        """Interactive YouTube search and download."""
        query = ""
        while True:
            answer = self.io.ask(
                "search YouTube", "Artist and song together work best.", "Search for",
                default=query, example="Nina Simone Feeling Good"
            )
            if not answer:
                return
            query = answer

            try:
                with self.io.wait("search YouTube", f"Searching for {query}"):
                    results = self.downloader.get_search_results(query, limit=SEARCH_LIMIT)
            except KeyboardInterrupt:
                continue

            if not results:
                if self._report_problem("Nothing found", "The search failed", "Search again") == MENU:
                    return
                continue

            for result in results:
                for name in ("title", "uploader", "duration"):
                    result[name] = clean(result.get(name))
            next_step = self._choose_result(query, results)
            if next_step == MENU:
                return
            if next_step == AGAIN:
                query = ""

    def _choose_result(self, query: str, results: List[Dict[str, Any]]) -> str:
        """Offer the results until one is dealt with, returning where to go next."""
        selected = 0
        while True:
            owned = [
                self.db_integration.in_library(*self._guess_artist_title(result))
                for result in results
            ]
            choice = self.io.pick(ResultsView(query, results, owned), start=selected)
            if choice is None:
                return BACK
            if not isinstance(choice, int):
                return AGAIN
            selected = choice
            next_step = self._review_and_download(results[choice]["url"], results[choice])
            if next_step != BACK:
                return next_step

    def _download_from_url(self) -> None:
        """Download from user-provided URL."""
        url = ""
        while True:
            answer = self.io.ask(
                "paste a link", "Any site yt-dlp can read.", "Link", default=url,
                example="https://www.youtube.com/watch?v=...", validate=_check_url
            )
            if not answer:
                return
            url = answer

            try:
                with self.io.wait("paste a link", "Reading the link"):
                    info = self.downloader.get_video_info(url)
            except KeyboardInterrupt:
                continue

            if not info:
                if self._report_problem("Nothing found", "Could not read this link", "Try another link") == MENU:
                    return
                continue

            for name in ("title", "uploader"):
                info[name] = clean(info.get(name))
            next_step = self._review_and_download(url, info)
            if next_step == MENU:
                return
            if next_step == AGAIN:
                url = ""

    def _report_problem(self, empty: str, failed: str, retry: str) -> str:
        """Tell an empty answer from a failed call, and ask what to do."""
        error = self.downloader.last_error
        message = MessageView(
            title="no result",
            tone="bad" if error else "plain",
            headline=failed if error else empty,
            details=self._explain_error() if error else ["Try fewer or other words."],
            options=[retry, "Back to the menu"]
        )
        self.io.announce(message)
        return AGAIN if self.io.pick(message) == 0 else MENU

    def _explain_error(self) -> List[str]:
        """The last yt-dlp error in a line or two."""
        lines = [clean(line) for line in (self.downloader.last_error or "").splitlines()]
        errors = [line for line in lines if line.startswith("ERROR:")] or [line for line in lines if line]
        details = [errors[-1].removeprefix("ERROR:").strip()] if errors else []
        if self.downloader.blocked:
            details.append(
                "YouTube refuses this address or the network is down. Wait a while, or add a cookies.txt."
            )
        return details

    def _review_and_download(self, url: str, video: Dict[str, Any]) -> str:
        """Check the tags with the operator, then download. Returns where to go next."""
        artist, title = self._guess_artist_title(video)
        try:
            with self.io.wait("check the details", "Looking up the track on MusicBrainz"):
                metadata = self._lookup_metadata(artist, title)
        except KeyboardInterrupt:
            return BACK

        source = video.get("title") or url
        if video.get("uploader"):
            source += f", by {video['uploader']}"

        selected = len(METADATA_FIELDS)
        while True:
            if not self._review(metadata, source, selected):
                return BACK
            message = self._download_with_metadata(url, metadata)
            choice = self.io.pick(message)
            option = message.options[choice] if isinstance(choice, int) else None
            if option == "Try again":
                continue
            return AGAIN if option == "Get another track" else MENU

    def _review(self, metadata: Dict[str, Any], source: str, selected: int) -> bool:
        """
        Let the operator correct the tags in place.

        Returns:
            True to download, False to go back
        """
        while True:
            artist, title = metadata["artist"], metadata["title"]
            view = ReviewView(
                metadata=metadata,
                target=self.downloader.target_path(artist, title, metadata.get("album")),
                source=source,
                owned=self.db_integration.in_library(artist, title)
            )
            choice = self.io.pick(view, start=selected)
            if not isinstance(choice, int):
                return False
            if choice == view.download_index:
                return True
            selected = choice
            self._edit_field(metadata, *METADATA_FIELDS[choice])

    def _edit_field(self, metadata: Dict[str, Any], name: str, label: str) -> None:
        """Ask for a new value of one tag and store it."""
        current = str(metadata.get(name) or "")
        value = self.io.ask(
            "check the details", f"{metadata['artist']} - {metadata['title']}", label,
            default=current, validate=VALIDATORS.get(name)
        )
        if value is None or value == current:
            return
        if name == "track_number":
            metadata[name] = int(value) if value else None
            return
        if name == "release_date":
            metadata["year"] = value[:4] or None
        if name == "artist" and metadata.get("album_artist") == metadata["artist"]:
            # They were one name, so a correction of one corrects the other.
            metadata["album_artist"] = value
        metadata[name] = value or None

    def _download_with_metadata(self, url: str, metadata: Dict[str, Any]) -> MessageView:
        return self._perform_download(
            url,
            metadata.get("artist") or "Unknown Artist",
            metadata.get("title") or "Unknown Title",
            album=metadata.get("album"),
            album_artist=metadata.get("album_artist"),
            year=metadata.get("year"),
            release_date=metadata.get("release_date"),
            track_number=metadata.get("track_number")
        )

    def _perform_download(
        self,
        url: str,
        artist: str,
        title: str,
        album: Optional[str] = None,
        album_artist: Optional[str] = None,
        year: Optional[str] = None,
        release_date: Optional[str] = None,
        track_number: Optional[int] = None
    ) -> MessageView:
        """
        Perform the actual download with metadata.

        Args:
            url: Download URL
            artist: Artist name
            title: Track title
            album: Optional album name
            album_artist: Optional album artist name
            year: Optional release year
            release_date: Optional release date
            track_number: Optional track number

        Returns:
            How it ended, with the options for what is next
        """
        name = f"{artist} - {title}"
        library = self.downloader.library_path
        if self.db_integration.library_is_missing(library) is True:
            message = self._ended("bad", "The library is missing", [
                f"None of the indexed files under {library} exists. Is the disk mounted?",
                "If you emptied the library on purpose, run lyra --rescan."
            ], retry=True)
            self.io.announce(message)
            return message

        try:
            with self.io.download("download", name) as on_progress:
                success = self.downloader.download_manual(
                    url,
                    artist,
                    title,
                    album=album,
                    album_artist=album_artist,
                    year=year,
                    release_date=release_date,
                    track_number=track_number,
                    dry_run=self.dry_run,
                    on_progress=on_progress
                )
        except KeyboardInterrupt:
            message = self._ended("plain", "Cancelled", [name], retry=True)
        else:
            message = self._conclude(success, artist, title, album)
        self.io.announce(message)
        return message

    def _conclude(self, success: bool, artist: str, title: str, album: Optional[str]) -> MessageView:
        """Record a finished download and say how it ended."""
        name = f"{artist} - {title}"
        if not success:
            return self._ended("bad", "Download failed", [name, *self._explain_error()], retry=True)

        if self.dry_run:
            # ``download_manual`` reports True for a simulated download, and
            # recording that would put a track in the library that is not on
            # disk. Say so plainly instead of claiming a download happened.
            return self._ended("plain", "DRY RUN: nothing was downloaded or recorded", [name])

        path = self.downloader.last_downloaded_path
        recorded = self.db_integration.record_manual_download(artist, title, album=album, file_path=path)
        if not path:
            return self._ended("plain", "Already in the library, so nothing was downloaded", [name])

        self.saved.append(path)
        details = [name, path]
        if not recorded:
            details.append("The file is there, but the database could not record it.")
        return self._ended("good", "Download successful", details)

    @staticmethod
    def _ended(tone: str, headline: str, details: List[str], retry: bool = False) -> MessageView:
        options = ["Get another track", "Back to the menu"]
        return MessageView(
            title="download", tone=tone, headline=headline, details=details,
            options=["Try again", *options] if retry else options
        )
