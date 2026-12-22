"""The interactive mode shows and parses text that strangers wrote: video titles."""

import io
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from lyra.api.musicbrainz import MusicBrainzClient
from lyra.cli import keys
from lyra.cli.interactive import InteractiveDownloader
from lyra.cli.views import ResultsView, ReviewView, clean, frame


@pytest.fixture
def cli():
    return InteractiveDownloader(downloader=MagicMock(), db_integration=MagicMock())


def _drawn(view):
    """The view as a terminal of 120 columns shows it."""
    console = Console(file=io.StringIO(), width=120, height=30)
    console.print(frame(view.title, view.body(0, 120, 25), [], 120))
    return console.file.getvalue()


def test_a_title_that_looks_like_markup_is_listed_as_written():
    result = {"title": "Song [/live] [red]mix", "uploader": "[/x]", "duration": "3:00"}

    assert "Song [/live] [red]mix" in _drawn(ResultsView("q", [result], [False]))


def test_metadata_that_looks_like_markup_is_shown_as_written():
    metadata = {"artist": "A [/x]", "title": "B [red]", "album": "C [/y]"}

    drawn = _drawn(ReviewView(metadata, target="/music/[/z].mp3", source="D [/w]"))

    for text in ("A [/x]", "B [red]", "C [/y]", "/music/[/z].mp3", "D [/w]"):
        assert text in drawn


def test_a_title_cannot_send_commands_to_the_terminal():
    assert clean("Song\x1b[2J\x07 \x9bone\n") == "Song[2J one"


def test_unbalanced_parentheses_do_not_break_the_label_parser(cli):
    assert cli._parse_artist_title_from_label("Artist :) - Song (live") == ("Artist :)", "Song (live")
    assert cli._clean_label_text(":) Song (live") == ":) Song (live"
    assert cli._clean_label_text("Song (Official Video) (HD)") == "Song"


def test_unbalanced_parentheses_do_not_break_the_musicbrainz_search():
    assert MusicBrainzClient._strip_parenthetical(":) Song (live") == ":) Song (live"
    assert MusicBrainzClient._strip_parenthetical("Song (live)") == "Song"


def test_the_cli_can_be_imported_without_termios():
    """Windows has neither termios nor a usable tty module."""
    code = (
        f"import sys; sys.path[:0] = {sys.path!r}; "
        "sys.modules['termios'] = None; sys.modules['tty'] = None; "
        "import lyra.cli"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="msvcrt exists on Windows only")
@pytest.mark.parametrize(
    "typed, expected",
    [("\xe0H", "up"), ("\xe0P", "down"), ("\x00P", "down"), ("\xe0S", ""), ("q", "q"), ("\r", "enter")],
)
def test_windows_arrow_keys_navigate(monkeypatch, typed, expected):
    """Windows sends an arrow key as a prefix and a letter that means something else."""
    pressed = iter(typed)
    monkeypatch.setattr(
        keys, "msvcrt", SimpleNamespace(kbhit=lambda: True, getwch=lambda: next(pressed))
    )

    assert keys.read_key(timeout=0) == expected
    assert next(pressed, None) is None
