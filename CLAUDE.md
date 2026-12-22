# Lyra

Self-hosted music automation for a homelab. It reads ListenBrainz recommendations, adds the artists to Lidarr, and downloads tracks that are still missing after `FALLBACK_HOURS` from YouTube with `yt-dlp`. An interactive mode handles manual downloads.

Read `PLAN.md` for the current status and the next step.

## Stack

- Python >= 3.10, `src` layout, package `lyra`, console script `lyra`
- `requests`, `yt-dlp` (run as a subprocess), `mutagen`, `rich`, `python-dotenv`
- SQLite in WAL mode
- Deployed on Linux with Docker Compose

## Layout

- `src/lyra/main.py`: argument parsing and mode dispatch
- `src/lyra/config.py`: settings from the environment and `.env`
- `src/lyra/health.py`: result of the last loop job, read by the Docker health check
- `src/lyra/notify.py`: messages to the operator through `NOTIFY_URL`
- `src/lyra/api/`: ListenBrainz, MusicBrainz and Lidarr clients
- `src/lyra/database/`: connection, migrations, repair, library index, tracked tracks
- `src/lyra/downloader/`: `yt-dlp` wrapper and updater, tagging, fallback run
- `src/lyra/orchestrator/`: the batch workflow
- `src/lyra/cli/`: interactive downloader. `interactive.py` is the flow, `views.py` the screens, `io.py` the full-screen and plain terminals, `keys.py` the keyboard

Details: `docs/ARCHITECTURE.md`, `docs/DATABASE.md`, `docs/CONFIGURATION.md`.

## Core rules

- `dry_run` belongs to the stores (`StateManager`, `TrackStateManager`, `Downloader`). A dry run writes no rows and no files, and posts nothing to Lidarr. One known gap: startup still migrates an outdated schema.
- A locked database is not a corrupt one. Only `--repair-db` rebuilds a database file.
- The natural key of `tracked_tracks` and `local_library` is artist + title, case-insensitive. The MBID is an attribute, not a key.
- An API client raises `APIError` when a server cannot be asked. It never answers with an empty result instead.
- Only `TrackStateManager` changes the status of a tracked track. A download starts with `claim()`.
- Schema changes go through a new version in `database/migrations.py`.
- Tests are hermetic: no network, no credentials, databases only under `tmp_path`.

## Build, test, lint

```bash
pip install -e ".[dev]"
pytest --cov=lyra --cov-fail-under=80
ruff check src tests
mypy src
docker build .
```

CI (`.github/workflows/ci.yml`) runs the same checks on Python 3.10 to 3.13.

The suite targets Linux. On Windows every test is collected, but a few path, symlink and file-lock tests fail.
