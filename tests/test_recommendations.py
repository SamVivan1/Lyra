"""From a ListenBrainz recommendation to Lidarr artists and tracked tracks."""

import time

import pytest

from lyra.api.base import APIError
from lyra.api.lidarr import LidarrClient
from lyra.api.listenbrainz import CreditedArtist, ListenBrainzClient, Recommendation
from lyra.api.musicbrainz import MusicBrainzClient
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.orchestrator import ApplicationOrchestrator

DRAKE = CreditedArtist("Drake", "mbid-drake")
SAVAGE = CreditedArtist("21 Savage", "mbid-savage")


class _Response:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _musicbrainz_recording(mbid):
    """The shape of ``/ws/2/recording/<mbid>?inc=artist-credits``."""
    return {
        "id": mbid,
        "title": "Rich Flex",
        "artist-credit": [
            {"name": "Drake", "joinphrase": " & ", "artist": {"id": "mbid-drake", "name": "Drake"}},
            {"name": "21 Savage", "joinphrase": "", "artist": {"id": "mbid-savage", "name": "21 Savage"}},
        ],
    }


# -------------------------------------------------------------- ListenBrainz


def test_recommendations_keep_the_recording_whole(monkeypatch):
    client = ListenBrainzClient("user", "token", rate_limit_delay=0)
    client.musicbrainz = MusicBrainzClient(rate_limit_delay=0)
    monkeypatch.setattr(client, "get_recommended_recording_mbids", lambda: ["rec-1"])
    monkeypatch.setattr(
        "lyra.api.base.requests.get", lambda *a, **k: _Response(_musicbrainz_recording("rec-1"))
    )

    assert client.get_recommendations() == [Recommendation("rec-1", "Rich Flex", (DRAKE, SAVAGE))]


def test_an_unresolved_recording_is_skipped(monkeypatch):
    client = ListenBrainzClient("user", "token", rate_limit_delay=0)
    monkeypatch.setattr(client, "get_recommended_recording_mbids", lambda: ["gone", "rec-1"])
    monkeypatch.setattr(
        client.musicbrainz,
        "get_recording",
        lambda mbid: None if mbid == "gone" else _musicbrainz_recording(mbid),
    )

    assert [r.recording_mbid for r in client.get_recommendations()] == ["rec-1"]


def test_musicbrainz_lookups_are_spaced_by_the_rate_limit(monkeypatch):
    """MusicBrainz allows one request per second and refuses the rest."""
    client = ListenBrainzClient("user", "token", rate_limit_delay=0)
    client.musicbrainz.rate_limit_delay = 0.05
    monkeypatch.setattr(client, "get_recommended_recording_mbids", lambda: ["a", "b", "c"])
    sent = []

    def get(url, **kwargs):
        sent.append(time.time())
        return _Response(_musicbrainz_recording("x"))

    monkeypatch.setattr("requests.get", get)
    client.get_recommendations()

    assert len(sent) == 3
    assert sent[-1] - sent[0] >= 0.09


# -------------------------------------------------------------- orchestrator


class _Lidarr:
    def __init__(self, existing=(), refuses=(), fails=()):
        self.existing, self.refuses, self.fails, self.asked = list(existing), set(refuses), set(fails), []

    def get_existing_artists(self):
        return self.existing

    def add_artist(self, name, artist_mbid=None):
        self.asked.append((name, artist_mbid))
        if name in self.fails:
            raise APIError("Lidarr is busy", 503)
        return name not in self.refuses


@pytest.fixture
def orchestrate(tmp_path, monkeypatch):
    """Run the recommendation step on a real database; return (added, tracked rows)."""
    monkeypatch.setattr(Config, "validate", classmethod(lambda cls: None))
    db = DatabaseConnection(tmp_path / "t.db")
    db.initialize()

    def run(recommendations, lidarr, limit=5):
        orchestrator = ApplicationOrchestrator(db)
        orchestrator.lidarr_client = lidarr
        monkeypatch.setattr(orchestrator.lb_client, "get_recommendations", lambda: recommendations)
        added = orchestrator.add_artists_from_recommendations(limit=limit)
        with db.get_connection() as conn:
            rows = conn.execute("SELECT artist, title, recording_mbid FROM tracked_tracks ORDER BY id")
            return added, [tuple(row) for row in rows]

    return run


def test_a_collaboration_is_tracked_once_with_its_mbid(orchestrate):
    lidarr = _Lidarr()

    added, tracked = orchestrate([Recommendation("rec-1", "Rich Flex", (DRAKE, SAVAGE))], lidarr)

    assert tracked == [("Drake", "Rich Flex", "rec-1")]
    assert added == 2
    assert lidarr.asked == [("Drake", "mbid-drake"), ("21 Savage", "mbid-savage")]


def test_an_artist_is_sent_to_lidarr_once_per_run(orchestrate):
    lidarr = _Lidarr(refuses={"Drake"})
    recommendations = [Recommendation(f"rec-{n}", f"Song {n}", (DRAKE,)) for n in range(3)]

    added, tracked = orchestrate(recommendations, lidarr)

    assert added == 0
    assert len(lidarr.asked) == 1
    assert len(tracked) == 3


def test_the_artist_limit_holds_inside_a_collaboration(orchestrate):
    lidarr = _Lidarr()

    added, _ = orchestrate(
        [Recommendation("rec-1", "Rich Flex", (DRAKE, SAVAGE))], lidarr, limit=1
    )

    assert added == 1
    assert lidarr.asked == [("Drake", "mbid-drake")]


def test_an_artist_lidarr_failed_on_is_not_remembered_as_added(orchestrate):
    recommendation = Recommendation("rec-1", "Hotline Bling", (DRAKE,))

    assert orchestrate([recommendation], _Lidarr(fails={"Drake"})) == (0, [("Drake", "Hotline Bling", "rec-1")])
    assert orchestrate([recommendation], _Lidarr())[0] == 1


def test_an_artist_already_in_lidarr_is_not_added_but_the_track_is_tracked(orchestrate):
    lidarr = _Lidarr(existing=["DRAKE"])

    added, tracked = orchestrate([Recommendation("rec-1", "Hotline Bling", (DRAKE,))], lidarr)

    assert (added, lidarr.asked) == (0, [])
    assert tracked == [("Drake", "Hotline Bling", "rec-1")]


# -------------------------------------------------------------------- Lidarr


def test_lidarr_is_asked_for_the_artist_by_mbid(monkeypatch):
    """Two artists can share a name; the MBID says which one was recommended."""
    client = LidarrClient(url="http://mock-lidarr:8686", api_key="key")
    terms, posted = [], []

    def get(endpoint, params):
        terms.append(params["term"])
        return [{"artistName": "Nirvana", "foreignArtistId": "mbid-seattle"}]

    monkeypatch.setattr(client, "_get", get)
    monkeypatch.setattr(client, "_post", lambda e, p: posted.append(p["foreignArtistId"]) or {"id": 1})

    assert client.add_artist("Nirvana (US)", artist_mbid="mbid-seattle") is True
    assert terms == ["lidarr:mbid-seattle"]
    assert posted == ["mbid-seattle"]
