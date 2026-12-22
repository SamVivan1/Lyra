"""Which search result is taken when nobody looks at it."""

import json
import subprocess
from unittest.mock import MagicMock

import pytest

from lyra.api.base import APIError
from lyra.database.connection import DatabaseConnection
from lyra.database.state import StateManager
from lyra.database.track_manager import TrackStateManager
from lyra.downloader.downloader import Downloader
from lyra.downloader.fallback_orchestrator import OUTAGE_AFTER, FallbackOrchestrator
from lyra.downloader.search_match import choose_result


def _video(title, uploader="Somebody", seconds=200):
    return {"title": title, "uploader": uploader, "seconds": seconds}


def _fits(artist, title, video, length_s=None):
    return choose_result([video], artist, title, length_s) is not None


@pytest.mark.parametrize(
    "artist, title, video, channel",
    [
        ("Radiohead", "Creep", "Radiohead - Creep", "Radiohead"),
        ("Tycho", "Awake", "Awake", "Tycho - Topic"),
        ("Beyoncé", "Halo", "Halo", "BeyonceVEVO"),
        ("Beyoncé", "Halo", "Halo - Beyonce (Lyrics Video)", "diesper"),
        ("Drake", "Hotline Bling", "Drake- Hotline Bling (Official Audio)", "FUEGO"),
        ("Pink Floyd", "Echoes", "pink floyd echoes lyrics HD", "x"),
        ("宇多田ヒカル", "First Love", "宇多田ヒカル「First Love」Music Video", "x"),
        ("Guns N' Roses", "Don't Cry", "Guns N Roses – Don’t Cry", "x"),
        ("AC/DC", "T.N.T.", "AC/DC - T.N.T. (Official Video)", "x"),
        ("The Beatles", "Help!", "Beatles - Help", "x"),
        ("Rihanna", "Work (feat. Drake)", "Rihanna - Work ft. Drake", "x"),
        ("India.Arie", "Video", "India.Arie - Video", "x"),
        ("Oasis", "Live Forever", "Oasis - Live Forever", "x"),
        ("Billy Joel", "Piano Man", "Billy Joel - Piano Man", "x"),
        ("ATEEZ", "BAD (Japanese Version)", "BAD (Japanese Ver.)", "ATEEZ"),
        ("Muse", "Uprising", "Muse - Uprising (Album Version)", "x"),
        ("YOASOBI", "Idol", "アイドル (Idol)", "YOASOBI"),
        ("X", "ライブ", "X - ライブ", "x"),
        ("Black Sabbath", "Black Sabbath", "Black Sabbath - Black Sabbath", "x"),
        ("Black Sabbath", "Black Sabbath", "Black Sabbath (Official Audio)", "Black Sabbath"),
        ("XXXTENTACION", "???", "XXXTENTACION - ??? (Audio)", "x"),
    ],
)
def test_the_wanted_recording_is_recognised(artist, title, video, channel):
    assert _fits(artist, title, _video(video, channel))


@pytest.mark.parametrize(
    "artist, title, video, channel",
    [
        ("U2", "One", "U2 - One Tree Hill", "U2"),
        ("U2", "One", "Metallica - One", "Metallica"),
        ("Black Sabbath", "Black Sabbath", "Black Sabbath - Paranoid", "Black Sabbath"),
        ("Radiohead", "Creep", "Creep (Acoustic)", "Radiohead"),
        ("Radiohead", "Creep", "Radiohead - Creep (Live at Glastonbury)", "Radiohead"),
        ("Radiohead", "Creep", "Radiohead - Creep (Karaoke Version)", "x"),
        ("Tycho", "Awake", "Tycho - Awake (Full Album)", "x"),
        ("Aphex Twin", "Xtal", "Aphex Twin - Xtal 1 Hour, looped", "x"),
        ("Drake", "Hotline Bling", "Hotline Bling", "Somebody"),
        ("HUNTR/X", "Takedown", "Takedown (Acapella)", "HUNTR/X - Topic"),
        ("Radiohead", "Creep", "Radiohead - Creep (A Cappella)", "x"),
        ("Radiohead", "Creep", "Radiohead - Creep (Vocals Only)", "x"),
        ("Radiohead", "Creep", "Radiohead - Creep (Bass Boosted)", "x"),
        ("Radiohead", "Creep", "Radiohead - Creep (Piano Version)", "x"),
        ("KATSEYE", "Gnarly", "“Gnarly\" MV (Choreography Ver.) | KATSEYE", "KATSEYE"),
        ("ILLIT", "Magnetic", "ILLIT - Magnetic (Dance Practice)", "ILLIT"),
        ("ATEEZ", "BAD", "BAD (Japanese Ver.)", "ATEEZ"),
        ("ILLIT", "빌려온 고양이", "아일릿(ILLIT) - 빌려온 고양이 좌우음성", "x"),
        ("YOASOBI", "アイドル", "YOASOBI - アイドル 歌ってみた", "x"),
        ("Taylor Swift", "Style", "Taylor Swift - Style (Taylor's Version)", "Taylor Swift"),
    ],
)
def test_another_recording_is_refused(artist, title, video, channel):
    assert not _fits(artist, title, _video(video, channel))


@pytest.mark.parametrize(
    "seconds, length_s, fits",
    [(268, 267, True), (282, 267, True), (296, 267, False), (225, 267, False),
     (2185, None, False), (1416, None, True), (None, 267, False), (None, None, False)],
)
def test_the_length_has_to_fit(seconds, length_s, fits):
    assert _fits("A", "Song", _video("A - Song", seconds=seconds), length_s) is fits


