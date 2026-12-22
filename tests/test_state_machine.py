"""From a missing track to a file, with Lidarr asked first."""

import importlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import lyra.config
from lyra import main as main_module
from lyra.api.base import APIError
from lyra.api.lidarr import LidarrClient, QueuedTrack
from lyra.api.listenbrainz import CreditedArtist, Recommendation
from lyra.api.musicbrainz import MusicBrainzClient
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.fallback_orchestrator import FallbackOrchestrator
from lyra.orchestrator import ApplicationOrchestrator


@pytest.fixture
def db(tmp_path):
    conn = DatabaseConnection(tmp_path / "t.db")
    conn.initialize()
    return conn


@pytest.fixture
def downloader(tmp_path):
    return MagicMock(library_path=tmp_path / "lib", last_downloaded_path="/x.mp3", last_error=None, blocked=False)


def _lidarr(*queued):
    client = MagicMock()
    client.get_queued_tracks.return_value = list(queued)
    return client


def _fallback(db, downloader, lidarr=None, **kwargs):
    FallbackOrchestrator(StateManager(db), downloader, lidarr_client=lidarr).run_fallback(**kwargs)


def _rows(db):
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tracked_tracks ORDER BY id")]


def _set(db, **values):
    with db.get_connection() as conn:
        for column, value in values.items():
            conn.execute(f"UPDATE tracked_tracks SET {column} = ?", (value,))
        conn.commit()


def _hours_ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _downloaded(downloader):
    return [call.args[1] for call in downloader.download_track.call_args_list]


# ------------------------------------------------------------- asking Lidarr


def test_a_track_lidarr_is_not_downloading_is_fetched_at_once(db, downloader):
    TrackStateManager(db).add_tracked_track("rec-1", "Muse", "Uprising")

    _fallback(db, downloader, _lidarr())

    assert _downloaded(downloader) == ["Uprising"]
    assert _rows(db)[0]["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "queued",
    [QueuedTrack("Other credit", "Other title", "rec-1"), QueuedTrack("MUSE", "Don’t Stop", None)],
)
def test_a_track_lidarr_is_downloading_waits(db, downloader, queued):
    TrackStateManager(db).add_tracked_track("rec-1", "Muse", "Don't stop")
    TrackStateManager(db).add_tracked_track(None, "Muse", "Another")

    _fallback(db, downloader, _lidarr(queued))

    assert _downloaded(downloader) == ["Another"]
    assert [r["status"] for r in _rows(db)] == ["WAITING_LIDARR", "COMPLETED"]


def test_the_wait_starts_once_and_ends_after_fallback_hours(db, downloader):
    TrackStateManager(db).add_tracked_track("rec-1", "Muse", "Uprising")
    lidarr = _lidarr(QueuedTrack("Muse", "Uprising", "rec-1"))
    _fallback(db, downloader, lidarr)

    earlier = _hours_ago(23)
    _set(db, lidarr_checked_at=earlier)
    _fallback(db, downloader, lidarr)
    assert (_rows(db)[0]["status"], _rows(db)[0]["lidarr_checked_at"]) == ("WAITING_LIDARR", earlier)

    _set(db, lidarr_checked_at=_hours_ago(25))
    _fallback(db, downloader, lidarr)
    assert _rows(db)[0]["status"] == "COMPLETED"


def test_a_lidarr_that_is_down_stops_the_run(db, downloader):
    TrackStateManager(db).add_tracked_track(None, "Muse", "Uprising")
    lidarr = MagicMock()
    lidarr.get_queued_tracks.side_effect = APIError("refused")

    with pytest.raises(APIError):
        _fallback(db, downloader, lidarr)

    downloader.download_track.assert_not_called()
    assert _rows(db)[0]["status"] == "NEW"


def test_the_artist_added_in_this_run_is_left_for_the_next_one(db, downloader, monkeypatch):
    monkeypatch.setattr(Config, "validate", classmethod(lambda cls: None))
    app = ApplicationOrchestrator(db)
    app.fallback_orchestrator.downloader = downloader
    app.lidarr_client = _lidarr()
    app.lidarr_client.get_existing_artists.return_value = {"mbid-known": "Known"}
    app.lidarr_client.add_artist.side_effect = lambda name, artist_mbid: {
        "Added": "Added", "Unknown to Lidarr": None
    }.get(name) if name != "Busy" else (_ for _ in ()).throw(APIError("busy", 503))
    app.lb_client = MagicMock()
    app.lb_client.get_recommendations.return_value = [
        Recommendation(name, name, (CreditedArtist(name, None),))
        for name in ("Added", "Busy", "Unknown to Lidarr", "Known")
    ]

    app.add_artists_from_recommendations()
    app.run_fallback()

    assert sorted(_downloaded(downloader)) == ["Known", "Unknown to Lidarr"]
    assert [r["status"] for r in _rows(db)][:2] == ["NEW", "NEW"]


