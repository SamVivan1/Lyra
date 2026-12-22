"""What keeps the service alive when nobody watches it."""

import os
import sqlite3
import subprocess
import sys
from datetime import date

import pytest
import requests

from lyra import health, notify
from lyra import main as main_module
from lyra.api.base import APIError
from lyra.api.lidarr import LidarrClient
from lyra.api.listenbrainz import CreditedArtist, ListenBrainzClient, Recommendation
from lyra.config import Config
from lyra.database.errors import DatabaseFileError
from lyra.database.maintenance import back_up_daily
from lyra.downloader import updater
from tests.test_health import db, loop  # noqa: F401
from tests.test_recommendations import _Lidarr, orchestrate  # noqa: F401

# ------------------------------------------------------------- notifications


@pytest.fixture
def sent(monkeypatch):
    """Collect the messages; ``delivered`` says how each attempt ends."""
    messages, messages_ok = [], []

    def send(message):
        messages.append(message)
        return messages_ok.pop(0) if messages_ok else True

    monkeypatch.setattr(notify, "send", send)
    return messages, messages_ok


def test_only_a_change_is_reported(loop, sent):  # noqa: F811
    loop(True, False, False, True, True)
    assert sent[0] == ["Lyra: the last job failed. See the log.", "Lyra works again."]


def test_a_message_that_was_not_delivered_is_sent_again(loop, sent):  # noqa: F811
    sent[1].extend([False, True])
    loop(False, False, False)
    assert len(sent[0]) == 2


def test_recovery_after_a_restart_is_reported(loop, sent):  # noqa: F811
    health.record(False)
    loop(True)
    assert sent[0] == ["Lyra works again."]


def test_a_dry_run_reports_and_maintains_nothing(loop, sent, db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main_module, "_maintain", lambda due: pytest.fail("a dry run maintained"))
    loop(False, options=["--dry-run"])
    assert sent[0] == []


def test_the_secret_address_stays_out_of_the_log(monkeypatch, caplog):
    monkeypatch.setattr(Config, "NOTIFY_URL", "https://ntfy.example/secret-topic")

    def post(url, **kwargs):
        raise requests.exceptions.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr(requests, "post", post)
    assert notify.send("hello") is False
    assert "ConnectionError" in caplog.text
    assert "secret-topic" not in caplog.text


def test_without_an_address_nothing_is_sent(monkeypatch):
    monkeypatch.setattr(Config, "NOTIFY_URL", "")
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("sent"))
    assert notify.send("hello") is True


def test_an_unusable_database_is_reported_once(tmp_path, sent, monkeypatch):
    monkeypatch.setattr(Config, "DB_PATH", str(tmp_path / "bad.db"))
    (tmp_path / "bad.db").write_bytes(b"not a database" * 100)
    monkeypatch.setattr(Config, "validate", lambda: None)
    monkeypatch.setattr(main_module, "setup_logging", lambda level: None)
    monkeypatch.setattr(main_module, "_exit_on_sigterm", lambda: None)
    monkeypatch.setattr(sys, "argv", ["lyra", "--loop"])
    assert [main_module.main(), main_module.main()] == [1, 1]
    assert len(sent[0]) == 1


# ------------------------------------------------------------------ watchdog


