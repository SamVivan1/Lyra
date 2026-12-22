"""The interactive mode shows and parses text that strangers wrote: video titles."""

import io
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from lyra.api.musicbrainz import MusicBrainzClient
from lyra.cli import interactive
from lyra.cli.interactive import InteractiveDownloader


@pytest.fixture
def screen():
    return io.StringIO()


@pytest.fixture
def cli(screen, monkeypatch):
    cli = InteractiveDownloader(
        downloader=MagicMock(),
        db_integration=MagicMock(),
        console=Console(file=screen, width=200),
    )
    monkeypatch.setattr(cli, "_clear_screen", lambda: None)
    return cli


def test_a_title_that_looks_like_markup_is_listed_as_written(cli, screen, monkeypatch):
    monkeypatch.setattr(cli, "_get_single_character", lambda: "\r")

    assert cli._select_with_hjkl(["Song [/live] [red]mix"], title="Search Results") == 0
    assert "Song [/live] [red]mix" in screen.getvalue()


def test_metadata_that_looks_like_markup_is_shown_as_written(cli, screen, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert cli._confirm_metadata({"artist": "A [/x]", "title": "B [red]", "album": "C [/y]"})
    for text in ("A [/x]", "B [red]", "C [/y]"):
        assert text in screen.getvalue()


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


@pytest.mark.parametrize(
    "typed, expected", [("\xe0H", "k"), ("\xe0P", "j"), ("\x00P", "j"), ("\xe0S", ""), ("q", "q")]
)
def test_windows_arrow_keys_navigate(cli, monkeypatch, typed, expected):
    """Windows sends an arrow key as a prefix and a letter that means something else."""
    keys = iter(typed)
    monkeypatch.setattr(interactive, "os", SimpleNamespace(name="nt"))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(getwch=lambda: next(keys)))

    assert cli._get_single_character() == expected
    assert next(keys, None) is None