def test_an_artist_lidarr_keeps_failing_on_is_not_held_for_ever(db, downloader):
    TrackStateManager(db).add_tracked_track(None, "Busy", "Song")
    _set(db, added_at=_hours_ago(25))

    _fallback(db, downloader, _lidarr(), held_artists={"BUSY"})

    assert _downloaded(downloader) == ["Song"]


def test_a_dry_run_changes_no_status(db, downloader):
    for title in ("waits", "goes"):
        TrackStateManager(db).add_tracked_track(None, "Muse", title)
    before = _rows(db)

    _fallback(db, downloader, _lidarr(QueuedTrack("Muse", "waits", None)), dry_run=True)

    assert _downloaded(downloader) == ["goes"]
    assert _rows(db) == before


# ------------------------------------------------------------------ the queue


def test_one_run_downloads_a_limited_number(db, downloader, monkeypatch):
    monkeypatch.setattr(Config, "FALLBACK_MAX_PER_RUN", 2)
    for n in range(5):
        TrackStateManager(db).add_tracked_track(None, "Muse", f"T{n}")

    _fallback(db, downloader)
    assert _downloaded(downloader) == ["T0", "T1"]
    _fallback(db, downloader)
    assert _downloaded(downloader) == ["T0", "T1", "T2", "T3"]


def test_only_one_process_gets_a_track(db):
    first, second = TrackStateManager(db), TrackStateManager(db)
    first.add_tracked_track(None, "Muse", "Uprising")
    first.queue_for_fallback(1)

    assert (first.claim(1), second.claim(1)) == (True, False)
    assert second.get_pending_tracked_tracks() == []


def test_a_track_taken_by_another_process_is_skipped(db, downloader):
    tracks = TrackStateManager(db)
    tracks.add_tracked_track(None, "Muse", "T0")
    tracks.add_tracked_track(None, "Muse", "T1")

    def download(artist, title, **kwargs):
        if title == "T0":  # meanwhile, elsewhere
            assert tracks.claim(2) is True
        return True

    downloader.download_track.side_effect = download
    _fallback(db, downloader)

    assert _downloaded(downloader) == ["T0"]
    assert [r["status"] for r in _rows(db)] == ["COMPLETED", "RUNNING"]


@pytest.mark.parametrize("hours, status", [(1, "RUNNING"), (3, "COMPLETED")])
def test_a_download_whose_process_died_is_queued_again(db, downloader, hours, status):
    TrackStateManager(db).add_tracked_track(None, "Muse", "Uprising")
    _set(db, status="RUNNING", last_attempt_at=_hours_ago(hours))

    _fallback(db, downloader)

    assert _rows(db)[0]["status"] == status


def test_a_stopped_process_leaves_nothing_claimed(db, downloader):
    for title in ("T0", "T1"):
        TrackStateManager(db).add_tracked_track(None, "Muse", title)
    downloader.last_error = "ERROR: x"
    downloader.download_track.side_effect = [False, SystemExit(143)]

    with pytest.raises(SystemExit):
        _fallback(db, downloader)

    assert [(r["status"], r["attempts"]) for r in _rows(db)] == [("QUEUED_FALLBACK", 0)] * 2


# --------------------------------------------------------------- Lidarr client


def _client(monkeypatch, answers):
    client = LidarrClient(url="http://lidarr", api_key="key")
    asked = []

    def get(endpoint, params=None):
        asked.append((endpoint, (params or {}).get("page") or (params or {}).get("albumId")))
        return answers(endpoint, params)

    monkeypatch.setattr(client, "_get", get)
    return client, asked


def _item(album, artist, state="downloading"):
    return {"albumId": album, "artist": {"artistName": artist}, "trackedDownloadState": state}


def test_the_whole_queue_is_read_but_only_the_wanted_albums(monkeypatch):
    pages = {1: [_item(1, "Muse"), _item(1, "Muse")], 2: [_item(2, "Other"), _item(3, "MUSE", "importFailed")],
             3: [{"title": "unknown artist"}]}

    def answers(endpoint, params):
        if endpoint == "/api/v1/queue":
            return {"totalRecords": 5, "records": pages[params["page"]]}
        return [{"title": "Uprising", "foreignRecordingId": "rec-1"}]

    client, asked = _client(monkeypatch, answers)

    assert client.get_queued_tracks({"muse"}) == [QueuedTrack("Muse", "Uprising", "rec-1")]
    assert asked == [("/api/v1/queue", n) for n in (1, 2, 3)] + [("/api/v1/track", 1)]