def test_a_title_without_unexplained_words_is_preferred():
    strange = _video("ILLIT - Magnetic (자석)", "ILLIT", seconds=160)
    plain = _video("ILLIT - Magnetic (Official Audio)", "Somebody", seconds=170)

    assert choose_result([strange, plain], "ILLIT", "Magnetic", 160) is plain
    assert choose_result([strange], "ILLIT", "Magnetic", 160) is strange


def test_a_translation_that_only_mentions_the_title_comes_last():
    spanish = _video("Letal (Takedown)", "HUNTR/X - Topic", seconds=183)
    wanted = _video("“Takedown” KPop Demon Hunters (Soundtrack from the Netflix Film) | HUNTR/X", "x", seconds=190)

    assert choose_result([spanish, wanted], "HUNTR/X", "Takedown", 182) is wanted


def test_the_closest_length_wins_and_then_the_artists_own_channel():
    far, other, own = _video("A - Song", "A", 280), _video("A - Song", "x", 268), _video("Song", "A", 266)

    assert choose_result([far, other, own], "A", "Song", 267) is own
    assert choose_result([other, far], "A", "Song", 267) is other
    assert choose_result([other, own], "A", "Song") is own
    assert choose_result([], "A", "Song") is None


# ----------------------------------------------------------------- downloading


def _yt_dlp(monkeypatch, *videos, search_error=""):
    """Fake yt-dlp with these search results; return the addresses it downloaded."""
    downloaded = []

    def run(command, **kwargs):
        if command[-1].startswith("ytsearch"):
            lines = [json.dumps({"title": t, "channel": c, "duration": s, "url": u}) for t, c, s, u in videos]
            return subprocess.CompletedProcess(command, int(bool(search_error)), "\n".join(lines), search_error)
        downloaded.append(command[-1])
        with open(command[command.index("--output") + 1] % {"ext": "mp3"}, "wb") as file:
            file.write(b"ID3\x04\x00\x00\x00\x00\x00\x00")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    return downloaded


LIVE = ("Muse - Uprising (Live)", "Muse", 300, "https://youtu.be/live")
STUDIO = ("Muse - Uprising", "x", 303, "https://youtu.be/studio")


def test_the_matching_video_is_downloaded_and_not_the_first(tmp_path, monkeypatch):
    downloaded = _yt_dlp(monkeypatch, LIVE, STUDIO)

    assert Downloader(library_path=str(tmp_path)).download_track("Muse", "Uprising") is True
    assert downloaded == ["https://youtu.be/studio"]


def test_no_match_downloads_nothing(tmp_path, monkeypatch):
    downloaded = _yt_dlp(monkeypatch, LIVE)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Muse", "Uprising") is False
    assert downloader.last_error == "no matching video among 1 search results"
    assert (downloaded, downloader.blocked, list(tmp_path.iterdir())) == ([], False, [])


def test_a_refused_search_is_an_outage(tmp_path, monkeypatch):
    _yt_dlp(monkeypatch, search_error="ERROR: HTTP Error 429: Too Many Requests")
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_track("Muse", "Uprising") is False
    assert downloader.blocked is True


# -------------------------------------------------------------------- fallback


@pytest.fixture
def db(tmp_path):
    conn = DatabaseConnection(tmp_path / "t.db")
    conn.initialize()
    return conn


def _attempts(db):
    with db.get_connection() as conn:
        return [row[0] for row in conn.execute("SELECT attempts FROM tracked_tracks ORDER BY id")]


def test_tracks_without_a_match_are_no_outage(db, tmp_path, monkeypatch):
    _yt_dlp(monkeypatch, LIVE)
    for n in range(OUTAGE_AFTER + 1):
        TrackStateManager(db).add_tracked_track(None, "Muse", f"T{n}")

    FallbackOrchestrator(StateManager(db), Downloader(library_path=str(tmp_path / "lib"))).run_fallback()

    assert _attempts(db) == [1] * (OUTAGE_AFTER + 1)


@pytest.mark.parametrize(
    "answer, length_s",
    [({"length": 303000}, 303.0), ({"length": None}, None), (None, None), (APIError("busy", 503), None)],
)
def test_the_length_comes_from_musicbrainz_when_it_can(db, tmp_path, answer, length_s):
    TrackStateManager(db).add_tracked_track("rec-1", "Muse", "Uprising")
    downloader = MagicMock(library_path=tmp_path / "lib", last_downloaded_path="/x.mp3", blocked=False)
    musicbrainz = MagicMock()
    musicbrainz.get_recording.side_effect = [answer]

    FallbackOrchestrator(StateManager(db), downloader, musicbrainz_client=musicbrainz).run_fallback()

    downloader.download_track.assert_called_once_with("Muse", "Uprising", dry_run=False, length_s=length_s)


def test_a_dry_run_does_not_ask_for_the_length(db, tmp_path):
    TrackStateManager(db).add_tracked_track("rec-1", "Muse", "Uprising")
    musicbrainz = MagicMock()

    FallbackOrchestrator(
        StateManager(db), MagicMock(library_path=tmp_path / "lib"), musicbrainz_client=musicbrainz
    ).run_fallback(dry_run=True)

    musicbrainz.get_recording.assert_not_called()
