"""What counts as a finished download, and what counts as already owned.

Both answers end in the same place: ``True`` marks the tracked track as
completed, and a completed track is never tried again. A wrong ``True`` here is
therefore a song the library silently never gets.
"""

import subprocess
from pathlib import Path

import pytest

from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.downloader import Downloader
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator

from .yt_search import search_answer

# An mp3 tag without entries: the least that takes tags.
EMPTY_TAG = b"ID3\x04\x00\x00\x00\x00\x00\x00"


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _yt_dlp_finds_nothing(command, **kwargs):
    """A search without results: yt-dlp exits 0 and writes no file."""
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


def _yt_dlp_writes_the_file(command, **kwargs):
    """A successful run: the output template is expanded and the mp3 written."""
    if (found := search_answer(command)) is not None:
        return found
    template = command[command.index("--output") + 1]
    path = template % {"ext": "mp3"}
    with open(path, "wb") as file:
        file.write(EMPTY_TAG)
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


# ---------------------------------------------------------------- downloading


def test_a_run_that_writes_no_file_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("subprocess.run", _yt_dlp_finds_nothing)

    assert Downloader(library_path=str(tmp_path)).download_track("Ghost", "Nothing") is False


def test_fallback_keeps_a_track_queued_when_no_file_was_written(tmp_path, monkeypatch):
    monkeypatch.setattr("subprocess.run", _yt_dlp_finds_nothing)
    monkeypatch.setattr(Config, "FALLBACK_HOURS", -1)
    db = DatabaseConnection(tmp_path / "t.db")
    db.initialize()
    state = StateManager(db)
    tracks = TrackStateManager(db)
    tracks.add_tracked_track(None, "Ghost", "Nothing")

    FallbackOrchestrator(state, Downloader(library_path=str(tmp_path / "lib"))).run_fallback()

    with db.get_connection() as conn:
        assert conn.execute("SELECT status FROM tracked_tracks").fetchone()[0] == "QUEUED_FALLBACK"
    assert state.track_exists(artist="Ghost", title="Nothing") is False


@pytest.mark.parametrize("title", ["Song", "Song [Live]", "100% Pure"])
def test_a_written_file_is_a_success_and_its_path_is_kept(tmp_path, monkeypatch, title):
    monkeypatch.setattr("subprocess.run", _yt_dlp_writes_the_file)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Artist", title) is True
    assert downloader.last_downloaded_path == str(tmp_path / "Artist" / f"{title}.mp3")


def test_a_file_yt_dlp_named_differently_is_still_a_success(tmp_path, monkeypatch):
    # yt-dlp expands environment variables in the template, so a folder named "$HOME"
    # sends the file elsewhere. Calling that a failure downloads it again on every run.
    renamed = tmp_path / "Artist" / "home" / "app.mp3"

    def run(command, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        _touch(renamed)
        renamed.write_bytes(EMPTY_TAG)
        reported = f"{renamed}\n" if "after_move:filepath" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout=reported, stderr="")

    monkeypatch.setattr("subprocess.run", run)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Artist", "$HOME") is True
    assert downloader.last_downloaded_path == str(tmp_path / "Artist" / "$HOME.mp3")
    assert not renamed.exists()


def test_a_file_that_takes_no_tags_is_a_failure(tmp_path, monkeypatch):
    def run(command, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        with open(command[command.index("--output") + 1] % {"ext": "mp3"}, "wb") as file:
            file.write(b"not audio")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Artist", "Song") is False
    assert downloader.last_error == "tagging failed"
    assert not list(tmp_path.rglob("*.mp3"))


@pytest.mark.parametrize("name", ["", ".", "..", " .. "])
def test_a_name_cannot_lead_out_of_the_library(tmp_path, monkeypatch, name):
    monkeypatch.setattr("subprocess.run", _yt_dlp_writes_the_file)
    library = tmp_path / "lib"
    downloader = Downloader(library_path=str(library))

    assert downloader.download_manual("u", name, "Song", album=name) is True
    assert library in Path(downloader.last_downloaded_path).parents
    # An empty album name means no album, so there is no folder for it.
    parts = Path(downloader.last_downloaded_path).relative_to(library).parts
    assert len(parts) == (3 if name else 2)
    assert set(parts[:-1]) <= {"_", "__"}


# -------------------------------------------------------------- already owned


@pytest.mark.parametrize(
    "file, artist, title",
    [
        ("U2/One.mp3", "U2", "One"),
        ("u2/Achtung Baby/03 - One.flac", "U2", "One"),
        ("U2/Achtung Baby/03 One.flac", "U2", "One"),
        ("U2/Achtung Baby/U2 - Achtung Baby - 03 - One.flac", "U2", "One"),
        ("U2 - One.mp3", "U2", "One"),
        ("Artist/Song [Live].mp3", "Artist", "Song [Live]"),
        ("AC_DC/T.N.T_.mp3", "AC/DC", "T.N.T?"),
        ("Nena/99 Luftballons.mp3", "Nena", "99 Luftballons"),
        ("XXXTENTACION/___.mp3", "XXXTENTACION", "???"),
    ],
)
def test_an_owned_track_is_recognised(tmp_path, file, artist, title):
    _touch(tmp_path / file)

    assert Downloader(library_path=str(tmp_path))._track_exists(artist, title) is True


@pytest.mark.parametrize(
    "file, artist, title",
    [
        ("U2/Someone Else.mp3", "U2", "One"),
        ("U2/One Tree Hill.mp3", "U2", "One"),
        ("Metallica/One.mp3", "U2", "One"),
        ("U2/One/Until the End.mp3", "U2", "One"),
        ("U2/One.webm.part", "U2", "One"),
        ("U2/One.jpg", "U2", "One"),
        ("U2/___.mp3", "U2", "One"),
    ],
)
def test_a_different_file_is_not_the_track(tmp_path, file, artist, title):
    _touch(tmp_path / file)

    assert Downloader(library_path=str(tmp_path))._track_exists(artist, title) is False


def test_every_configured_library_root_is_searched(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    _touch(second / "Muse" / "Uprising.flac")
    monkeypatch.setattr(Config, "LIBRARY_PATH", "unused")
    monkeypatch.setattr(Config, "library_paths", lambda: [str(first), str(second)])

    assert Downloader()._track_exists("Muse", "Uprising") is True
