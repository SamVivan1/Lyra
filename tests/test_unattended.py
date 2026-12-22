"""What the loop has to survive without anyone watching it.

Each of these once ended in a silent loss: a broken file taken for the song, a
queue given up during an outage, a library index emptied by an unmounted disk,
or one bad track that kept every later one from being tried.
"""

import os
import signal
import subprocess
import sys
import time

import pytest

from lyra import main as main_module
from lyra.api.lidarr import LidarrClient
from lyra.cli.db_integration import CLIDatabaseIntegration
from lyra.cli.interactive import InteractiveDownloader
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.library_scanner import STAGING_PREFIX
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.downloader import Downloader
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator

from .yt_search import search_answer

# An mp3 tag without entries: the least that takes tags.
EMPTY_TAG = b"ID3\x04\x00\x00\x00\x00\x00\x00"
FORBIDDEN = "ERROR: unable to download video data: HTTP Error 403: Forbidden"


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    root.mkdir()
    monkeypatch.setattr(Config, "LIBRARY_PATH", str(root))
    monkeypatch.setattr(Config, "library_paths", lambda: [str(root)])
    monkeypatch.setattr(Config, "FALLBACK_HOURS", -1)
    return root


@pytest.fixture
def db(tmp_path):
    conn = DatabaseConnection(tmp_path / "t.db")
    conn.initialize()
    return conn


def _track(db, *names):
    for artist, title in names:
        TrackStateManager(db).add_tracked_track(None, artist, title)


def _rows(db):
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tracked_tracks ORDER BY id")]


def _backoff_elapses(db):
    with db.get_connection() as conn:
        conn.execute("UPDATE tracked_tracks SET next_retry_at = NULL")
        conn.commit()


def _fallback(db):
    FallbackOrchestrator(StateManager(db), Downloader()).run_fallback()


def _output(command):
    return command[command.index("--output") + 1] % {"ext": "mp3"}


def _yt_dlp(monkeypatch, *outcomes):
    """Fake yt-dlp: None writes the file, a string is an error. The last one repeats.

    Returns the files the downloads were for; a search is always answered and not listed.
    """
    queries = []

    def run(command, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        outcome = outcomes[min(len(queries), len(outcomes) - 1)]
        queries.append(_output(command))
        if outcome is not None:
            raise subprocess.CalledProcessError(1, command, output="", stderr=outcome)
        with open(_output(command), "wb") as file:
            file.write(EMPTY_TAG)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    return queries


# ------------------------------------------------------------- partial files


def test_a_failed_conversion_does_not_complete_the_track(lib, db, monkeypatch):
    _track(db, ("Artist", "Song"))

    def run(command, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        with open(_output(command), "wb") as file:
            file.write(b"half")
        raise subprocess.CalledProcessError(1, command, stderr="ERROR: Conversion failed!")

    monkeypatch.setattr("subprocess.run", run)
    for _ in range(2):
        StateManager(db).ensure_library_indexed()
        _fallback(db)
        _backoff_elapses(db)

    assert (_rows(db)[0]["status"], _rows(db)[0]["attempts"]) == ("QUEUED_FALLBACK", 2)
    assert [path for path in lib.rglob("*") if path.is_file()] == []


def test_a_file_left_by_a_killed_process_is_not_the_track(lib, db, monkeypatch):
    left_over = lib / "Artist" / f"{STAGING_PREFIX}x"
    left_over.mkdir(parents=True)
    (left_over / "Song.mp3").write_bytes(b"half")
    a_day_ago = time.time() - 86400
    os.utime(left_over, (a_day_ago, a_day_ago))
    _track(db, ("Artist", "Song"))
    queries = _yt_dlp(monkeypatch, None)

    state = StateManager(db)
    state.ensure_library_indexed()
    assert state.track_exists("Artist", "Song") is False
    _fallback(db)

    assert len(queries) == 1
    assert (lib / "Artist" / "Song.mp3").read_bytes().startswith(b"ID3")
    assert not left_over.exists()


def test_the_folder_of_a_running_download_is_left_alone(lib, monkeypatch):
    running = lib / "Artist" / f"{STAGING_PREFIX}other"
    running.mkdir(parents=True)
    _yt_dlp(monkeypatch, None)

    assert Downloader().download_track("Artist", "Song") is True
    assert running.exists()


def test_sigterm_ends_the_process_through_the_cleanup(monkeypatch):
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda number, handler: handlers.update({number: handler}))
    monkeypatch.setattr(sys, "argv", ["lyra", "--fallback-only"])
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)
    monkeypatch.setattr(Config, "validate", lambda: (_ for _ in ()).throw(ValueError("stop here")))
    assert main_module.main() == 1

    with pytest.raises(SystemExit) as stopped:
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert stopped.value.code == 143


# ------------------------------------------------------------------- outages


def test_an_outage_costs_no_attempt_and_stops_the_run(lib, db, monkeypatch):
    _track(db, *((f"A{n}", f"T{n}") for n in range(5)))
    queries = _yt_dlp(monkeypatch, FORBIDDEN)

    _fallback(db)

    assert len(queries) == 3
    assert {(r["status"], r["attempts"]) for r in _rows(db)} == {("QUEUED_FALLBACK", 0)}
    assert _rows(db)[0]["last_error"] == FORBIDDEN


