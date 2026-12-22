"""The interactive mode, from the keyboard to the file.

The flow is driven through a scripted terminal, so these tests name what the
operator chooses and not which keys are pressed. The terminal itself is tested
on a real pseudo-terminal further down.
"""

import io
import logging
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from lyra.cli import io as terminal
from lyra.cli.db_integration import CLIDatabaseIntegration, LibraryOverview
from lyra.cli.interactive import InteractiveDownloader, _check_date, _check_track_number, _check_url
from lyra.cli.views import DownloadView, HomeView, MessageView, ResultsView, ReviewView, frame
from lyra.database.connection import DatabaseConnection
from lyra.database.track_manager import TrackStateManager
from lyra.downloader import downloader as downloader_module
from lyra.downloader.downloader import Downloader, DownloadProgress, parse_progress

VIDEO = {
    "title": "Nina Simone - Feeling Good (Official Audio)",
    "uploader": "Nina Simone",
    "duration": "2:54",
    "url": "https://example.invalid/w",
}


class ScriptedIO:
    """Answers from a list, and keeps every screen it was shown."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.views = []
        self.farewell = None

    def open(self, dry_run):
        pass

    def close(self, farewell):
        self.farewell = list(farewell)

    def _next(self):
        answer = self.answers.pop(0)
        if answer is KeyboardInterrupt:
            raise KeyboardInterrupt
        return answer

    def pick(self, view, start=0):
        self.views.append((view, start))
        answer = self._next()
        if isinstance(answer, str) and answer not in view.keys:
            return next(i for i, choice in enumerate(view.choices()) if answer in choice)
        return answer

    def ask(self, title, context, label, default="", example="", validate=None):
        answer = self._next()
        assert validate is None or answer is None or validate(answer) is True
        return answer

    @contextmanager
    def wait(self, title, message):
        yield

    @contextmanager
    def download(self, title, heading):
        yield lambda progress: None

    def announce(self, message):
        pass


def _session(*answers, results=(VIDEO,), matched=None, dry_run=False):
    downloader = MagicMock(last_downloaded_path="/music/x.mp3", last_error=None, blocked=False)
    downloader.get_search_results.side_effect = lambda query, limit: [dict(r) for r in results]
    downloader.get_video_info.side_effect = lambda url: dict(VIDEO)
    downloader.download_manual.return_value = True
    downloader.target_path.return_value = "/music/x.mp3"
    integration = MagicMock()
    integration.in_library.return_value = False
    integration.library_overview.return_value = LibraryOverview()
    cli = InteractiveDownloader(
        downloader=downloader, db_integration=integration, io=ScriptedIO(*answers), dry_run=dry_run
    )
    cli.musicbrainz_client = MagicMock()
    cli.musicbrainz_client.get_best_release_metadata.return_value = matched
    cli.run()
    assert cli.io.answers == []
    return cli


# ------------------------------------------------------------------- the flow


def test_a_search_leads_to_a_download():
    cli = _session("Search", "nina", 0, "Download", "Back to the menu", "Quit")

    call = cli.downloader.download_manual.call_args
    assert call.args == ("https://example.invalid/w", "Nina Simone", "Feeling Good")
    assert cli.io.farewell == ["Saved 1 track:", "  /music/x.mp3"]


def test_the_download_option_is_preselected():
    cli = _session("Search", "nina", 0, None, None, None, "Quit")

    view, start = next(shown for shown in cli.io.views if isinstance(shown[0], ReviewView))
    assert view.choices()[start] == "Download"


def test_a_link_leads_to_a_download():
    cli = _session("Paste", "https://example.invalid/w", "Download", "Back to the menu", "Quit")

    assert cli.downloader.download_manual.call_args.args[0] == "https://example.invalid/w"


def test_going_back_keeps_the_results():
    cli = _session("Search", "nina", 1, None, 0, None, None, None, "Quit", results=(VIDEO, VIDEO))

    starts = [start for view, start in cli.io.views if isinstance(view, ResultsView)]
    assert starts == [0, 1, 0]
    assert cli.downloader.get_search_results.call_count == 1
    cli.downloader.download_manual.assert_not_called()


def test_corrected_tags_reach_the_download():
    matched = {"album_artist": "Muse", "recording_title": "Feeling Good", "album": "Wrong", "year": "2001"}
    cli = _session(
        "Search", "nina", 0,
        "Artist", "Nina Simone", "Album", "", "Track", "7", "Release", "1965-06-01",
        "Download", "Back to the menu", "Quit",
        matched=matched,
    )

    call = cli.downloader.download_manual.call_args
    assert call.args[1:] == ("Nina Simone", "Feeling Good")
    assert call.kwargs["album"] is None
    assert call.kwargs["album_artist"] == "Nina Simone"
    assert call.kwargs["track_number"] == 7
    assert (call.kwargs["year"], call.kwargs["release_date"]) == ("1965", "1965-06-01")


def test_a_cancelled_edit_changes_nothing():
    cli = _session("Search", "nina", 0, "Title", None, "Download", "Back to the menu", "Quit")

    assert cli.downloader.download_manual.call_args.args[2] == "Feeling Good"


def test_an_empty_search_and_a_failed_one_are_told_apart():
    empty = _session("Search", "zzz", "Back to the menu", "Quit", results=())
    message = empty.io.views[1][0]
    assert (message.tone, message.headline) == ("plain", "Nothing found")

    empty.downloader.last_error = "WARNING: old\nERROR: [youtube] HTTP Error 429"
    empty.downloader.blocked = True
    empty.io = ScriptedIO("Search", "zzz", "Back to the menu", "Quit")
    empty.run()
    message = empty.io.views[1][0]
    assert (message.tone, message.headline) == ("bad", "The search failed")
    assert message.details[0] == "[youtube] HTTP Error 429"
    assert "cookies.txt" in message.details[1]


def test_a_failed_download_can_be_tried_again():
    downloader = MagicMock(last_error="ERROR: gone", blocked=False)
    downloader.download_manual.side_effect = [False, True]
    downloader.last_downloaded_path = "/music/x.mp3"
    integration = MagicMock()
    cli = InteractiveDownloader(
        downloader=downloader, db_integration=integration,
        io=ScriptedIO("Download", "Try again", "Download", "Back to the menu"),
    )
    cli.musicbrainz_client = MagicMock()

    cli._review_and_download("u", VIDEO)

    assert [view.headline for view, _ in cli.io.views if isinstance(view, MessageView)] == [
        "Download failed", "Download successful"
    ]
    integration.record_manual_download.assert_called_once()


def test_a_cancelled_download_is_no_success():
    cli = _session("Quit")
    cli.downloader.download_manual.side_effect = KeyboardInterrupt

    message = cli._perform_download("u", "A", "B")

    assert message.headline == "Cancelled"
    cli.db_integration.record_manual_download.assert_not_called()


def test_an_owned_track_is_not_reported_as_downloaded():
    cli = _session("Quit")
    cli.downloader.last_downloaded_path = None

    assert "Already in the library" in cli._perform_download("u", "A", "B").headline
    assert cli.saved == []


def test_ctrl_c_at_the_menu_ends_the_session():
    assert _session(KeyboardInterrupt).io.farewell == []


@pytest.mark.parametrize(
    "check, good, bad",
    [
        (_check_url, ["https://a.b/c", ""], ["-exec rm", "youtube.com/x", "https://a b"]),
        (_check_track_number, ["7", ""], ["0", "A1", "-3"]),
        (_check_date, ["1965", "1965-06", "1965-06-01", ""], ["65", "1 June 1965"]),
    ],
)
def test_answers_are_checked(check, good, bad):
    assert all(check(value) is True for value in good)
    assert all(isinstance(check(value), str) for value in bad)


# ------------------------------------------------------------------ the views


VIEWS = [
    HomeView(LibraryOverview(1284, 6, 2, [("A", "B")] * 4), warning="missing " * 20),
    ResultsView("q", [dict(VIDEO, title="長い" * 80)] * 8, [True, False] * 4),
    ReviewView(dict(artist="A" * 200, title="B"), target="/music/" + "x" * 300, source="s" * 200, owned=True),
    MessageView("download", "bad", "Download failed", ["e" * 400], ["Try again", "Back"]),
]


@pytest.mark.parametrize("width, height", [(200, 60), (80, 24), (40, 12), (20, 6)])
@pytest.mark.parametrize("view", VIEWS, ids=lambda view: type(view).__name__)
def test_every_screen_fills_the_terminal_exactly(view, width, height):
    """One line too many scrolls the terminal and tears every later repaint."""
    for selected in range(len(view.choices())):
        console = Console(file=io.StringIO(), width=width, height=height)
        body = view.body(selected, width, max(height - 5, 1))
        console.print(frame(view.title, body, [("esc", "back")], width, dry_run=True), end="")
        assert console.file.getvalue().count("\n") == height - 1


def test_the_selected_result_stays_visible_in_a_small_window():
    results = [dict(VIDEO, title=f"song {n}") for n in range(8)]
    console = Console(file=io.StringIO(), width=80)
    console.print(ResultsView("q", results, [False] * 8).body(7, 80, 5))

    assert "song 7" in console.file.getvalue()


def test_the_stages_never_go_backwards():
    view = DownloadView("x")

    assert view.update(DownloadProgress("download", 1, 2)) is True
    assert view.update(DownloadProgress("download", 2, 2)) is False
    assert view.update(DownloadProgress("tag")) is True
    assert view.update(DownloadProgress("convert")) is False
    assert view.progress.stage == "tag"


def test_the_overview_counts_the_library_and_the_queue(tmp_path):
    db = DatabaseConnection(tmp_path / "t.db")
    db.initialize()
    integration = CLIDatabaseIntegration(db_connection=db)
    integration.record_manual_download("A", "old")
    integration.record_manual_download("A", "new")
    tracks = TrackStateManager(db)
    for title in ("one", "two", "three"):
        tracks.add_tracked_track(None, "Q", title)
    with db.get_connection() as conn:
        conn.execute("UPDATE tracked_tracks SET status = 'DEAD' WHERE title = 'one'")
        conn.execute("UPDATE tracked_tracks SET status = 'COMPLETED' WHERE title = 'two'")
        conn.commit()

    assert integration.library_overview(recent=1) == LibraryOverview(2, 1, 1, [("A", "new")])
    assert integration.in_library("a", "NEW") is True


def test_an_unreadable_database_gives_an_empty_overview(tmp_path):
    uninitialised = CLIDatabaseIntegration(db_connection=DatabaseConnection(tmp_path / "t.db"))

    assert uninitialised.library_overview() == LibraryOverview()


# ----------------------------------------------------------- download progress


def test_progress_lines_are_read():
    assert parse_progress("LYRA|10|100|NA|5.5|3\n") == DownloadProgress("download", 10, 100, 5.5, 3)
    assert parse_progress("LYRA|10|NA|90|NA|NA\n") == DownloadProgress("download", 10, 90, None, None)
    assert parse_progress("LYRA-PP|ExtractAudio|started\n") == DownloadProgress("convert")
    for other in ("LYRA-PP|ExtractAudio|finished", "LYRA-PP|MoveFiles|started", "LYRA|1", "/music/a.mp3"):
        assert parse_progress(other) is None


def _fake_yt_dlp(monkeypatch, code):
    """Replace yt-dlp by a Python script; the real options are appended as arguments."""
    monkeypatch.setattr(Downloader, "_get_yt_dlp_base_cmd", lambda self: [sys.executable, "-c", code])


def test_a_download_reports_its_progress(tmp_path, monkeypatch):
    _fake_yt_dlp(monkeypatch, (
        "import sys; a = sys.argv; out = a[a.index('--output') + 1].replace('%(ext)s', 'mp3')\n"
        "print('LYRA|5|10|NA|NA|NA', flush=True)\n"
        "print('LYRA-PP|ExtractAudio|started', file=sys.stderr, flush=True)\n"
        "open(out, 'wb').write(b'ID3' + bytes([4, 0, 0, 0, 0, 0, 0])); print(out)"
    ))
    seen = []
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_manual("u", "A", "B", album="C", on_progress=seen.append) is True

    assert [progress.stage for progress in seen] == ["download", "convert", "tag"]
    # What the review screen promised is where the file went.
    assert downloader.last_downloaded_path == downloader.target_path("a", "B", "C")


def test_a_failure_with_progress_keeps_its_reason(tmp_path, monkeypatch):
    _fake_yt_dlp(monkeypatch, "import sys; print('LYRA|1|2|NA|NA|NA'); sys.exit('ERROR: HTTP Error 429')")
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_manual("u", "A", "B", on_progress=lambda progress: None) is False
    assert downloader.last_error == "ERROR: HTTP Error 429"
    assert downloader.blocked is True


HANGS = (
    "import sys, time; a = sys.argv\n"
    "open(a[a.index('--output') + 1].replace('%(ext)s', 'mp3'), 'wb').close()\n"
    "print('LYRA|1|2|NA|NA|NA', flush=True); time.sleep(60)"
)


def test_a_stuck_download_with_progress_is_stopped(tmp_path, monkeypatch):
    _fake_yt_dlp(monkeypatch, HANGS)
    monkeypatch.setattr(downloader_module, "DOWNLOAD_TIMEOUT_S", 1)
    downloader = Downloader(library_path=str(tmp_path))

    assert downloader.download_manual("u", "A", "B", on_progress=lambda progress: None) is False
    assert "timed out" in downloader.last_error
    assert not list(tmp_path.rglob("*.mp3"))


def test_cancelling_stops_yt_dlp_and_leaves_no_half_file(tmp_path, monkeypatch):
    _fake_yt_dlp(monkeypatch, HANGS)

    def cancel(progress):
        raise KeyboardInterrupt

    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        Downloader(library_path=str(tmp_path)).download_manual("u", "A", "B", on_progress=cancel)

    assert time.monotonic() - started < 30
    assert not list(tmp_path.rglob("*.mp3"))


def test_a_failed_search_leaves_its_reason(tmp_path, monkeypatch):
    downloader = Downloader(library_path=str(tmp_path))
    _fake_yt_dlp(monkeypatch, "import sys; sys.exit('ERROR: no network')")
    assert downloader.get_search_results("q") == []
    assert downloader.last_error == "ERROR: no network"
    assert downloader.get_video_info("u") == {}
    assert downloader.last_error == "ERROR: no network"

    _fake_yt_dlp(monkeypatch, "pass")
    assert downloader.get_search_results("q") == []
    assert downloader.last_error is None


# --------------------------------------------------------------- the terminals


def test_the_plain_terminal_reads_numbers(monkeypatch, capsys):
    answers = iter(["", "9", "x", "2", "/", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    plain = terminal.PlainIO()
    view = ResultsView("q", [VIDEO, VIDEO], [False, True])

    assert [plain.pick(view) for _ in range(3)] == [1, "/", None]
    output = capsys.readouterr().out
    assert output.count("not one of the options") == 3
    assert "[in library]" in output


def test_the_plain_terminal_can_keep_clear_and_reject(monkeypatch):
    answers = iter(["", "-", "", "x", "7"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    plain = terminal.PlainIO()

    assert plain.ask("t", "c", "Album", default="Old") == "Old"
    assert plain.ask("t", "c", "Album", default="Old") == ""
    assert plain.ask("t", "c", "Album") is None
    assert plain.ask("t", "c", "Track", validate=_check_track_number) == "7"


@pytest.mark.parametrize(
    "term, tty, encoding, expected",
    [
        ("xterm-256color", True, "utf-8", True),
        ("dumb", True, "utf-8", False),
        ("xterm", False, "utf-8", False),
        ("xterm", True, "ascii", False),
    ],
)
def test_full_screens_need_a_capable_terminal(monkeypatch, term, tty, encoding, expected):
    monkeypatch.setenv("TERM", term)
    stream = MagicMock(encoding=encoding)
    stream.isatty.return_value = tty
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(sys, "stdout", stream)

    assert terminal.supports_tui() is expected


def test_log_lines_stay_out_of_the_screens():
    log = logging.getLogger("lyra")
    handler = logging.StreamHandler(io.StringIO())
    log.addHandler(handler)
    try:
        tui = terminal.TuiIO(Console(file=io.StringIO(), width=80, height=24))
        tui.open(dry_run=False)
        assert handler not in log.handlers
        tui.close([])
        assert handler in log.handlers
    finally:
        log.removeHandler(handler)


def _environment(tmp_path):
    root = Path(__file__).resolve().parent.parent
    return {
        **os.environ,
        "PYTHONPATH": str(root / "src"),
        "DB_PATH": str(tmp_path / "t.db"),
        "LIBRARY_PATH": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
    }


def test_piped_input_ends_without_a_traceback(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "lyra", "-i"], input="1\n", capture_output=True, text=True,
        encoding="utf-8", cwd=tmp_path, env=_environment(tmp_path), timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "Search YouTube" in result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_a_real_terminal_session(tmp_path):
    """Arrow keys, a lone ESC and quitting, on a pseudo-terminal that is left as it was."""
    import pty
    import select
    import termios

    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    process = subprocess.Popen(
        [sys.executable, "-m", "lyra", "-i", "--dry-run"], stdin=slave, stdout=slave, stderr=slave,
        cwd=tmp_path, env={**_environment(tmp_path), "TERM": "xterm-256color", "COLUMNS": "80", "LINES": "24"},
    )
    output = b""

    def expect(text, timeout=20):
        nonlocal output
        deadline = time.monotonic() + timeout
        while text not in output:
            assert time.monotonic() < deadline, output[-2000:]
            if select.select([master], [], [], 0.1)[0]:
                output += os.read(master, 65536)
        output = output.split(text, 1)[1]

    try:
        expect(b"DRY RUN")
        expect(b"quit")
        os.write(master, b"\x1b[B\r")
        expect(b"Any site yt-dlp can read")
        expect(b"watch?v=")
        time.sleep(0.3)
        os.write(master, b"\x1b")
        expect(b"quit")
        time.sleep(0.3)
        os.write(master, b"\x1b")
        expect(b"\x1b[?1049l")
        assert process.wait(timeout=20) == 0
        assert termios.tcgetattr(slave)[3] == before[3]
    finally:
        process.kill()
        process.wait()
        os.close(master)
        os.close(slave)