@pytest.mark.parametrize("call", [lambda c: c.get_queued_tracks({"a"}), lambda c: c.get_existing_artists()])
def test_a_strange_answer_is_an_error_and_not_an_empty_lidarr(monkeypatch, call):
    client, _ = _client(monkeypatch, lambda endpoint, params: None)

    with pytest.raises(APIError):
        call(client)


@pytest.mark.parametrize("status, outcome", [(400, False), (503, APIError)])
def test_a_refused_artist_is_told_from_a_failing_lidarr(monkeypatch, status, outcome):
    client, _ = _client(monkeypatch, lambda endpoint, params: [{"artistName": "Muse"}])

    def post(endpoint, payload):
        raise APIError("no", status)

    monkeypatch.setattr(client, "_post", post)
    if outcome is False:
        assert client.add_artist("Muse") is None
    else:
        with pytest.raises(APIError):
            client.add_artist("Muse")


# ----------------------------------------------------------------- MusicBrainz


def test_a_search_asks_twice_at_most_and_always_for_the_artist(monkeypatch):
    client = MusicBrainzClient(rate_limit_delay=0)
    queries = []
    monkeypatch.setattr(client, "_get", lambda endpoint, params: queries.append(params["query"]))

    assert client.search_recording("Muse", 'Say "Hi" (Official Video)') == []
    assert queries == [
        'recording:"Say \\"Hi\\" (Official Video)" AND artist:"Muse"',
        'recording:"Say \\"Hi\\"" AND artist:"Muse"',
    ]
    queries.clear()
    client.search_recording("Muse", "Uprising")
    assert len(queries) == 1


# ---------------------------------------------------------------- main, config


@pytest.fixture
def run_main(db, downloader, monkeypatch):
    monkeypatch.setattr(Config, "DB_PATH", str(db.path))
    monkeypatch.setattr(Config, "library_paths", lambda: [])
    monkeypatch.setattr(Config, "validate", classmethod(lambda cls: None))
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)
    monkeypatch.setattr(main_module, "_exit_on_sigterm", lambda: None)
    monkeypatch.setattr("lyra.downloader.fallback_orchestrator.Downloader", lambda: downloader)

    def run(*arguments):
        monkeypatch.setattr(sys, "argv", ["lyra", *arguments])
        return main_module.main()

    return run


def _raise(*args, **kwargs):
    raise APIError("down")


def test_the_fallback_runs_although_listenbrainz_is_down(db, downloader, run_main, monkeypatch):
    TrackStateManager(db).add_tracked_track(None, "Muse", "Uprising")
    monkeypatch.setattr(Config, "LISTENBRAINZ_USERNAME", "user")
    monkeypatch.setattr("lyra.api.listenbrainz.ListenBrainzClient._get", _raise)
    monkeypatch.setattr(LidarrClient, "get_queued_tracks", lambda self, artists: [])

    assert run_main() == 1
    assert _downloaded(downloader) == ["Uprising"]


def test_a_lidarr_that_is_down_ends_in_a_failure_code(db, downloader, run_main, monkeypatch):
    TrackStateManager(db).add_tracked_track(None, "Muse", "Uprising")
    monkeypatch.setattr(LidarrClient, "_get", _raise)

    assert run_main("--fallback-only") == 1
    downloader.download_track.assert_not_called()


@pytest.fixture
def reload_config(tmp_path, monkeypatch):
    """Read the settings again in another folder, as a new process there would."""
    def reload(env_text, **environment):
        for name in ("DB_PATH", "LOG_FILE", "FALLBACK_HOURS"):
            monkeypatch.delenv(name, raising=False)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        (tmp_path / "home").mkdir(exist_ok=True)
        (tmp_path / "home" / ".env").write_text(env_text)
        monkeypatch.chdir(tmp_path / "home")
        spec = importlib.util.spec_from_file_location("config_under_test", lyra.config.__file__)
        module = importlib.util.module_from_spec(spec)
        with monkeypatch.context() as patch:
            patch.setattr("os.environ", {**__import__("os").environ})
            spec.loader.exec_module(module)
        return module.Config

    return reload


def test_the_database_and_the_log_have_one_place(reload_config, tmp_path):
    config = reload_config("DB_PATH=data/x.db\n")

    assert config.DB_PATH == str(tmp_path / "home" / "data" / "x.db")
    assert config.LOG_FILE == str(tmp_path / "home" / "data" / "lyra.log")


def test_a_setting_that_is_no_number_is_named(reload_config):
    config = reload_config("", FALLBACK_HOURS="a day")

    assert config.FALLBACK_HOURS == 24
    with pytest.raises(ValueError, match="FALLBACK_HOURS must be a number, not 'a day'"):
        config.validate()
