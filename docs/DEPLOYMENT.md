# Deployment

Lyra is designed to run reliably in a containerized homelab environment.

## Docker

Build and run the container:

```bash
docker compose up -d --build
```

The service uses the `Dockerfile` in the repository and loads configuration from `.env`.

## Runtime Environment

The Docker image installs the package with `pip install .`, so it can be executed as:

```bash
python -m lyra
```

## Volumes

Mount:

- Your music library path into the container if using downloads that place files directly into the library.
- A local `./data` directory to persist `music_automation.db` and `lyra.log`.

`docker-compose.yml` mounts `MUSIC_DIR_1`, `MUSIC_DIR_2`, `MUSIC_DIR_3` and `DOWNLOAD_PATH`,
each at the same path in the container. Set them in `.env`, and list the library roots in
`LIBRARY_PATH`, for example:

```env
MUSIC_DIR_1=/home/samvivan/Music
MUSIC_DIR_2=/mnt/Storage2/data/media/Music
MUSIC_DIR_3=/mnt/Storage1/data/media/Music
LIBRARY_PATH=/mnt/Storage2/data/media/Music:/mnt/Storage1/data/media/Music
```

## Logging

Logs are written to the container stdout and to `lyra.log` next to the database
(`./data/lyra.log` with Docker Compose), or to `LOG_FILE`.
The file is rotated at 5 MB, and the last three are kept.

## Health

The container is `unhealthy` when the database cannot be read or the last job failed:

- ListenBrainz or Lidarr could not be asked.
- The library is missing, most likely an unmounted disk.
- YouTube refused or was unreachable, or three downloads in a row failed with the same error.
- The job ended with an unexpected error.
- Lidarr does not know the configured root folder or profiles.
- The daily database backup failed.

A single track that cannot be found or downloaded does not count. The next successful job makes
the container healthy again, and so does a restart until its first job ends. Until the first job
has ended, only the database is checked.
A job that hangs is ended after `JOB_TIMEOUT_HOURS`, and Docker restarts the container.

The loop records the result in `lyra.health` next to the database. To see the reason:

```bash
docker inspect --format '{{json .State.Health}}' lyra
docker compose logs --tail 100
```

Docker only shows the state. It does not restart an unhealthy container or send a message.
To get a message, set `NOTIFY_URL` in `.env`, for example to an [ntfy](https://ntfy.sh) topic. Lyra
reports when jobs start to fail, when they work again, and when a job hung. It cannot report that
the host or the container is down.

## Backups

The loop copies the database to `./data/backups` once a day and keeps the last `BACKUP_KEEP` copies.
They are on the same disk, so let the backup of the host include `./data`. To restore one:

```bash
docker compose stop
rm -f data/music_automation.db-wal data/music_automation.db-shm
cp data/backups/music_automation-YYYY-MM-DD.db data/music_automation.db
docker compose up -d
```

## yt-dlp Updates

YouTube breaks old releases of `yt-dlp`. Once a day the loop asks PyPI for a newer one and installs it
into `./data/yt-dlp`, after checking that it starts. When an update fails, the version in use stays.
Set `YTDLP_AUTO_UPDATE=false` to use only the version of the image, and then rebuild the image regularly.

## Production Recommendations

- Use `restart: unless-stopped` for service resiliency.
- Include `./data` in the backup of the host.
- Set `NOTIFY_URL`.
- Use `docker compose logs -f` for live troubleshooting.
