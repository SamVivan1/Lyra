"""
Core audio downloader using yt-dlp.

Handles YouTube searches and downloads with metadata tagging.
"""

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..database.library_scanner import AUDIO_EXTENSIONS
from .metadata_handler import MetadataHandler

logger = logging.getLogger(__name__)

# Seconds a yt-dlp run may take before it is killed. Without a limit one stuck
# connection stops the whole service.
DOWNLOAD_TIMEOUT_S = 900
SEARCH_TIMEOUT_S = 120
INFO_TIMEOUT_S = 60

# yt-dlp errors that say nothing about the track: YouTube refuses this address,
# or the network is down.
BLOCKED_MARKERS = (
    "not a bot",
    "HTTP Error 429",
    "Failed to resolve",
    "Network is unreachable",
)


class Downloader:
    """
    Downloads audio files from YouTube using yt-dlp.
    
    Responsibilities:
    - YouTube search
    - Audio download and conversion to MP3
    - Metadata tagging
    - Library organization
    """

    def __init__(self, library_path: Optional[str] = None, dry_run: bool = False):
        """
        Initialize Downloader.

        Args:
            library_path: Path to music library (default: Config.LIBRARY_PATH)
            dry_run: If True, nothing is downloaded, tagged or written; the
                read-only yt-dlp calls still work so a simulation can reach the
                screen that offers the download
        """
        self.library_path = Path(library_path or self._resolve_library_root())
        # Downloads go to one root, but Lidarr may have put a track in any of them.
        self.search_paths = [self.library_path]
        if not library_path:
            self.search_paths += [
                path for path in map(Path, Config.library_paths()) if path != self.library_path
            ]
        self.metadata_handler = MetadataHandler()
        self.dry_run = dry_run
        self.last_downloaded_path: Optional[str] = None
        self.last_error: Optional[str] = None

    @property
    def blocked(self) -> bool:
        """Whether the last failure would have hit any other track as well."""
        return any(marker in (self.last_error or "") for marker in BLOCKED_MARKERS)

    def _resolve_library_root(self) -> str:
        """Resolve the actual library root from configuration."""
        library_paths = Config.library_paths()
        for path in library_paths:
            if os.path.exists(path):
                return path
        return library_paths[0] if library_paths else Config.DOWNLOAD_PATH

    def _track_exists(self, artist: str, track: str) -> bool:
        """
        Check if the track already exists as an audio file in any library root.

        Names are compared whole, never as substrings: "One" must not be
        satisfied by "Someone Else", because a match here completes the track
        without a download. The artist has to be a parent folder or a leading
        part of the file name, which covers ``Artist/Album/03 - Title.ext`` and
        ``Artist - Title.ext`` alike.

        Args:
            artist: Artist name
            track: Track name

        Returns:
            True if a file for exactly this artist and track was found
        """
        wanted_artist = self._comparable(artist)
        wanted_track = self._comparable(track)

        for root in self.search_paths:
            # Links are not followed, for the reason given in LibraryScanner.
            for folder, _subdirs, filenames in os.walk(root, followlinks=False):
                folder_names = [self._comparable(p) for p in Path(folder).relative_to(root).parts]
                for filename in filenames:
                    stem, extension = os.path.splitext(filename)
                    if extension.lower() not in AUDIO_EXTENSIONS:
                        continue
                    if wanted_track not in self._possible_titles(stem):
                        continue
                    leading_parts = [self._comparable(p) for p in stem.split(" - ")[:-1]]
                    if wanted_artist in folder_names or wanted_artist in leading_parts:
                        return True
        return False

    @staticmethod
    def _comparable(name: str) -> str:
        """
        Reduce a name to its letters and digits, for comparing it with a file name.

        Case and punctuation go, because every tool replaces the characters a
        filesystem forbids in its own way ("AC/DC" is "AC_DC" or "AC+DC" on
        disk). A name of punctuation only keeps a placeholder, never "".
        """
        return re.sub(r"[\W_]+", " ", name.casefold()).strip() or "_"

    @classmethod
    def _possible_titles(cls, stem: str) -> set[str]:
        """
        Every title a file name may stand for, in comparable form.

        "Artist - Album - 03 - Title" yields each trailing part, and a two-digit
        track number ("03 Title") is also read as a prefix rather than a word.
        """
        parts = stem.split(" - ")
        titles = {" - ".join(parts[start:]) for start in range(len(parts))}
        titles |= {re.sub(r"^(\d{1,2}-)?\d{2}[\s._-]+(?=.)", "", title) for title in titles}
        return {cls._comparable(title) for title in titles}

    def download_track(self, artist: str, track: str, dry_run: bool = False) -> bool:
        """
        Download track from YouTube (automated).
        
        Args:
            artist: Artist name
            track: Track name
            dry_run: If True, don't actually download (or-ed with the store flag)
            
        Returns:
            True if successfully downloaded or already exists
        """
        dry_run = dry_run or self.dry_run
        self.last_downloaded_path = None

        if self._track_exists(artist, track):
            logger.info(f"Track '{artist} - {track}' already exists. Skipping.")
            return True

        if dry_run:
            logger.info(f"[DRY RUN] Would download: '{artist} - {track}'")
            return True

        query = f"ytsearch1:{artist} {track} official audio"
        return self.download_manual(query, artist, track, dry_run=dry_run)

    def _get_yt_dlp_base_cmd(self) -> List[str]:
        """
        Get base yt-dlp command with cookies support if available.
        
        Returns:
            List starting with yt-dlp and optional cookie paths
        """
        cmd = ["yt-dlp"]
        cookies_paths = ["/app/data/cookies.txt", "data/cookies.txt", "cookies.txt"]
        
        for cookies_path in cookies_paths:
            if os.path.exists(cookies_path):
                cmd.extend(["--cookies", cookies_path])
                logger.debug(f"Using cookies from {cookies_path}")
                break
        
        return cmd

    def _safe_name(self, name: str) -> str:
        """
        Sanitize name for filesystem use.
        
        Args:
            name: Original name
            
        Returns:
            Sanitized name
        """
        return re.sub(r'[<>:"/\\|?*\n\r]+', '_', (name or '').strip())

    def _find_or_create_artist_folder(self, artist: str) -> str:
        """
        Find existing artist folder (case-insensitive) or create new.
        
        Args:
            artist: Artist name
            
        Returns:
            Path to artist folder
        """
        artist_safe = self._safe_name(artist)
        artist_lower = artist_safe.lower()
        
        self.library_path.mkdir(parents=True, exist_ok=True)
        
        for entry in self.library_path.iterdir():
            if entry.is_dir() and entry.name.lower() == artist_lower:
                return str(entry)
        
        new_folder = self.library_path / artist_safe
        new_folder.mkdir(parents=True, exist_ok=True)
        return str(new_folder)

    def _find_or_create_album_folder(self, artist: str, album: str) -> str:
        """
        Find or create album folder under artist folder.
        
        Args:
            artist: Artist name
            album: Album name
            
        Returns:
            Path to album folder
        """
        album_safe = self._safe_name(album or 'Unknown Album')
        artist_folder = self._find_or_create_artist_folder(artist)
        album_folder = os.path.join(artist_folder, album_safe)
        os.makedirs(album_folder, exist_ok=True)
        return album_folder

    def download_manual(
        self,
        query_or_url: str,
        artist: str,
        title: str,
        album: Optional[str] = None,
        album_artist: Optional[str] = None,
        year: Optional[str] = None,
        release_date: Optional[str] = None,
        track_number: Optional[int] = None,
        dry_run: bool = False
    ) -> bool:
        """
        Download from URL or query with metadata tagging.
        
        Args:
            query_or_url: YouTube URL or search query
            artist: Artist name
            title: Track title
            album: Album name (optional)
            album_artist: Album artist (optional)
            year: Release year (optional)
            release_date: Full release date (optional)
            track_number: Track number in album (optional)
            dry_run: If True, don't actually download (or-ed with the store flag)
            
        Returns:
            True if successful, False otherwise
        """
        dry_run = dry_run or self.dry_run
        # Cleared before any early return: a skipped track must not be recorded
        # with the file of the one before it.
        self.last_downloaded_path = None

        if self._track_exists(artist, title):
            logger.info(f"Track '{artist} - {title}' already exists. Skipping.")
            return True

        if dry_run:
            logger.info(f"[DRY RUN] Would download: '{artist} - {title}'")
            return True

        if album:
            output_folder = self._find_or_create_album_folder(artist, album)
        else:
            output_folder = self._find_or_create_artist_folder(artist)
        
        safe_title = self._safe_name(title)
        output_base = os.path.join(output_folder, safe_title)
        # yt-dlp reads "%" as the start of a template field, so a literal one is doubled.
        output_template = output_base.replace("%", "%%") + ".%(ext)s"
        expected_output_path = os.path.abspath(f"{output_base}.mp3")

        command = self._get_yt_dlp_base_cmd() + [
            "--extract-audio",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--embed-metadata",
            "--embed-thumbnail",
            "--output", output_template,
            "--print", "after_move:filepath",
            query_or_url
        ]
        
        logger.info(f"Downloading '{artist} - {title}' into {output_folder}")
        self.last_error = None
        existed_before = os.path.exists(expected_output_path)

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=True,
                timeout=DOWNLOAD_TIMEOUT_S
            )
            logger.debug(f"yt-dlp completed: {result.stdout}")

            # A search without results also exits 0, so only the file is proof.
            # yt-dlp reports where it is, because it may alter the name: it
            # expands "$HOME" in a title, for one.
            candidates = [expected_output_path, *result.stdout.splitlines()]
            actual_path = next((path for path in candidates if os.path.isfile(path)), None)
            if actual_path is None:
                self.last_error = result.stderr.strip() or "yt-dlp produced no file"
                logger.error(f"No file for '{artist} - {title}': {self.last_error}")
                return False

            self.metadata_handler.apply_metadata(
                actual_path,
                artist,
                title,
                album=album,
                album_artist=album_artist,
                year=year,
                release_date=release_date,
                track_number=track_number
            )

            self.last_downloaded_path = actual_path
            logger.info(f"Successfully downloaded '{artist} - {title}' to {actual_path}")
            return True
        except subprocess.CalledProcessError as e:
            self.last_error = (e.stderr or "").strip() or f"yt-dlp exited with code {e.returncode}"
            logger.error(f"yt-dlp failed: {self.last_error}")
            return False
        except subprocess.TimeoutExpired:
            self.last_error = f"yt-dlp timed out after {DOWNLOAD_TIMEOUT_S} s"
            logger.error(f"{self.last_error} for '{artist} - {title}'")
            # A half-converted mp3 would pass for the finished track next time.
            if not existed_before:
                Path(expected_output_path).unlink(missing_ok=True)
            return False
        except FileNotFoundError:
            self.last_error = "yt-dlp not found. Please install: pip install yt-dlp"
            logger.error(self.last_error)
            return False

    def get_search_results(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """
        Search YouTube for query.
        
        Args:
            query: Search query
            limit: Maximum results (default: 5)
            
        Returns:
            List of search result dictionaries
        """
        command = self._get_yt_dlp_base_cmd() + [
            "--dump-json",
            "--flat-playlist",
            f"ytsearch{limit}:{query}"
        ]
        
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=SEARCH_TIMEOUT_S
            )
            results = []
            
            for line in result.stdout.strip().split('\n'):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    
                    url = data.get('webpage_url') or data.get('url', '')
                    if not url.startswith('http'):
                        url = f"https://www.youtube.com/watch?v={url}" if url else ''
                    
                    results.append({
                        'title': data.get('title', 'Unknown Title'),
                        'uploader': data.get('uploader') or data.get('channel', 'Unknown'),
                        'duration': data.get('duration_string') or str(data.get('duration', 'N/A')),
                        'url': url
                    })
                except json.JSONDecodeError:
                    continue
            
            return results
        except Exception as e:
            logger.error(f"Search failed: {e}")
            return []

    def get_video_info(self, url: str) -> Dict[str, Any]:
        """Get metadata for a video or URL using yt-dlp."""
        command = self._get_yt_dlp_base_cmd() + [
            "--skip-download",
            "--dump-json",
            url
        ]

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=INFO_TIMEOUT_S
            )
            if not result.stdout:
                return {}

            line = result.stdout.strip().splitlines()[0]
            data = json.loads(line)
            return {
                "title": data.get("title", ""),
                "uploader": data.get("uploader") or data.get("channel", ""),
                "duration": data.get("duration_string") or str(data.get("duration", "N/A")),
                "url": data.get("webpage_url") or data.get("url", url)
            }
        except Exception as e:
            logger.error(f"Failed to inspect video metadata: {e}")
            return {}