def test_the_same_error_with_another_video_id_is_the_same_error(lib, db, monkeypatch):
    _track(db, *((f"A{n}", f"T{n}") for n in range(4)))
    _yt_dlp(monkeypatch, *(f"WARNING: {n}\nERROR: [youtube] id{n}: Signature failed" for n in range(4)))

    _fallback(db)

    assert {r["attempts"] for r in _rows(db)} == {0}


def test_tracks_postponed_by_an_outage_do_not_block_the_others(lib, db, monkeypatch):
    _track(db, *((f"A{n}", f"T{n}") for n in range(5)))
    queries = _yt_dlp(monkeypatch, FORBIDDEN)
    _fallback(db)
    _backoff_elapses(db)
    _fallback(db)

    assert ["A3" in queries[3], "A4" in queries[4]] == [True, True]


def test_unavailable_videos_are_no_outage(lib, db, monkeypatch):
    _track(db, *((f"A{n}", f"T{n}") for n in range(4)))
    queries = _yt_dlp(monkeypatch, "ERROR: [youtube] x: Video unavailable")

    _fallback(db)

    assert len(queries) == 4
    assert {r["attempts"] for r in _rows(db)} == {1}


def test_a_success_in_between_is_no_outage(lib, db, monkeypatch):
    _track(db, *((f"A{n}", f"T{n}") for n in range(5)))
    _yt_dlp(monkeypatch, FORBIDDEN, FORBIDDEN, None, FORBIDDEN, FORBIDDEN)

    _fallback(db)

    assert [r["attempts"] for r in _rows(db)] == [1, 1, 0, 1, 1]


def test_given_up_tracks_can_be_queued_again(db):
    _track(db, ("A", "dead"), ("A", "done"))
    tracks = TrackStateManager(db)
    tracks.record_failed_attempt(1, "x", max_attempts=1)
    tracks.mark_tracked_track_completed(track_id=2)

    assert TrackStateManager(db, dry_run=True).retry_dead_tracks() == 1
    assert _rows(db)[0]["status"] == "DEAD"
    assert tracks.retry_dead_tracks() == 1
    assert [(r["status"], r["attempts"]) for r in _rows(db)] == [("NEW", 0), ("COMPLETED", 0)]


def test_the_retry_dead_option_reaches_the_queue(lib, db, monkeypatch):
    monkeypatch.setattr(LidarrClient, "get_queued_tracks", lambda self, artists: [])
    _track(db, ("A", "T"))
    TrackStateManager(db).record_failed_attempt(1, "x", max_attempts=1)
    _yt_dlp(monkeypatch, None)
    monkeypatch.setattr(Config, "DB_PATH", str(db.path))
    monkeypatch.setattr(Config, "validate", lambda: None)
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)
    monkeypatch.setattr(signal, "signal", lambda number, handler: None)
    monkeypatch.setattr(sys, "argv", ["lyra", "--fallback-only", "--retry-dead"])

    assert main_module.main() == 0
    assert _rows(db)[0]["status"] == "COMPLETED"


# ----------------------------------------------------------- unmounted library


@pytest.fixture
def unmounted(lib, db):
    """An indexed library whose disk is gone, leaving the empty mount point."""
    song = lib / "Owned" / "Song.mp3"
    song.parent.mkdir()
    song.write_bytes(b"x")
    StateManager(db).ensure_library_indexed()
    song.unlink()
    song.parent.rmdir()
    return lib


def test_nothing_is_downloaded_into_an_unmounted_library(unmounted, db, monkeypatch):
    _track(db, ("New", "Song"))
    queries = _yt_dlp(monkeypatch, None)

    _fallback(db)
    StateManager(db).ensure_library_indexed()

    assert queries == []
    assert (_rows(db)[0]["status"], _rows(db)[0]["attempts"]) == ("NEW", 0)
    assert StateManager(db).track_exists("Owned", "Song") is True


def test_a_manual_download_into_an_unmounted_library_is_refused(unmounted, db, monkeypatch):
    queries = _yt_dlp(monkeypatch, None)
    cli = InteractiveDownloader(
        downloader=Downloader(), db_integration=CLIDatabaseIntegration(db_connection=db)
    )

    message = cli._perform_download("u", "New", "Song")

    assert (message.tone, queries) == ("bad", [])
    assert "mounted" in " ".join(message.details)


def test_a_new_library_is_not_an_unmounted_one(lib, db):
    assert StateManager(db).library_is_missing(lib) is False


# --------------------------------------------------------------- one bad track


def test_a_track_whose_folder_cannot_be_made_does_not_stop_the_others(lib, db, monkeypatch):
    (lib / "Bad").write_text("a file where the folder should be")
    _track(db, ("Bad", "One"), ("Good", "Two"))
    _yt_dlp(monkeypatch, None)

    _fallback(db)

    assert [(r["status"], r["attempts"]) for r in _rows(db)] == [("QUEUED_FALLBACK", 1), ("COMPLETED", 0)]


def test_an_unexpected_error_does_not_stop_the_others(lib, db, monkeypatch):
    _track(db, ("Bad", "One"), ("Good", "Two"))
    _yt_dlp(monkeypatch, None)
    real = Downloader.download_track

    def download_track(self, artist, track, **kwargs):
        if artist == "Bad":
            raise RuntimeError("surprise")
        return real(self, artist, track, **kwargs)

    monkeypatch.setattr(Downloader, "download_track", download_track)
    _fallback(db)

    assert [r["status"] for r in _rows(db)] == ["QUEUED_FALLBACK", "COMPLETED"]
    assert "surprise" in _rows(db)[0]["last_error"]
