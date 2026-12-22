"""A YouTube search for the fakes that stand in for yt-dlp."""

import json
import subprocess


def search_answer(command):
    """Answer a search with one video that fits it; None when the command is no search."""
    prefix, _, query = command[-1].partition(":")
    if not prefix.startswith("ytsearch"):
        return None
    video = {"title": query, "channel": "Somebody", "duration": 200, "url": "https://youtu.be/x"}
    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(video), stderr="")