def test_a_hung_job_ends_the_process(tmp_path):
    """In a process of its own, because the watchdog ends it."""
    script = """
import sys, threading
from lyra import main, notify
from lyra.config import Config
class Hung:
    def __init__(self, *a, **k): pass
    def ensure_library_indexed(self, force_rescan=False): threading.Event().wait(60)
main.ApplicationOrchestrator = Hung
main.updater.update = lambda: True
notify.send = lambda message: print("SENT", message, flush=True) or True
Config.validate = lambda: None
Config.JOB_TIMEOUT_HOURS = 1 / 3600
sys.argv = ["lyra", "--loop"]
main.main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=50, cwd=tmp_path,
        env={**os.environ, "DB_PATH": str(tmp_path / "t.db"), "LOG_FILE": str(tmp_path / "l.log")}
    )
    assert result.returncode == 1, result.stderr
    assert "SENT Lyra: a job hung" in result.stdout
    assert (tmp_path / "lyra.health").read_text() == health.FAILED


def test_a_job_that_ends_stops_its_watchdog(loop, monkeypatch):  # noqa: F811
    timers = []

    class Timer:
        def __init__(self, *args):
            self.running = False
            timers.append(self)

        def start(self):
            self.running = True

        def cancel(self):
            self.running = False

    monkeypatch.setattr(main_module.threading, "Timer", Timer)
    loop(True, RuntimeError("surprise"))
    assert [timer.running for timer in timers] == [False, False]


# ------------------------------------------------------------------- backups


def test_the_backup_holds_the_rows_and_stands_alone(db):  # noqa: F811
    with db.get_connection() as conn:
        conn.execute("INSERT INTO artists (artist_name, added_at) VALUES ('AFX', '2026-01-01')")
        conn.commit()
        backup = back_up_daily(db.path, keep=7)

    assert backup.name == f"t-{date.today().isoformat()}.db"
    assert [path.name for path in backup.parent.iterdir()] == [backup.name]
    with sqlite3.connect(backup) as copy:
        assert copy.execute("SELECT artist_name FROM artists").fetchall() == [("AFX",)]


def test_one_backup_a_day_and_only_the_newest_stay(db):  # noqa: F811
    folder = db.path.with_name("backups")
    folder.mkdir()
    for name in ("t-2026-01-01.db", "t-2026-01-02.db", "t-notes.db", "other-2026-01-01.db"):
        (folder / name).write_text("x")

    assert back_up_daily(db.path, keep=2) is not None
    assert back_up_daily(db.path, keep=2) is None

    today = f"t-{date.today().isoformat()}.db"
    assert {path.name for path in folder.iterdir()} == {"t-2026-01-02.db", today, "t-notes.db", "other-2026-01-01.db"}


def test_a_failed_backup_removes_no_old_one(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "bad-2026-01-01.db").write_text("x")
    (tmp_path / "bad.db").write_bytes(b"not a database" * 100)

    with pytest.raises(DatabaseFileError):
        back_up_daily(tmp_path / "bad.db", keep=1)
    assert [path.name for path in folder.iterdir()] == ["bad-2026-01-01.db"]


def test_no_backup_when_none_are_kept(db):  # noqa: F811
    assert back_up_daily(db.path, keep=0) is None
    assert not db.path.with_name("backups").exists()


def test_a_failed_backup_makes_the_loop_unhealthy(loop, monkeypatch):  # noqa: F811
    def fail(path, keep):
        raise DatabaseFileError(path, "back up", "disk full")

    monkeypatch.setattr(main_module, "back_up_daily", fail)
    assert loop(True) == [1]


# ------------------------------------------------------------ yt-dlp updates


@pytest.fixture
def pypi(tmp_path, monkeypatch):
    """PyPI offers ``version``; pip writes a yt-dlp that says ``says``."""
    monkeypatch.setattr(Config, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(updater, "_bundled", lambda: (2026, 1, 29))
    installs = []

    def offer(version, says=None):
        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return {"info": {"version": version}}

        real_run = subprocess.run

        def run(command, **kwargs):
            if "pip" not in command:
                return real_run(command, **kwargs)
            installs.append(command[-1])
            package = tmp_path / command[command.index("--target") + 1] / "yt_dlp"
            package.mkdir(parents=True)
            (package / "__main__.py").write_text(f"print('{says or version}')")
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(requests, "get", lambda url, timeout: Response())
        monkeypatch.setattr(updater.subprocess, "run", run)
        result = updater.update()
        monkeypatch.setattr(updater.subprocess, "run", real_run)
        return result

    offer.installs, offer.folder = installs, tmp_path / "yt-dlp"
    return offer


def test_a_newer_release_is_installed_once_and_used(pypi):
    assert updater.command()[1:] == ["-m", "yt_dlp"]
    assert pypi("2026.3.1", says="2026.03.01") and pypi("2026.3.1")

    assert pypi.installs == ["yt-dlp[default]==2026.3.1"]
    assert updater.command()[1] == str(pypi.folder / "2026.3.1" / "yt_dlp" / "__main__.py")


def test_a_release_that_does_not_run_is_not_used(pypi):
    assert pypi("2026.3.1", says="something else") is False
    assert updater.command()[1:] == ["-m", "yt_dlp"]
    assert list(pypi.folder.iterdir()) == []


def test_a_newer_image_wins_over_an_old_update(pypi, monkeypatch):
    assert pypi("2026.3.1")
    monkeypatch.setattr(updater, "_bundled", lambda: (2026, 10, 1))
    assert updater.command()[1:] == ["-m", "yt_dlp"]


def test_the_version_before_stays_for_a_running_download(pypi):
    for version in ("2026.3.1", "2026.9.1", "2026.10.1"):
        assert pypi(version)
    assert {path.name for path in pypi.folder.iterdir()} == {"2026.9.1", "2026.10.1"}


@pytest.mark.parametrize("version", ["../../evil", "1.0; rm", ""])
def test_a_strange_version_is_refused(pypi, version):
    assert pypi(version) is False
    assert pypi.installs == []


def test_an_unreachable_pypi_is_no_failed_job(loop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main_module.updater, "update", lambda: False)
    assert loop(True) == [0]


def test_updates_can_be_switched_off(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Config, "YTDLP_AUTO_UPDATE", False)
    monkeypatch.setattr(updater, "update", lambda: pytest.fail("updated"))
    assert main_module._maintain(True) == (True, False)


# ------------------------------------------------- what is sent to Lidarr


def _recommend(*names):
    return [Recommendation(f"rec-{name}", f"Song {name}", (CreditedArtist(name, f"mbid-{name}"),)) for name in names]


def test_the_daily_limit_holds_across_runs(orchestrate, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Config, "MAX_ARTISTS_PER_DAY", 3)
    lidarr = _Lidarr()

    assert orchestrate(_recommend("A", "B"), lidarr, limit=2)[0] == 2
    assert orchestrate(_recommend("C", "D"), lidarr, limit=2)[0] == 1
    assert orchestrate(_recommend("E"), lidarr, limit=2)[0] == 0
    assert [name for name, _ in lidarr.asked] == ["A", "B", "C"]


def test_yesterdays_artists_do_not_count(orchestrate, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(Config, "MAX_ARTISTS_PER_DAY", 1)
    with sqlite3.connect(tmp_path / "t.db") as conn:
        conn.execute("INSERT INTO artists (artist_name, added_at) VALUES ('Old', '2026-01-01T00:00:00+00:00')")
    assert orchestrate(_recommend("A"), _Lidarr())[0] == 1


def test_zero_means_no_daily_limit(orchestrate, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Config, "MAX_ARTISTS_PER_DAY", 0)
    assert orchestrate(_recommend(*"ABCDEFG"), _Lidarr(), limit=7)[0] == 7


def test_past_the_limit_only_known_artists_are_tracked(orchestrate):  # noqa: F811
    """The track of a waiting artist would be downloaded before Lidarr gets the artist."""
    lidarr = _Lidarr({"mbid-Known": "Known"})
    added, tracked = orchestrate(_recommend("New", "Known"), lidarr, limit=0)
    assert added == 0
    assert [row[0] for row in tracked] == ["Known"]


@pytest.fixture
def lidarr_with(monkeypatch):
    def build(folder="/music/", quality=1, metadata=1):
        client = LidarrClient(url="http://lidarr", api_key="key")
        answers = {
            "/api/v1/rootfolder": [{"path": folder}],
            "/api/v1/qualityprofile": [{"id": quality, "name": "Any"}],
            "/api/v1/metadataprofile": [{"id": metadata, "name": "Standard"}],
        }
        monkeypatch.setattr(client, "_get", lambda endpoint: answers[endpoint])
        return client

    monkeypatch.setattr(Config, "LIDARR_ROOT_FOLDER_PATH", "/music")
    monkeypatch.setattr(Config, "QUALITY_PROFILE_ID", 1)
    monkeypatch.setattr(Config, "METADATA_PROFILE_ID", 1)
    return build


def test_settings_lidarr_knows_pass(lidarr_with):
    lidarr_with().check_settings()


@pytest.mark.parametrize("has, named", [
    ({"folder": "/data"}, "LIDARR_ROOT_FOLDER_PATH"),
    ({"quality": 4}, "QUALITY_PROFILE_ID"),
    ({"metadata": 4}, "METADATA_PROFILE_ID"),
])
def test_a_setting_lidarr_does_not_know_is_named(lidarr_with, has, named):
    with pytest.raises(APIError, match=named):
        lidarr_with(**has).check_settings()


def test_the_contact_is_sent_when_there_is_one(monkeypatch):
    monkeypatch.setattr(Config, "MUSICBRAINZ_CONTACT", "me@example.com")
    client = ListenBrainzClient("user", "token")
    assert client.headers["User-Agent"] == "Lyra/1.0 (me@example.com)"
    assert client.musicbrainz.headers["User-Agent"] == "Lyra/1.0 (me@example.com)"

