"""
Core audio downloader using yt-dlp.

Handles YouTube searches and downloads with metadata tagging.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..config import Config
from ..database.library_scanner import AUDIO_EXTENSIONS, STAGING_PREFIX
from .metadata_handler import MetadataHandler
from .search_match import choose_result

logger = logging.getLogger(__name__)

# Seconds a yt-dlp run may take before it is killed. Without a limit one stuck
# connection stops the whole service.
DOWNLOAD_TIMEOUT_S = 900
SEARCH_TIMEOUT_S = 120
INFO_TIMEOUT_S = 60

# How many search results are compared with the wanted track.
SEARCH_CANDIDATES = 10

# yt-dlp errors that say nothing about the track: YouTube refuses this address,
# or the network is down.
BLOCKED_MARKERS = (
    "not a bot",
    "HTTP Error 429",
    "Failed to resolve",
    "Network is unreachable",
)

# Prefixes of the lines yt-dlp is asked to report its progress with.
PROGRESS_PREFIX = "LYRA|"
STAGE_PREFIX = "LYRA-PP|"

# The postprocessors worth showing. The others finish in an instant.
POSTPROCESSOR_STAGES = {
    "ExtractAudio": "convert",
    "Metadata": "tag",
    "EmbedThumbnail": "tag",
}


@dataclass(frozen=True)
class DownloadProgress:
    """
    One progress report of a running download.

    ``stage`` is "download", "convert" or "tag". The numbers belong to the
    download stage and are None when yt-dlp does not know them.
    """

    stage: str
    done_bytes: Optional[float] = None
    total_bytes: Optional[float] = None
    speed: Optional[float] = None
    eta: Optional[float] = None


ProgressCallback = Callable[[DownloadProgress], None]


def parse_progress(line: str) -> Optional[DownloadProgress]:
    """
    Read one output line of yt-dlp as a progress report.

    Args:
        line: A line of yt-dlp output

    Returns:
        The report, or None when the line is something else
    """
    if line.startswith(STAGE_PREFIX):
        name, _, status = line[len(STAGE_PREFIX):].strip().partition("|")
        stage = POSTPROCESSOR_STAGES.get(name)
        return DownloadProgress(stage) if stage and status == "started" else None

    if not line.startswith(PROGRESS_PREFIX):
        return None

    numbers: List[Optional[float]] = []
    for field in line[len(PROGRESS_PREFIX):].strip().split("|"):
        try:
            numbers.append(float(field))
        except ValueError:
            numbers.append(None)  # yt-dlp prints "NA" for what it does not know
    if len(numbers) != 5:
        return None
    done, total, estimate, speed, eta = numbers
    return DownloadProgress("download", done, total or estimate, speed, eta)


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
            for folder, subdirs, filenames in os.walk(root, followlinks=False):
                subdirs[:] = [name for name in subdirs if not name.startswith(STAGING_PREFIX)]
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

    def download_track(
        self, artist: str, track: str, dry_run: bool = False, length_s: Optional[float] = None
    ) -> bool:
        """
        Find a track on YouTube and download it (automated).

        Nobody looks at the result, so only a video that fits the track is
        taken. No file is better than the wrong one, which would complete the
        track.
        
        Args:
            artist: Artist name
            track: Track name
            dry_run: If True, don't actually download (or-ed with the store flag)
            length_s: Length of the recording in seconds, if known
            
        Returns:
            True if successfully downloaded or already exists
        """
        if self._needs_no_download(artist, track, dry_run):
            return True

        results = self.get_search_results(f"{artist} {track} official audio", limit=SEARCH_CANDIDATES)
        match = choose_result(results, artist, track, length_s)
        if match is None:
            if self.last_error is None:
                self.last_error = f"no matching video among {len(results)} search results"
                logger.warning(f"{self.last_error} for '{artist} - {track}'")
            return False

        logger.info(f"Chose '{match['title']}' by {match['uploader']} ({match['duration']}): {match['url']}")
        return self._download(match["url"], artist, track)

    def _needs_no_download(self, artist: str, title: str, dry_run: bool) -> bool:
        """
        Clear the state of the last download and check whether to start one.

        Args:
            artist: Artist name
            title: Track title
            dry_run: If True, don't actually download (or-ed with the store flag)

        Returns:
            True if the track exists already or this is a dry run
        """
        # Cleared before any early return: a skipped track must not be recorded
        # with the file of the one before it.
        self.last_downloaded_path = None
        self.last_error = None

        if self._track_exists(artist, title):
            logger.info(f"Track '{artist} - {title}' already exists. Skipping.")
            return True
        if dry_run or self.dry_run:
            logger.info(f"[DRY RUN] Would download: '{artist} - {title}'")
            return True
        return False

    def _get_yt_dlp_base_cmd(self) -> List[str]:
        """
        Get base yt-dlp command with cookies support if available.
        
        Returns:
            List starting with the yt-dlp module and optional cookie paths
        """
        # The module, not the script: that is found without the environment on PATH.
        cmd = [sys.executable, "-m", "yt_dlp"]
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
        safe = re.sub(r'[<>:"/\\|?*\n\r]+', '_', (name or '').strip())
        # These three name a folder that exists already, maybe outside the library.
        return "_" * max(len(safe), 1) if safe in ("", ".", "..") else safe

    def target_path(self, artist: str, title: str, album: Optional[str] = None) -> str:
        """
        Where a download with this metadata is written. Creates nothing.

        Args:
            artist: Artist name
            title: Track title
            album: Album name (optional)

        Returns:
            Path of the mp3 file
        """
        folder = self.library_path / self._safe_name(artist)
        if self.library_path.is_dir():
            for entry in self.library_path.iterdir():
                if entry.is_dir() and entry.name.lower() == folder.name.lower():
                    folder = entry
                    break
        if album:
            folder = folder / self._safe_name(album)
        return str(folder / f"{self._safe_name(title)}.mp3")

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

    @staticmethod
    def _create_staging_folder(output_folder: str) -> str:
        """
        Create the folder a download is written to until it is complete.

        yt-dlp converts straight into the final name, so a failure halfway
        leaves an mp3 that looks finished. It sits inside the output folder to
        be on the same disk, where moving the finished file is atomic.

        Args:
            output_folder: Folder the finished file goes to

        Returns:
            Path of the new, empty folder
        """
        # Left by a process that was killed. A younger one may still be in use.
        for left_over in Path(output_folder).glob(f"{STAGING_PREFIX}*"):
            if time.time() - left_over.stat().st_mtime > 2 * DOWNLOAD_TIMEOUT_S:
                shutil.rmtree(left_over, ignore_errors=True)
        return tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=output_folder)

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
        dry_run: bool = False,
        on_progress: Optional[ProgressCallback] = None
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
            on_progress: Called with every progress report (optional)
            
        Returns:
            True if successful, False otherwise
        """
        if self._needs_no_download(artist, title, dry_run):
            return True
        return self._download(
            query_or_url,
            artist,
            title,
            on_progress,
            album=album,
            album_artist=album_artist,
            year=year,
            release_date=release_date,
            track_number=track_number
        )

    def _download(
        self,
        query_or_url: str,
        artist: str,
        title: str,
        on_progress: Optional[ProgressCallback] = None,
        album: Optional[str] = None,
        **tags: Any
    ) -> bool:
        """
        Download into the library, through a staging folder.

        Args:
            query_or_url: YouTube URL or search query
            artist: Artist name
            title: Track title
            on_progress: Called with every progress report (optional)
            album: Album name (optional)
            **tags: The other tags, passed on to the metadata handler

        Returns:
            True if successful, False otherwise
        """
        staging_folder: Optional[str] = None
        try:
            if album:
                output_folder = self._find_or_create_album_folder(artist, album)
            else:
                output_folder = self._find_or_create_artist_folder(artist)
            staging_folder = self._create_staging_folder(output_folder)
            return self._download_into(
                output_folder,
                staging_folder,
                query_or_url,
                artist,
                title,
                on_progress,
                album=album,
                **tags
            )
        except OSError as e:
            self.last_error = f"Could not write to the library: {e}"
            logger.error(f"{self.last_error} for '{artist} - {title}'")
            return False
        finally:
            # Also reached when the run is cancelled or the process is stopped.
            if staging_folder is not None:
                shutil.rmtree(staging_folder, ignore_errors=True)

    def _download_into(
        self,
        output_folder: str,
        staging_folder: str,
        query_or_url: str,
        artist: str,
        title: str,
        on_progress: Optional[ProgressCallback],
        **tags: Any
    ) -> bool:
        """
        Download and tag in the staging folder, then move the file into place.

        Args:
            output_folder: Folder the finished file goes to
            staging_folder: Folder for the unfinished files
            query_or_url: YouTube URL or search query
            artist: Artist name
            title: Track title
            on_progress: Called with every progress report (optional)
            **tags: The other tags, passed on to the metadata handler

        Returns:
            True if successful, False otherwise
        """
        final_path = os.path.abspath(os.path.join(output_folder, f"{self._safe_name(title)}.mp3"))
        staging_base = os.path.abspath(os.path.join(staging_folder, "track"))
        # yt-dlp reads "%" as the start of a template field, so a literal one is doubled.
        output_template = staging_base.replace("%", "%%") + ".%(ext)s"

        command = self._get_yt_dlp_base_cmd() + [
            "--extract-audio",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--embed-metadata",
            "--embed-thumbnail",
            # A link copied from a playlist names one video and the whole list.
            "--no-playlist",
            "--output", output_template,
            "--print", "after_move:filepath",
            query_or_url
        ]
        
        logger.info(f"Downloading '{artist} - {title}' into {output_folder}")

        try:
            if on_progress is None:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=DOWNLOAD_TIMEOUT_S
                )
            else:
                result = self._run_with_progress(command, on_progress)
            logger.debug(f"yt-dlp completed: {result.stdout}")

            # A search without results also exits 0, so only the file is proof.
            # yt-dlp reports where it is, because it may alter the path: it
            # expands "$HOME" in a folder name, for one.
            candidates = [f"{staging_base}.mp3", *result.stdout.splitlines()]
            actual_path = next((path for path in candidates if os.path.isfile(path)), None)
            if actual_path is None:
                self.last_error = f"yt-dlp produced no file. {result.stderr.strip()}".strip()
                logger.error(f"No file for '{artist} - {title}': {self.last_error}")
                return False

            if on_progress is not None:
                on_progress(DownloadProgress("tag"))
            # A file that takes no tags is most likely broken, and under YouTube's
            # own tags a rescan would not know it for this track.
            if not self.metadata_handler.apply_metadata(actual_path, artist, title, **tags):
                self.last_error = "tagging failed"
                return False
            os.replace(actual_path, final_path)

            self.last_downloaded_path = final_path
            logger.info(f"Successfully downloaded '{artist} - {title}' to {final_path}")
            return True
        except subprocess.CalledProcessError as e:
            self.last_error = (e.stderr or "").strip() or f"yt-dlp exited with code {e.returncode}"
            logger.error(f"yt-dlp failed: {self.last_error}")
            return False
        except subprocess.TimeoutExpired:
            self.last_error = f"yt-dlp timed out after {DOWNLOAD_TIMEOUT_S} s"
            logger.error(f"{self.last_error} for '{artist} - {title}'")
            return False

    @staticmethod
    def _run_with_progress(
        command: List[str], on_progress: ProgressCallback
    ) -> "subprocess.CompletedProcess[str]":
        """
        Run a yt-dlp download and report its progress while it runs.

        Behaves like ``subprocess.run(check=True, timeout=...)``: it raises the
        same exceptions, so the caller handles both ways of running alike.

        Args:
            command: The yt-dlp command; the URL is its last item
            on_progress: Called with every progress report

        Returns:
            The finished process, with the progress lines left out of its output
        """
        fields = ("downloaded_bytes", "total_bytes", "total_bytes_estimate", "speed", "eta")
        template = "|".join(f"%(progress.{field})s" for field in fields)
        command = command[:-1] + [
            # --print silences yt-dlp, so progress has to be asked for.
            "--progress",
            "--newline",
            "--progress-template", f"download:{PROGRESS_PREFIX}{template}",
            "--progress-template",
            f"postprocess:{STAGE_PREFIX}%(progress.postprocessor)s|%(progress.status)s",
            command[-1]
        ]
        # One pipe for both streams: stages arrive on stderr, the rest on stdout,
        # and a second pipe that nobody reads could fill up and block yt-dlp.
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace"
        )
        timed_out = threading.Event()

        def stop_late_process() -> None:
            timed_out.set()
            process.kill()

        timer = threading.Timer(DOWNLOAD_TIMEOUT_S, stop_late_process)
        timer.daemon = True
        timer.start()
        output: List[str] = []
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if line.startswith((PROGRESS_PREFIX, STAGE_PREFIX)):
                    progress = parse_progress(line)
                    if progress is not None:
                        on_progress(progress)
                else:
                    output.append(line)
            return_code = process.wait()
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
        finally:
            timer.cancel()
            if process.stdout is not None:
                process.stdout.close()

        text = "".join(output)
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(command, DOWNLOAD_TIMEOUT_S, output=text)
        if return_code != 0:
            raise subprocess.CalledProcessError(return_code, command, output=text, stderr=text)
        return subprocess.CompletedProcess(command, return_code, stdout=text, stderr=text)

    def get_search_results(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """
        Search YouTube for query.
        
        Args:
            query: Search query
            limit: Maximum results (default: 5)
            
        Returns:
            List of search result dictionaries. Empty when nothing was found
            and when the search failed; ``last_error`` is set only for a failure.
        """
        self.last_error = None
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
                        'seconds': data.get('duration'),
                        'url': url
                    })
                except json.JSONDecodeError:
                    continue

            if not results and result.returncode != 0:
                self.last_error = result.stderr.strip() or f"yt-dlp exited with code {result.returncode}"
                logger.error(f"Search failed: {self.last_error}")
            return results
        except subprocess.TimeoutExpired:
            self.last_error = f"YouTube search timed out after {SEARCH_TIMEOUT_S} s"
            logger.error(self.last_error)
            return []
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Search failed: {e}")
            return []

    def get_video_info(self, url: str) -> Dict[str, Any]:
        """
        Get metadata for a video or URL using yt-dlp.

        Returns:
            The metadata, or an empty dictionary with ``last_error`` set
        """
        self.last_error = None
        command = self._get_yt_dlp_base_cmd() + [
            "--skip-download",
            "--dump-json",
            "--no-playlist",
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
                self.last_error = result.stderr.strip() or "yt-dlp returned no information"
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
            self.last_error = str(e)
            logger.error(f"Failed to inspect video metadata: {e}")
            return {}
