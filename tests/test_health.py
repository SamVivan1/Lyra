"""The container health check has to notice a loop whose jobs fail."""

import signal
import sys

import pytest

from lyra import health
from lyra import main as main_module
from lyra.api.base import APIError
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator


@pytest.fixture
def db(tmp_path, monkeypatch):
    conn = DatabaseConnection(tmp_path / "t.db")
    conn.initialize()
    monkeypatch.setattr(Config, "DB_PATH", str(conn.path))
    return conn


class StoppedLoop(BaseException):
    """Ends the endless loop; no handler in it catches this."""


@pytest.fixture
def loop(db, monkeypatch):
    """Run the loop with one outcome per job; return the health after each job."""

    def run(*outcomes, options=()):
        remaining, seen = list(outcomes), []
        run.during_jobs = []

        class Orchestrator:
            def __init__(self, *args, **kwargs):
                pass

            def ensure_library_indexed(self, force_rescan=False):
                pass

            def run_fallback(self, dry_run=False):
                run.during_jobs.append(health.main())
                outcome = remaining.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        def sleep(seconds):
            seen.append(health.main())
            if not remaining:
                raise StoppedLoop

        monkeypatch.setattr(main_module, "ApplicationOrchestrator", Orchestrator)
        monkeypatch.setattr(main_module, "setup_logging", lambda level: None)
        monkeypatch.setattr(main_module.updater, "update", lambda: True)
        monkeypatch.setattr(main_module.time, "sleep", sleep)
        monkeypatch.setattr(signal, "signal", lambda number, handler: None)
        monkeypatch.setattr(Config, "validate", lambda: None)
        monkeypatch.setattr(sys, "argv", ["lyra", "--loop", "--fallback-only", *options])
        with pytest.raises(StoppedLoop):
            main_module.main()
        return seen

    return run


@pytest.mark.parametrize("failure", [APIError("Lidarr is down"), RuntimeError("surprise"), False])
def test_a_failed_job_is_unhealthy_until_one_succeeds(loop, failure):
    assert loop(True, failure, True) == [0, 1, 0]


def test_a_restarted_loop_does_not_inherit_the_old_failure(loop):
    health.record(False)
    assert health.main() == 1

    loop(True)

    assert loop.during_jobs == [0]


def test_a_dry_run_leaves_the_recorded_health_alone(loop):
    health.record(True)
    before = health.status_file().read_bytes()

    loop(False, options=["--dry-run"])

    assert health.status_file().read_bytes() == before


def test_a_dry_run_creates_no_file(loop):
    loop(False, options=["--dry-run"])
    assert not health.status_file().exists()


def test_a_missing_database_is_unhealthy_and_is_not_created(tmp_path, monkeypatch):
    missing = tmp_path / "none.db"
    monkeypatch.setattr(Config, "DB_PATH", str(missing))
    assert health.main() == 1
    assert not missing.exists()


def test_a_damaged_database_is_unhealthy(tmp_path, monkeypatch):
    damaged = tmp_path / "bad.db"
    damaged.write_bytes(b"not a database" * 100)
    monkeypatch.setattr(Config, "DB_PATH", str(damaged))
    assert health.main() == 1


def test_a_half_written_status_is_unhealthy(db):
    health.status_file().write_text("")
    assert health.main() == 1


def test_a_status_that_cannot_be_written_does_not_end_the_loop(db):
    health.status_file().mkdir()
    health.record(True)
    assert health.main() == 1


# ------------------------------------------- what the fallback run reports


class FailingDownloader:
    library_path = "/library"
    last_downloaded_path = None

    def __init__(self, error, blocked=False):
        self.last_error, self.blocked = error, blocked

    def download_track(self, *args, **kwargs):
        return False


@pytest.fixture
def fallback(db, monkeypatch):
    monkeypatch.setattr("lyra.downloader.fallback_orchestrator.DOWNLOAD_PAUSE_S", 0)
    monkeypatch.setattr(StateManager, "library_is_missing", lambda self, path: False)
    for number in range(3):
        TrackStateManager(db).add_tracked_track(None, f"A{number}", f"T{number}")
    return lambda downloader: FallbackOrchestrator(StateManager(db), downloader).run_fallback()


def test_a_blocked_run_fails(fallback):
    assert fallback(FailingDownloader("Sign in to confirm you're not a bot", blocked=True)) is False


def test_the_same_error_in_a_row_fails_the_run(fallback):
    assert fallback(FailingDownloader("ERROR: HTTP Error 403: Forbidden")) is False


def test_unavailable_videos_do_not_fail_the_run(fallback):
    assert fallback(FailingDownloader("ERROR: Video unavailable")) is True


def test_an_unmounted_library_fails_the_run(fallback, monkeypatch):
    monkeypatch.setattr(StateManager, "library_is_missing", lambda self, path: True)
    assert fallback(FailingDownloader("unused")) is False


def test_nothing_to_download_is_a_success(db):
    assert FallbackOrchestrator(StateManager(db), FailingDownloader("unused")).run_fallback() is True
