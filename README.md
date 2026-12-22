# Lyra

[![CI](https://github.com/SamVivan1/Lyra/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SamVivan1/Lyra/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)

Lyra is self-hosted music automation for a homelab. It turns your [ListenBrainz](https://listenbrainz.org) recommendations into files in your library: it adds the artists to [Lidarr](https://lidarr.audio), and downloads the tracks Lidarr is not getting from YouTube with [yt-dlp](https://github.com/yt-dlp/yt-dlp).

![The home screen of the interactive mode](docs/images/interactive-home.svg)

## Features

- **Hands-off:** runs once or in a loop, and keeps its state in SQLite.
- **Lidarr first:** a track whose album Lidarr is downloading waits for it, up to a limit you set.
- **Careful retries:** failed downloads are tried again with growing pauses. A run stops when YouTube blocks it.
- **The right song:** a video has to match the artist, the title and the length. Live versions, covers and whole albums are refused.
- **No duplicates:** the local library is indexed, so tracks you own are skipped.
- **Tagged files:** downloads are MP3 with artist and title tags.
- **Interactive mode:** search or paste a link, check the MusicBrainz tags, and download.
- **Dry run:** see what would happen without downloading anything or changing Lidarr.

## How it works

```mermaid
flowchart TD
    LB[ListenBrainz recommendations] --> A[Add new artists to Lidarr]
    A --> T[Track the recommended songs]
    T --> L{Already in the library?}
    L -- yes --> D[Done]
    L -- no --> Q{Is Lidarr downloading it?}
    Q -- yes --> W[Wait, at most FALLBACK_HOURS]
    W --> L
    Q -- no --> Y[Download from YouTube and tag]
    Y --> D
```

Songs of an artist that was only just added wait for the next run, so that Lidarr can search first. [Architecture](docs/ARCHITECTURE.md) describes the flow in detail.

## Requirements

- A ListenBrainz account and its [API token](https://listenbrainz.org/settings/)
- A running Lidarr and its API key (Settings > General)
- Docker with Compose, or Python 3.10+ and [FFmpeg](https://ffmpeg.org)

The interactive mode needs neither ListenBrainz nor Lidarr.

## Quick start with Docker

1. Get the code and create the settings file and the data folder:

   ```bash
   git clone https://github.com/SamVivan1/Lyra.git
   cd Lyra
   cp .env.example .env
   mkdir -p data
   ```

2. Edit `.env`. Set the [required settings](#configuration), and set `MUSIC_DIR_1`, `MUSIC_DIR_2`, `MUSIC_DIR_3` and `DOWNLOAD_PATH` to four different folders on your host. The container runs as UID and GID 1000; set `LYRA_UID` and `LYRA_GID` if another user owns your music and `data`.

3. Try it without changing Lidarr or downloading anything:

   ```bash
   docker compose run --rm --build music-automation python -m lyra --dry-run
   ```

4. Start the service, which runs every hour:

   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

See [Deployment](docs/DEPLOYMENT.md) for volumes, logs and backups.

## Install without Docker

```bash
git clone https://github.com/SamVivan1/Lyra.git
cd Lyra
python -m venv .venv
source .venv/bin/activate
pip install .
cp .env.example .env   # then edit it
lyra --dry-run
```

Run `lyra` from the folder that holds `.env`.

## Configuration

Settings come from environment variables or `.env`. These matter most:

| Variable | Default | Meaning |
| --- | --- | --- |
| `LISTENBRAINZ_USERNAME` | **required** | Your ListenBrainz user name |
| `LISTENBRAINZ_API_TOKEN` | **required** | Your ListenBrainz token |
| `LIDARR_API_KEY` | **required** | Lidarr API key |
| `LIDARR_URL` | `http://localhost:8686` | Address of Lidarr |
| `LIDARR_ROOT_FOLDER_PATH` | `/music` | Music folder as Lidarr sees it |
| `LIBRARY_PATH` | set this | Your music folders as Lyra sees them. Downloads go to the first one that exists |
| `RECOMMENDATIONS_PER_RUN` | `50` | How many recommendations a run reads, best first |
| `MAX_ARTISTS_PER_RUN` | `5` | Most artists added in one run |
| `FALLBACK_HOURS` | `24` | Longest wait for Lidarr before YouTube is used |
| `FALLBACK_MAX_PER_RUN` | `10` | Most downloads tried in one run |

[Configuration](docs/CONFIGURATION.md) lists every setting and explains the paths.

## Usage

```bash
lyra                  # one run: add artists, then download what is missing
lyra --loop           # run every 6 hours; change it with --interval SECONDS
lyra --interactive    # download by hand
```

| Option | Effect |
| --- | --- |
| `--dry-run` | Download nothing and leave Lidarr unchanged |
| `--limit N` | Add at most N artists |
| `--add-only` | Only add artists to Lidarr |
| `--fallback-only` | Only download missing tracks |
| `--retry-dead` | Try the tracks again that were given up |
| `--rescan` | Read the whole library again |
| `--log-level LEVEL` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `--repair-db` | Back up a damaged database, replace it with an empty one, and exit. With `--force`, also a healthy one |

A single run exits with 1 when ListenBrainz, Lidarr or YouTube cannot be reached, or the library is missing.

### Interactive mode

![Checking the tags before a download](docs/images/interactive-review.svg)

Move with the arrow keys or `hjkl`, choose with Enter, and go back with Esc. Ctrl-C cancels a running download. In a pipe or a simple terminal Lyra shows numbered menus instead; `--plain` selects them anywhere.

With Docker:

```bash
docker compose run --rm music-automation python -m lyra --interactive
```

## Troubleshooting

| Problem | What to do |
| --- | --- |
| YouTube asks to confirm you are not a bot | Put a `cookies.txt` exported from your browser in `data/`. It holds your login, so keep it private |
| The container is `unhealthy` | The last run failed. The reason is in the log; the next successful run clears it |
| Every download fails | Update yt-dlp: `docker compose build --no-cache --pull`, then `docker compose up -d` |
| "None of the indexed files ... exists" | The music disk is not mounted. If you emptied the library on purpose, run `lyra --rescan` |
| "no matching video" for a track | No search result fits it. Download it by hand with `lyra --interactive` |
| Lidarr cannot see the files | Compare `LIDARR_ROOT_FOLDER_PATH` with `LIBRARY_PATH`; they must be the same folder |

The log is `lyra.log` next to the database (`data/lyra.log` with Docker).

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check src tests
mypy src
```

The tests need no network and no credentials. They target Linux; a few fail on Windows.

| Document | Content |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Modules and data flow |
| [API clients](docs/API.md) | ListenBrainz, MusicBrainz and Lidarr |
| [Database](docs/DATABASE.md) | Schema and track statuses |
| [Development](docs/DEVELOPMENT.md) | Local setup and conventions |

## Legal

Download only what you have the right to, and follow the terms of the services you use.

Lyra is released under the MIT license, see [LICENSE](LICENSE).
