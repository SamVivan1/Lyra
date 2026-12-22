# Plan

## Status

- [x] Iteration 1, data safety: WAL, versioned migrations, explicit `--repair-db`, `dry_run` as a store property, CI
- [x] Iteration 2, flow and state machine: track statuses, Lidarr's queue checked before the fallback, `APIError`, one place for settings
- [x] Iteration 3, terminal UI: full screens with download progress, a plain mode for pipes and dumb terminals

Deferred items from iteration 1: `docs/superpowers/iteration-1-follow-ups.md`.
Design: `docs/superpowers/specs/2026-11-11-lyra-flow-tui-design.md`.

## Audit findings, 2026-12-22

Ordered by impact. Every checked item was fixed on 2026-12-22, each with a test.

- [x] 1. `download_manual` returns True when `yt-dlp` exits 0 without producing a file, so the track is marked `COMPLETED`
- [x] 2. `_track_exists` matches substrings, does not escape glob characters, and searches only the first library root
- [x] 3. `LidarrClient.add_artist` posts the first search result without comparing the name.
- [x] 4. `yt-dlp<2027.0` blocks every 2027 release; the image has no JavaScript runtime for `yt-dlp`
- [x] 5. `cookies.txt` is not in `.gitignore`
- [x] 6. The library is indexed only at process start, so loop mode misses files Lidarr adds later
- [x] 7. MusicBrainz lookups in `ListenBrainzClient` bypass the rate limit. MusicBrainz also answers 503 when it is busy, so a GET is now retried on 429 and 503
- [x] 8. A track with several credited artists is tracked and downloaded once per artist
- [x] 9. Failed downloads retry on every loop with no limit, and `yt-dlp` runs without a timeout
- [x] 10. Re-recording a track sets `file_path` to NULL, and the manual path logs a false failure
- [x] 11. `docker-compose.yml` overrides `MAX_ARTISTS_PER_RUN` and `FALLBACK_HOURS` from `.env` and hard-codes one host's paths
- [x] 12. `LOG_LEVEL=info` (lower case) crashes at startup
- [x] 13. Interactive mode crashes on some video titles and cannot start on Windows
- [x] 14. The MusicBrainz track number is never read: the API key is `track`, the code reads `track-list`
- [x] 15. The CI coverage gate covers only `lyra.database`
- [x] 16. Unused code: `utils.py`, `get_env_file_path`, `get_top_tracks_for_artist`, `get_missing_artists` and `local_library_populated`
- [x] 17. `music_automation.log` grows without rotation
- [x] 18. A file deleted from the library stays in `local_library`, so its track counts as present until `--rescan`

Found by a second audit on the same day, about running unattended:

- [x] 19. A failed conversion or a killed container leaves a partial mp3, which the next run takes for the finished track
- [x] 20. An outage YouTube does not name (HTTP 403, a full disk) uses up the attempts of the whole queue, and `DEAD` tracks have no way back
- [x] 21. With the library disk unmounted, one download into the empty mount point makes the next scan remove the whole index
- [x] 22. An exception for one track ends the fallback run, so every later track is never tried
- [x] 23. The first YouTube search result is taken without comparing its length or title
- [x] 24. An artist named `..` is written outside the library
- [x] 25. Only the first 10 recommendations are read
- [x] 26. The health check only opens the database, so failing jobs look healthy

## Decisions

- A failed download goes back to `QUEUED_FALLBACK` with `next_retry_at` set (1, 2, 4, ... 24 h) and becomes `DEAD` after `FALLBACK_MAX_ATTEMPTS`.
- A missing track is downloaded at once, unless Lidarr is downloading its album. `FALLBACK_HOURS` limits that wait; it is no longer a delay before the first try.
- The track lists of the queued albums are compared, by recording MBID and by name. Design §8.3 used `/wanted/missing`, which names albums only.
- Tracks of an artist added in the same run wait for the next run, because Lidarr has not searched yet.
- The fallback compares ten search results (`downloader/search_match.py`): artist and exact title have to be named, another version is refused, and the length may differ by 15 seconds from MusicBrainz. No match is a failed attempt. An artist that YouTube only names in another script (`米津玄師` as `Kenshi Yonezu`) is therefore not found.
- A file that takes no tags is a failed download and is thrown away. Design §8.4 kept it to save a second download, but it is most likely broken.
- When YouTube refuses the address or the network is down, the fallback run stops and counts no attempt, so an outage cannot use up the queue.
- Three failures in a row with the same error count as an outage too: the run stops and those tracks wait an hour. Errors known to be about one video, such as "Video unavailable", are always counted.
- A run reads `RECOMMENDATIONS_PER_RUN` recommendations and resolves them with ListenBrainz's batch metadata, not MusicBrainz, which was often busy. Those names are the credited ones, so an artist is matched to Lidarr by MBID and tracked under Lidarr's name.
- The queue starts with tracks never tried, then those tried longest ago, so postponed tracks cannot hold back the rest.
- A download is written to a `.lyra-partial-*` folder inside the artist or album folder and moved when it is complete. Scans skip these folders, and old ones are removed by the next download into the same folder.
- When none of the indexed files of the download root exists, nothing is downloaded there. After emptying a library on purpose, run `--rescan`.
- A repeated scan skips files whose path is already indexed. Tags edited in place need `--rescan`.
- A scan removes the rows of deleted files, except under a root without any audio file: that is more likely an unmounted disk, and an emptied index would download the library again.
- A `COMPLETED` track whose file is deleted stays `COMPLETED`. Nothing downloads it again, so deleting an unwanted track is final.
- The TUI was done before iteration 2, because it does not depend on the state machine.
- `questionary` reads text, `rich` draws everything else. Menus read keys through `cli/keys.py`, because a `questionary` list cannot show aligned columns.
- While full screens are open, log lines go only to the log file.
- Only a download with a progress callback runs through `Popen`; the batch path still uses `subprocess.run`.
- The coverage gate covers the whole package at 80 %.
- The loop writes how its last job ended to `lyra.health`, and the health check reads it. One failed job is enough for `unhealthy`; a failure of a single track is not. A dry run writes nothing there. A run stopped by an outage now also makes a single run exit with 1.
- A hung job is ended by a timer thread with `os._exit`, because nothing else ends a thread that hangs; Docker restarts the process. Only a change between working and failing is reported to `NOTIFY_URL`, and an undelivered message is sent again after the next job.
- `yt-dlp` updates go to a folder per version next to the database, because the container cannot write to its own packages. The newest of these and the image's is used.
- `MAX_ARTISTS_PER_DAY` counts the rows of `artists` from the last 24 hours. Past a limit, tracks of unknown artists are not tracked, or YouTube would get them before Lidarr.
- Lidarr answers 400 to a wrong root folder or profile as well as to an artist it refuses, so the settings are compared first and a mismatch fails the job.

## Next step

Every audit finding is fixed. On 2026-12-22 the whole loop ran in a container against a real, empty Lidarr 3.1.6, with recommendations from a stand-in for ListenBrainz: `yt-dlp` update, backup, adding an artist, a YouTube fallback, and the message about a wrong root folder.

Next: run it on the real host with `NOTIFY_URL` set, and watch the first days.
