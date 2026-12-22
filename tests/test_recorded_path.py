"""A recorded download must keep pointing at its file, and must not look like a failure."""

import logging
from unittest.mock import MagicMock

import pytest

from lyra.cli.db_integration import CLIDatabaseIntegration
from lyra.cli.interactive import InteractiveDownloader
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.downloader import Downloader
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator


@pytest.fixture
def store(tmp_path):
    db = DatabaseConnection(tmp_path / "t.db")
    db.initialize()
    return StateManager(db)


def _path(store):
    with store.db.get_connection() as conn:
        return conn.execute("SELECT file_path FROM local_library").fetchone()[0]


def test_recording_a_track_again_without_a_path_keeps_the_path(store):
    store.add_local_track("A", "B", file_path="/music/A/B.mp3")

    store.add_local_track("A", "B")

    assert _path(store) == "/music/A/B.mp3"


def test_recording_a_known_track_again_is_not_a_failure(store, caplog):
    integration = CLIDatabaseIntegration(state_manager=store)
    store.add_local_track("A", "B")

    with caplog.at_level(logging.WARNING):
        assert integration.record_manual_download("A", "B") is True
    assert caplog.records == []


def test_a_write_that_fails_is_reported(store, monkeypatch, caplog):
    integration = CLIDatabaseIntegration(state_manager=store)
    with store.db.get_connection() as conn:
        conn.execute("DROP TABLE local_library")
        conn.commit()

    assert integration.record_manual_download("A", "B") is False
    assert "Failed to record download" in caplog.text


def test_a_failed_refresh_of_a_known_track_is_reported(store, caplog):
    """The old row is still readable, which must not pass for a successful write."""
    integration = CLIDatabaseIntegration(state_manager=store)
    store.add_local_track("A", "B", file_path="/music/old.mp3")
    with store.db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON local_library "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        conn.commit()

    assert integration.record_manual_download("A", "B", file_path="/music/new.mp3") is False
    assert "Failed to record download" in caplog.text

def _downloader_that_writes(path):
    downloader = MagicMock(last_downloaded_path=path, blocked=False)
    downloader.dry_run = False
    downloader.download_manual.return_value = True
    downloader.download_track.return_value = True
    return downloader


def test_a_manual_download_records_where_the_file_is(store, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *args: "")
    cli = InteractiveDownloader(
        downloader=_downloader_that_writes("/music/A/B.mp3"),
        db_integration=CLIDatabaseIntegration(state_manager=store),
    )

    cli._perform_download("url", "A", "B")

    assert _path(store) == "/music/A/B.mp3"


def test_a_fallback_download_records_where_the_file_is(store, monkeypatch):
    monkeypatch.setattr(Config, "FALLBACK_HOURS", -1)
    TrackStateManager(store.db).add_tracked_track(None, "A", "B")

    FallbackOrchestrator(store, _downloader_that_writes("/music/A/B.mp3")).run_fallback()

    assert _path(store) == "/music/A/B.mp3"


@pytest.mark.parametrize("method", ["download_track", "download_manual"])
def test_a_skipped_download_does_not_report_the_previous_file(tmp_path, method):
    (tmp_path / "A").mkdir()
    (tmp_path / "A" / "B.mp3").write_bytes(b"\x00")
    downloader = Downloader(library_path=str(tmp_path))
    downloader.last_downloaded_path = "/music/Other/Song.mp3"

    args = ("url", "A", "B") if method == "download_manual" else ("A", "B")
    assert getattr(downloader, method)(*args) is True

    assert downloader.last_downloaded_path is None
