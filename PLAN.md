# Plan

## Status

- [x] Iteration 1, data safety: WAL, versioned migrations, explicit `--repair-db`, `dry_run` as a store property, CI
- [ ] Iteration 2, flow and state machine
- [ ] Iteration 3, terminal UI

Deferred items from iteration 1: `docs/superpowers/iteration-1-follow-ups.md`.
Design: `docs/superpowers/specs/2026-11-11-lyra-flow-tui-design.md`.

## Audit findings, 2026-12-22

Ordered by impact. Items 1 to 5 were fixed on 2026-12-22, each with a test.

- [x] 1. `download_manual` returns True when `yt-dlp` exits 0 without producing a file, so the track is marked `COMPLETED`
- [x] 2. `_track_exists` matches substrings, does not escape glob characters, and searches only the first library root
- [x] 3. `LidarrClient.add_artist` posts the first search result without comparing the name. Two artists with the same name are still ambiguous until the artist MBID is passed on (see 8)
- [x] 4. `yt-dlp<2027.0` blocks every 2027 release; the image has no JavaScript runtime for `yt-dlp`
- [x] 5. `cookies.txt` is not in `.gitignore`
- [ ] 6. The library is indexed only at process start, so loop mode misses files Lidarr adds later
- [ ] 7. MusicBrainz lookups in `ListenBrainzClient` bypass the rate limit
- [ ] 8. A track with several credited artists is tracked and downloaded once per artist
- [ ] 9. Failed downloads retry on every loop with no limit, and `yt-dlp` runs without a timeout
- [ ] 10. Re-recording a track sets `file_path` to NULL, and the manual path logs a false failure
- [ ] 11. `docker-compose.yml` overrides `MAX_ARTISTS_PER_RUN` and `FALLBACK_HOURS` from `.env` and hard-codes one host's paths
- [ ] 12. `LOG_LEVEL=info` (lower case) crashes at startup
- [ ] 13. Interactive mode crashes on some video titles and cannot start on Windows
- [ ] 14. The MusicBrainz track number is never read: the API key is `track`, the code reads `track-list`
- [ ] 15. The CI coverage gate covers only `lyra.database`
- [ ] 16. Unused code: `utils.py` and five methods
- [ ] 17. `music_automation.log` grows without rotation

## Next step

Fix 6 to 9, each with a test that fails first.
