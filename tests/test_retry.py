"""A failed download is retried later, a limited number of times.

Without a memory of failures every loop tried every missing track again, for
ever; without a timeout one stuck yt-dlp stopped the service.
"""

import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.downloader import Downloader
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator

from .yt_search import search_answer


@pytest.fixture
def db(tmp_path):
    conn = DatabaseConnection(tmp_path / "t.db")
    conn.initialize()
    return conn


@pytest.fixture
def tracks(db):
    """Two tracked tracks, old enough for the fallback."""
    manager = TrackStateManager(db)
    manager.add_tracked_track(None, "Artist", "First")
    manager.add_tracked_track(None, "Artist", "Second")
    with db.get_connection() as conn:
        conn.execute("UPDATE tracked_tracks SET added_at = '2000-01-01T00:00:00+00:00'")
        conn.commit()
    return manager


def _rows(db):
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tracked_tracks ORDER BY id")]


def _yt_dlp_fails_with(monkeypatch, stderr):
    """Every yt-dlp run fails; returns the list of started commands."""
    started = []

    def run(command, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        started.append(command)
        raise subprocess.CalledProcessError(1, command, output="", stderr=stderr)

    monkeypatch.setattr("subprocess.run", run)
    return started


def _fallback(db, tmp_path):
    FallbackOrchestrator(StateManager(db), Downloader(library_path=str(tmp_path / "lib"))).run_fallback()


# ------------------------------------------------------------------- backoff


@pytest.mark.parametrize("attempts_before, hours", [(0, 1), (1, 2), (3, 8), (6, 24)])
def test_each_failure_doubles_the_wait_up_to_a_day(db, tracks, attempts_before, hours):
    with db.get_connection() as conn:
        conn.execute("UPDATE tracked_tracks SET attempts = ?", (attempts_before,))
        conn.commit()

    tracks.record_failed_attempt(1, "no result", max_attempts=99)

    row = _rows(db)[0]
    waited = datetime.fromisoformat(row["next_retry_at"]) - datetime.fromisoformat(row["last_attempt_at"])
    assert waited == timedelta(hours=hours)
    assert (row["status"], row["attempts"], row["last_error"]) == ("QUEUED_FALLBACK", attempts_before + 1, "no result")


def test_a_track_waits_out_its_backoff(db, tracks):
    tracks.record_failed_attempt(1, "no result", max_attempts=5)
    assert [t["title"] for t in tracks.get_pending_tracked_tracks()] == ["Second"]

    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with db.get_connection() as conn:
        conn.execute("UPDATE tracked_tracks SET next_retry_at = ? WHERE id = 1", (past,))
        conn.commit()
    assert len(tracks.get_pending_tracked_tracks()) == 2


def test_the_last_attempt_ends_the_retries(db, tracks):
    tracks.record_failed_attempt(1, "no result", max_attempts=1)

    row = _rows(db)[0]
    assert (row["status"], row["next_retry_at"]) == ("DEAD", None)
    assert [t["title"] for t in tracks.get_pending_tracked_tracks()] == ["Second"]


def test_a_dry_store_records_no_attempt(db, tracks):
    TrackStateManager(db, dry_run=True).record_failed_attempt(1, "no result", max_attempts=1)

    assert (_rows(db)[0]["status"], _rows(db)[0]["attempts"]) == ("NEW", 0)


# ------------------------------------------------------------------ fallback


def test_the_fallback_records_a_failure_and_goes_on(db, tracks, tmp_path, monkeypatch):
    started = _yt_dlp_fails_with(monkeypatch, "ERROR: Video unavailable")

    _fallback(db, tmp_path)
    _fallback(db, tmp_path)

    assert len(started) == 2, "the second run comes before the backoff has elapsed"
    assert [(r["attempts"], r["last_error"]) for r in _rows(db)] == [(1, "ERROR: Video unavailable")] * 2


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: [youtube] x: Sign in to confirm you’re not a bot.",
        "ERROR: unable to download: HTTP Error 429: Too Many Requests",
        "ERROR: Unable to download API page: Failed to resolve 'www.youtube.com'",
    ],
)
def test_a_refusal_that_hits_every_track_stops_the_run_and_costs_no_attempt(
    db, tracks, tmp_path, monkeypatch, stderr
):
    # Otherwise one day of being blocked would use up the attempts of the whole queue.
    started = _yt_dlp_fails_with(monkeypatch, stderr)

    _fallback(db, tmp_path)

    assert len(started) == 1
    assert [(r["status"], r["attempts"]) for r in _rows(db)] == [("QUEUED_FALLBACK", 0)] * 2


# ------------------------------------------------------------------- timeout


def test_a_stuck_download_is_a_failure_and_leaves_no_partial_mp3(tmp_path, monkeypatch):
    def run(command, timeout=None, **kwargs):
        if (found := search_answer(command)) is not None:
            return found
        assert timeout, "yt-dlp was started without a timeout"
        with open(command[command.index("--output") + 1] % {"ext": "mp3"}, "wb") as file:
            file.write(b"half a file")
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr("subprocess.run", run)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Artist", "Song") is False
    assert "timed out" in downloader.last_error
    assert not list(tmp_path.rglob("*.mp3")), "the next run would take it for the finished track"


@pytest.mark.parametrize("call, empty", [("get_search_results", []), ("get_video_info", {})])
def test_a_stuck_lookup_returns_nothing(tmp_path, monkeypatch, call, empty):
    def run(command, timeout=None, **kwargs):
        assert timeout, "yt-dlp was started without a timeout"
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr("subprocess.run", run)

    assert getattr(Downloader(library_path=str(tmp_path)), call)("query") == empty


def test_the_attempt_limit_is_configurable():
    assert Config.FALLBACK_MAX_ATTEMPTS == 5
