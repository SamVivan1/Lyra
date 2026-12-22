"""
Configuration management for Lyra Music Automation.

Loads configuration from environment variables and optionally from a local .env file.
"""

import logging
import os
from pathlib import Path
from typing import Callable, List, Optional, TypeVar

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

Number = TypeVar("Number", int, float)


def _find_env_file() -> Optional[Path]:
    """Find ``.env`` in the working directory, else in the checkout this runs from."""
    for folder in (Path.cwd(), Path(__file__).resolve().parents[2]):
        if (folder / ".env").is_file():
            return folder / ".env"
    return None


# Loaded when the package is imported, because the settings below read it.
_ENV_FILE = _find_env_file()
if _ENV_FILE is not None:
    load_dotenv(dotenv_path=_ENV_FILE, override=False)

# What is wrong with the numbers. Reported by ``validate``, where there is a log
# to report it in, and not as a traceback on import.
_NUMBER_ERRORS: List[str] = []


def _number(name: str, default: Number, parse: Callable[[str], Number]) -> Number:
    """Read a number from the environment; note a value that is none."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return parse(raw)
    except ValueError:
        _NUMBER_ERRORS.append(f"{name} must be a number, not '{raw}'")
        return default


def _absolute(path: str) -> str:
    """
    Make a path independent of the folder Lyra is started from.

    A relative path belongs to the ``.env`` that names it. Read against the
    working directory, it gave every folder a database of its own.
    """
    base = _ENV_FILE.parent if _ENV_FILE is not None else Path.cwd()
    return os.path.abspath(base / os.path.expanduser(path))


class Config:
    """Application configuration loaded from environment variables."""

    ENV_FILE: Optional[Path] = _ENV_FILE

    # ListenBrainz Configuration
    LISTENBRAINZ_USERNAME: Optional[str] = os.getenv("LISTENBRAINZ_USERNAME")
    LISTENBRAINZ_API_URL: str = os.getenv("LISTENBRAINZ_API_URL", "https://api.listenbrainz.org/1")
    LISTENBRAINZ_API_TOKEN: Optional[str] = os.getenv("LISTENBRAINZ_API_TOKEN")

    # Lidarr Configuration
    LIDARR_URL: str = os.getenv("LIDARR_URL", "http://localhost:8686").rstrip("/")
    LIDARR_API_KEY: Optional[str] = os.getenv("LIDARR_API_KEY")
    QUALITY_PROFILE_ID: int = _number("QUALITY_PROFILE_ID", 1, int)
    METADATA_PROFILE_ID: int = _number("METADATA_PROFILE_ID", 1, int)
    LIDARR_ROOT_FOLDER_PATH: str = os.getenv("LIDARR_ROOT_FOLDER_PATH", "/music")

    # Paths Configuration
    LIBRARY_PATH: str = os.getenv(
        "LIBRARY_PATH",
        "/mnt/Storage2/data/media/Music"
    )
    DOWNLOAD_PATH: str = os.getenv("DOWNLOAD_PATH", "/DATA/Downloads")
    DB_PATH: str = _absolute(os.getenv("DB_PATH") or "music_automation.db")
    # Next to the database, which in a container is the volume that survives.
    LOG_FILE: str = _absolute(os.getenv("LOG_FILE") or os.path.join(os.path.dirname(DB_PATH), "lyra.log"))

    @classmethod
    def parse_library_paths(cls, raw_paths: str) -> list[str]:
        """
        Parse one or more library paths from a single environment variable.

        Supports comma, pipe, semicolon, OS path separator, and newline separators.
        """
        if not raw_paths:
            return []

        separators = {",", "|", ";", "\n", os.pathsep}
        normalized = raw_paths
        for sep in separators:
            if sep != ",":
                normalized = normalized.replace(sep, ",")

        paths = [path.strip() for path in normalized.split(",") if path.strip()]
        # dict.fromkeys keeps the configured order while dropping repeated roots:
        # a copy-pasted LIBRARY_PATH otherwise scans and logs the same tree twice.
        return list(dict.fromkeys(paths))

    @classmethod
    def library_paths(cls) -> list[str]:
        """Return configured library paths as a list of absolute paths."""
        return cls.parse_library_paths(cls.LIBRARY_PATH)

    # Application Configuration
    RECOMMENDATIONS_PER_RUN: int = _number("RECOMMENDATIONS_PER_RUN", 50, int)
    MAX_ARTISTS_PER_RUN: int = _number("MAX_ARTISTS_PER_RUN", 5, int)
    # Lidarr searches the whole discography of each, so a loop needs a limit too.
    MAX_ARTISTS_PER_DAY: int = _number("MAX_ARTISTS_PER_DAY", 5, int)
    FALLBACK_HOURS: int = _number("FALLBACK_HOURS", 24, int)
    FALLBACK_MAX_ATTEMPTS: int = _number("FALLBACK_MAX_ATTEMPTS", 5, int)
    FALLBACK_MAX_PER_RUN: int = _number("FALLBACK_MAX_PER_RUN", 10, int)
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # Unattended Operation
    NOTIFY_URL: str = os.getenv("NOTIFY_URL", "").strip()
    JOB_TIMEOUT_HOURS: float = _number("JOB_TIMEOUT_HOURS", 6.0, float)
    BACKUP_KEEP: int = _number("BACKUP_KEEP", 7, int)
    YTDLP_AUTO_UPDATE: bool = os.getenv("YTDLP_AUTO_UPDATE", "").strip().lower() not in ("0", "false", "no", "off")
    
    # API Rate Limiting
    API_RATE_LIMIT_DELAY: float = _number("API_RATE_LIMIT_DELAY", 2.0, float)

    # MusicBrainz asks every application for an address to reach its operator at.
    MUSICBRAINZ_CONTACT: str = os.getenv("MUSICBRAINZ_CONTACT", "").strip()

    @classmethod
    def user_agent(cls) -> str:
        """The name Lyra gives itself at ListenBrainz and MusicBrainz."""
        return f"Lyra/1.0 ({cls.MUSICBRAINZ_CONTACT or 'Music Automation'})"

    @classmethod
    def validate(cls) -> None:
        """
        Validate required configuration is present.
        
        Raises:
            ValueError: If required environment variables are missing or no numbers
        """
        if _NUMBER_ERRORS:
            raise ValueError("; ".join(_NUMBER_ERRORS))

        missing = []
        
        if not cls.LISTENBRAINZ_USERNAME:
            missing.append("LISTENBRAINZ_USERNAME")
        if not cls.LISTENBRAINZ_API_TOKEN:
            missing.append("LISTENBRAINZ_API_TOKEN")
        if not cls.LIDARR_API_KEY:
            missing.append("LIDARR_API_KEY")
        
        if missing:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing)}"
            )

    @classmethod
    def validate_interactive(cls) -> None:
        """
        Validate only what the interactive manual-download mode needs.

        A manual download talks to neither ListenBrainz nor Lidarr, so requiring
        their credentials would lock the operator out of the one mode that needs
        no account. Nothing here is fatal: a library path that does not exist
        yet is worth saying out loud, because the downloader falls back to
        ``DOWNLOAD_PATH`` and the file would land somewhere unexpected.

        Unlike :meth:`validate`, this never raises.
        """
        for error in _NUMBER_ERRORS:
            logger.warning(f"{error}; using the default")
        if not any(os.path.exists(path) for path in cls.library_paths()):
            logger.warning(
                f"No configured library path exists ({cls.LIBRARY_PATH}); manual "
                f"downloads will be written to {cls.DOWNLOAD_PATH} until one does"
            )
