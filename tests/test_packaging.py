"""Packaging facts that fail in production long after the commit that broke them."""

import re
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def _yt_dlp_requirement():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^\s*"(yt-dlp[^"]*)"', text, re.MULTILINE)
    assert match, "pyproject.toml does not declare yt-dlp"
    return Requirement(match.group(1))


def test_yt_dlp_has_no_upper_bound():
    # yt-dlp versions are dates and YouTube breaks old ones, so a cap turns into
    # a dead downloader when the calendar passes it.
    assert _yt_dlp_requirement().specifier.contains("2099.01.01")


def test_yt_dlp_brings_its_youtube_javascript_support():
    assert {"default", "deno"} <= _yt_dlp_requirement().extras


def test_the_youtube_cookies_file_is_git_ignored():
    # The downloader reads cookies.txt from the working directory; it holds a
    # live YouTube session and must not be committed.
    patterns = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "cookies.txt" in patterns
