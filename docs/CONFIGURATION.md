# Configuration

Lyra is configured through environment variables and an optional `.env` file.
The application loads `.env` from the current working directory, else from the checkout it runs from.
The startup log says which file was used.

## Required Variables

- `LISTENBRAINZ_USERNAME`: Your ListenBrainz username.
- `LISTENBRAINZ_API_TOKEN`: ListenBrainz API token.
- `LIDARR_API_KEY`: Lidarr API key.

## Optional Variables

- `LIDARR_URL`: Base URL for Lidarr. Defaults to `http://localhost:8686`.
- `LIDARR_ROOT_FOLDER_PATH`: Root path as Lidarr sees it. Defaults to `/music`.
- `LIBRARY_PATH`: One or more local music library paths used by Lyra.
  Separate multiple paths with `:`, `,`, `;`, `|`, or newlines.
- `DOWNLOAD_PATH`: Download folder used by the fallback downloader.
- `DB_PATH`: SQLite database path. Defaults to `music_automation.db`. A relative path belongs to the folder of `.env`.
- `LOG_FILE`: Log file. Defaults to `lyra.log` next to the database.
- `RECOMMENDATIONS_PER_RUN`: How many ListenBrainz recommendations a run reads, best first. Defaults
  to `50`; ListenBrainz offers up to 1000. More means more new artists, and Lidarr searches for the
  whole discography of each.
- `MAX_ARTISTS_PER_RUN`: Maximum number of artists to add per session.
- `MAX_ARTISTS_PER_DAY`: Maximum number of artists to add in 24 hours, over all runs. Defaults to `5`;
  `0` sets no daily limit. Recommendations by artists past the limit wait for a later run.
- `FALLBACK_HOURS`: How long a track may wait for an album Lidarr is downloading, or for an artist
  Lidarr could not be given. Defaults to `24`; `0` never waits. A track Lidarr is not downloading
  does not wait at all.
- `FALLBACK_MAX_PER_RUN`: Most downloads tried in one run. Defaults to `10`.
- `FALLBACK_MAX_ATTEMPTS`: Failed downloads after which a track is given up. Defaults to `5`.
  The wait between attempts doubles from 1 hour up to 24 hours.
- `LOG_LEVEL`: Logging verbosity: `DEBUG`, `INFO`, `WARNING` or `ERROR`, in any case. Defaults to `INFO`.
- `API_RATE_LIMIT_DELAY`: Time in seconds to wait between API requests.
- `MUSICBRAINZ_CONTACT`: E-mail address or web page sent in the `User-Agent` to MusicBrainz and
  ListenBrainz, so that they can reach you. Not sent by default.

These concern the loop only:

- `NOTIFY_URL`: Address that gets a plain text POST when the loop starts to fail and when it works
  again, for example an [ntfy](https://ntfy.sh) topic. Nothing is sent by default. Whoever knows
  the address can read the messages, so keep it secret.
- `JOB_TIMEOUT_HOURS`: A job that runs longer is taken for hung, and the process ends with 1 so that
  Docker starts it again. Defaults to `6`; `0` never ends it. Raise it together with `FALLBACK_MAX_PER_RUN`.
- `BACKUP_KEEP`: Daily database backups to keep. Defaults to `7`; `0` makes none.
- `YTDLP_AUTO_UPDATE`: Install newer `yt-dlp` releases from PyPI once a day. Defaults to `true`.
- `MUSIC_DIR_1`, `MUSIC_DIR_2`, `MUSIC_DIR_3`: Host directories that `docker-compose.yml` mounts,
  each at the same path in the container. Read by Docker Compose only. They must differ.

## Example `.env`

```env
LISTENBRAINZ_USERNAME=your_username
LISTENBRAINZ_API_TOKEN=your_listenbrainz_api_token
LIDARR_URL=http://localhost:8686
LIDARR_API_KEY=your_lidarr_api_key
QUALITY_PROFILE_ID=1
METADATA_PROFILE_ID=1
LIDARR_ROOT_FOLDER_PATH=/music
LIBRARY_PATH=/mnt/Storage2/data/media/Music:/mnt/Storage1/data/media/Music
DOWNLOAD_PATH=/DATA/Downloads
RECOMMENDATIONS_PER_RUN=50
MAX_ARTISTS_PER_RUN=5
MAX_ARTISTS_PER_DAY=5
FALLBACK_HOURS=24
FALLBACK_MAX_ATTEMPTS=5
FALLBACK_MAX_PER_RUN=10
DB_PATH=music_automation.db
LOG_LEVEL=INFO
API_RATE_LIMIT_DELAY=2
```

## Path Mapping Notes

When running Lidarr inside Docker, `LIDARR_ROOT_FOLDER_PATH` should reflect the path inside the Lidarr container, while `LIBRARY_PATH` should point to the same volume path as seen by Lyra on the host.

If you have multiple mounted library roots, set `LIBRARY_PATH` to all of them separated by `:`, `,`, `;`, or `|`.

Example:

- `LIDARR_ROOT_FOLDER_PATH=/music`
- `LIBRARY_PATH=/mnt/Storage2/data/media/Music:/mnt/Storage1/data/media/Music`
