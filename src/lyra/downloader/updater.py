"""
Keeps yt-dlp current without a new image.

YouTube breaks old releases of yt-dlp, and the one in the image is as old as the
image. A newer one is installed next to the database, in a folder of its own per
version, because the container may not write to its own packages.
"""

import logging
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import List, Tuple

import requests

from ..config import Config

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
PYPI_TIMEOUT_S = 30
INSTALL_TIMEOUT_S = 600
VERIFY_TIMEOUT_S = 60

PARTIAL_SUFFIX = ".partial"

Version = Tuple[int, ...]


def _parse(version: str) -> Version:
    """Make versions comparable: PyPI writes 2026.1.29, yt-dlp says 2026.01.29."""
    return tuple(int(number) for number in re.findall(r"\d+", version))


def _root() -> Path:
    """The folder that holds one folder per installed version."""
    return Path(Config.DB_PATH).with_name("yt-dlp")


def _script(folder: Path) -> Path:
    """The file that runs the yt-dlp of a folder, with the packages next to it."""
    return folder / "yt_dlp" / "__main__.py"


def _installed() -> List[Path]:
    """The version folders that are complete, newest first."""
    try:
        folders = [
            folder for folder in _root().iterdir()
            if re.fullmatch(r"\d+(\.\d+)+", folder.name) and _script(folder).is_file()
        ]
    except OSError:
        return []
    return sorted(folders, key=lambda folder: _parse(folder.name), reverse=True)


def _bundled() -> Version:
    """The version installed together with Lyra."""
    try:
        return _parse(metadata.version("yt-dlp"))
    except metadata.PackageNotFoundError:
        return ()


def command() -> List[str]:
    """
    The start of a yt-dlp command, for the newest version there is.

    A new image may bring a newer yt-dlp than the last update did.
    """
    installed = _installed()
    if installed and _parse(installed[0].name) > _bundled():
        return [sys.executable, str(_script(installed[0]))]
    # The module, not the script: that is found without the environment on PATH.
    return [sys.executable, "-m", "yt_dlp"]


def update() -> bool:
    """
    Install the current yt-dlp from PyPI when it is newer than the one in use.

    A failure changes nothing: the version in use stays in use.

    Returns:
        False when the current version could not be asked for or installed
    """
    try:
        response = requests.get(PYPI_URL, timeout=PYPI_TIMEOUT_S)
        response.raise_for_status()
        latest = str(response.json()["info"]["version"])
        # It becomes a folder name and a pip argument.
        if not re.fullmatch(r"\d+(\.\d+)+", latest):
            raise ValueError(f"unexpected version '{latest}'")

        in_use = max([_bundled(), *(_parse(folder.name) for folder in _installed())])
        if _parse(latest) > in_use:
            _install(latest)
    except subprocess.CalledProcessError as e:
        logger.warning(f"Could not update yt-dlp: {(e.stderr or '').strip()[-500:] or e}")
        return False
    except (requests.exceptions.RequestException, subprocess.SubprocessError,
            OSError, ValueError, KeyError, TypeError) as e:
        logger.warning(f"Could not update yt-dlp: {e}")
        return False
    return True


def _install(version: str) -> None:
    """Install a version, and put it in place only when it runs."""
    target = _root() / version
    partial = target.with_name(target.name + PARTIAL_SUFFIX)
    shutil.rmtree(partial, ignore_errors=True)
    try:
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "--quiet", "--no-cache-dir", "--no-input", "--disable-pip-version-check",
                "--target", str(partial),
                # The JavaScript runtime stays the one of the image.
                f"yt-dlp[default]=={version}",
            ],
            capture_output=True, text=True, check=True, timeout=INSTALL_TIMEOUT_S
        )
        result = subprocess.run(
            [sys.executable, str(_script(partial)), "--version"],
            capture_output=True, text=True, check=True, timeout=VERIFY_TIMEOUT_S
        )
        if _parse(result.stdout) != _parse(version):
            raise ValueError(f"installed {version}, but it says it is {result.stdout.strip()}")
        shutil.rmtree(target, ignore_errors=True)
        partial.rename(target)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    logger.info(f"Updated yt-dlp to {version}")

    # The one before stays, because a download may still be running from it.
    for old in _installed()[2:]:
        shutil.rmtree(old, ignore_errors=True)
