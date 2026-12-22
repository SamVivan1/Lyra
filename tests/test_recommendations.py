"""From a ListenBrainz recommendation to Lidarr artists and tracked tracks."""

import pytest

from lyra.api.base import APIError
from lyra.api.lidarr import LidarrClient
from lyra.api.listenbrainz import CreditedArtist, ListenBrainzClient, Recommendation
from lyra.config import Config
from lyra.database.connection import DatabaseConnection
from lyra.orchestrator import ApplicationOrchestrator

DRAKE = CreditedArtist("Drake", "mbid-drake")
SAVAGE = CreditedArtist("21 Savage", "mbid-savage")


def _metadata():
    """The shape of one entry of ``/1/metadata/recording/?inc=artist``."""
    return {
        "recording": {"name": "Rich Flex", "length": 239360},
        "artist": {
            "name": "Drake & 21 Savage",
            "artists": [
                {"name": "Drake", "artist_mbid": "mbid-drake", "join_phrase": " & "},
                {"name": "21 Savage", "artist_mbid": "mbid-savage", "join_phrase": ""},
            ],
        },
    }


# -------------------------------------------------------------- ListenBrainz


@pytest.fixture
def listenbrainz(monkeypatch):
    """A client whose server recommends ``offered`` and has no metadata for ``unknown``."""

    def build(offered, unknown=()):
        client = ListenBrainzClient("user", "token", rate_limit_delay=0)
        asked = []

        def get(endpoint, params):
            asked.append((endpoint, params))
            if endpoint.startswith("/cf/recommendation/"):
                return {"payload": {"mbids": [{"recording_mbid": m} for m in offered[:params["count"]]]}}
            return {m: _metadata() for m in params["recording_mbids"].split(",") if m not in unknown}

        monkeypatch.setattr(client, "_get", get)
        monkeypatch.setattr(
            client.musicbrainz, "get_recording", lambda mbid: pytest.fail("MusicBrainz was asked")
        )
        return client, asked

    return build


def test_recommendations_keep_the_recording_whole(listenbrainz):
    client, _ = listenbrainz(["rec-1"])

    assert client.get_recommendations() == [Recommendation("rec-1", "Rich Flex", (DRAKE, SAVAGE))]


def test_an_unresolved_recording_is_skipped(listenbrainz):
    client, _ = listenbrainz(["gone", "rec-1"], unknown={"gone"})

    assert [r.recording_mbid for r in client.get_recommendations()] == ["rec-1"]


def test_the_setting_says_how_many_recommendations_are_read(listenbrainz, monkeypatch):
    """Only the first 10 were read, so a run that knew those found nothing new."""
    monkeypatch.setattr(Config, "RECOMMENDATIONS_PER_RUN", 120)
    offered = [f"rec-{n}" for n in range(200)]
    client, asked = listenbrainz(offered)

    assert [r.recording_mbid for r in client.get_recommendations()] == offered[:120]
    batches = [params["recording_mbids"].split(",") for _, params in asked[1:]]
    assert [len(batch) for batch in batches] == [50, 50, 20]


def test_without_recommendations_no_metadata_is_asked_for(listenbrainz):
    client, asked = listenbrainz([])

    assert client.get_recommendations() == []
    assert len(asked) == 1


# -------------------------------------------------------------- orchestrator


class _Lidarr:
    def __init__(self, existing=None, refuses=(), fails=(), renames=None):
        self.existing, self.refuses, self.fails = dict(existing or {}), set(refuses), set(fails)
        self.renames, self.asked = renames or {}, []

    def get_existing_artists(self):
        return self.existing

    def check_settings(self):
        pass

    def add_artist(self, name, artist_mbid=None):
        self.asked.append((name, artist_mbid))
        if name in self.fails:
            raise APIError("Lidarr is busy", 503)
        return None if name in self.refuses else self.renames.get(name, name)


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
    lidarr = _Lidarr(existing={"another-mbid": "DRAKE"})

    added, tracked = orchestrate([Recommendation("rec-1", "Hotline Bling", (DRAKE,))], lidarr)

    assert (added, lidarr.asked) == (0, [])
    assert tracked == [("Drake", "Hotline Bling", "rec-1")]


def test_an_artist_credited_under_another_name_is_recognised(orchestrate):
    """The library and Lidarr's queue use Lidarr's name, not the one of the credit."""
    lidarr = _Lidarr(existing={"mbid-yonezu": "米津玄師"})
    recommendation = Recommendation("rec-1", "Lemon", (CreditedArtist("Kenshi Yonezu", "mbid-yonezu"),))

    assert orchestrate([recommendation], lidarr) == (0, [("米津玄師", "Lemon", "rec-1")])
    assert lidarr.asked == []


def test_a_new_artist_is_tracked_under_the_name_lidarr_gives_it(orchestrate):
    """Otherwise the next run tracks, and downloads, the same recording again."""
    yonezu = CreditedArtist("Kenshi Yonezu", "mbid-yonezu")
    recommendation = Recommendation("rec-1", "Lemon", (yonezu,))
    tracked = [("米津玄師", "Lemon", "rec-1")]

    assert orchestrate([recommendation], _Lidarr(renames={"Kenshi Yonezu": "米津玄師"})) == (1, tracked)
    assert orchestrate([recommendation], _Lidarr(existing={"mbid-yonezu": "米津玄師"})) == (0, tracked)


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

    assert client.add_artist("Nirvana (US)", artist_mbid="mbid-seattle") == "Nirvana"
    assert terms == ["lidarr:mbid-seattle"]
    assert posted == ["mbid-seattle"]
