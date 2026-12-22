# Lyra Architecture

## System Overview

Lyra is a self-hosted music automation system that synchronizes music recommendations from ListenBrainz with a local Navidrome music library, with fallback YouTube downloads for missing tracks.

### High-Level Flow

```
┌─────────────────────┐
│  ListenBrainz API   │
│  (Recommendations)  │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────────────┐
│  ApplicationOrchestrator     │
│  ┌─────────────────────────┐│
│  │ 1. Fetch Recommendations││
│  │ 2. Add Artists (Lidarr) ││
│  │ 3. Track Recommended    ││
│  │    Tracks (for Fallback)││
│  └─────────────────────────┘│
└──┬───────────────────────┬──┘
   │                       │
   ▼                       ▼
┌──────────────────┐  ┌─────────────────┐
│  Lidarr API      │  │ Local Database  │
│  (Artist Add)    │  │ ┌─────────────┐ │
│                  │  │ │ Local Lib   │ │
└──────────────────┘  │ │ Tracked     │ │
                      │ │ Tracks      │ │
                      │ │ Artists     │ │
                      │ └─────────────┘ │
                      └─────────────────┘
                           │
                           ▼ (what Lidarr does not bring)
                    ┌──────────────────┐
                    │ FallbackOrchestr │
                    │ (YouTube Fallback)
                    └─────────┬────────┘
                              │
                              ▼
                    ┌──────────────────┐
                    │ YouTube (yt-dlp) │
                    │ + Local Library  │
                    └──────────────────┘
```

## Module Structure

```
src/lyra/
├── __init__.py              # Package definition
├── main.py                  # CLI entry point
├── config.py                # Configuration management
├── health.py                # Result of the last job, read by the container health check
├── notify.py                # Messages to the operator (NOTIFY_URL)
├── logging_config.py        # Logging setup
│
├── database/                # Database abstraction layer
│   ├── __init__.py
│   ├── connection.py        # DatabaseConnection singleton
│   ├── state.py             # StateManager (library & artist ops)
│   ├── track_manager.py     # TrackStateManager (pending tracks)
│   └── library_scanner.py   # LibraryScanner (filesystem indexing)
│
├── api/                     # API client abstraction layer
│   ├── __init__.py
│   ├── base.py              # BaseAPIClient abstract class
│   ├── listenbrainz.py      # ListenBrainzClient
│   ├── musicbrainz.py       # MusicBrainzClient
│   └── lidarr.py            # LidarrClient
│
├── downloader/              # Downloader and metadata management
│   ├── __init__.py
│   ├── downloader.py        # Core Downloader (yt-dlp wrapper)
│   ├── search_match.py      # Which search result is the wanted recording
│   ├── metadata_handler.py  # MetadataHandler (ID3 tagging)
│   └── fallback_orchestrator.py  # FallbackOrchestrator (asks Lidarr, then downloads)
│
├── orchestrator/            # Main application orchestration
│   ├── __init__.py
│   └── orchestrator.py      # ApplicationOrchestrator
│
└── cli/                     # Command-line interface
    ├── __init__.py
    ├── interactive.py       # InteractiveDownloader
    ├── views.py             # The screens
    ├── io.py                # Full-screen and plain terminals
    ├── keys.py              # Keyboard input
    └── db_integration.py    # CLIDatabaseIntegration
```

## Core Components

### 1. Database Layer (src/lyra/database/)

**Purpose**: Centralized music library state management

**DatabaseConnection** (`connection.py`):
- Singleton pattern for SQLite connection management
- Manages three tables: `artists`, `local_library`, `tracked_tracks`
- Creates indexes for performance
- Thread-safe context manager

**Schema**:

```sql
-- Artists tracked for recommendations
CREATE TABLE artists (
    artist_name TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    recommended_tracks TEXT
);

-- Local library cache (filesystem scanned tracks)
CREATE TABLE local_library (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artist TEXT NOT NULL,
    album TEXT,
    title TEXT NOT NULL,
    recording_mbid TEXT,
    file_path TEXT,
    added_at TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_local_library_natural
    ON local_library(artist COLLATE NOCASE, title COLLATE NOCASE);
CREATE INDEX idx_local_library_artist ON local_library(artist);
CREATE INDEX idx_local_library_mbid ON local_library(recording_mbid);

-- Recommended tracks that still need a file.
-- status is the retry state machine's state; NEW is the queue head, and the
-- default is NEW so an INSERT that names no status is still read by the queue.
CREATE TABLE tracked_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_mbid TEXT,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT DEFAULT 'listenbrainz',
    status TEXT NOT NULL DEFAULT 'NEW',
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    next_retry_at TEXT,
    last_error TEXT,
    lidarr_checked_at TEXT
);
CREATE UNIQUE INDEX ux_tracked_natural
    ON tracked_tracks(artist COLLATE NOCASE, title COLLATE NOCASE);
CREATE INDEX ix_tracked_queue ON tracked_tracks(status, next_retry_at);
```

**StateManager** (`state.py`):
- High-level library operations (add_local_track, track_exists, clear_local_library)
- Artist tracking (add_artist, get_tracked_artists)
- Library indexing with force-rescan support

**TrackStateManager** (`track_manager.py`):
- Manages tracked_tracks table
- Adds pending tracks for fallback
- Returns the tracks that still need a file, and claims one for a download
- Marks completion by track_id, then artist + title, then MBID

**LibraryScanner** (`library_scanner.py`):
- Filesystem scanning for audio files
- ID3 metadata extraction
- Fallback to filesystem path inference
- Force-rescan support

### 2. API Layer (src/lyra/api/)

**Purpose**: Abstraction over external API integrations

**BaseAPIClient** (`base.py`):
- Abstract base class with common functionality
- GET/POST methods with error handling
- Rate limiting (configurable delay between requests)
- Timeout management
- Comprehensive logging

**ListenBrainzClient** (`listenbrainz.py`):
- Fetches user recommendations with recording_mbid
- Resolves MBIDs to artist/title in batches, via ListenBrainz's own metadata
- Methods:
  - `get_recommended_recording_mbids()`: Raw MBID list
  - `get_recommendations()`: Recordings with title and credited artists

**MusicBrainzClient** (`musicbrainz.py`):
- Comprehensive recording search
- Normalizes queries and handles title/artist variants
- Best-match selection algorithm
- Release metadata extraction (album, year, track position)

**LidarrClient** (`lidarr.py`):
- Artist search and addition
- Tracks of the albums in the download queue
- Configured with quality/metadata profile IDs

### 3. Downloader Layer (src/lyra/downloader/)

**Purpose**: Audio downloading and metadata management

**Downloader** (`downloader.py`):
- yt-dlp integration for YouTube search/download
- MP3 conversion with quality settings
- Artist/album folder creation (case-insensitive)
- File deduplication checks
- Methods:
  - `download_track(artist, track, dry_run)`: Automated download
  - `download_manual(url, artist, title, ...)`: URL with metadata
  - `get_search_results(query, limit)`: YouTube search

**MetadataHandler** (`metadata_handler.py`):
- ID3 tag application to audio files
- Supports: artist, title, album, album_artist, year, release_date, track_number
- Graceful tag initialization for various audio formats

**FallbackOrchestrator** (`fallback_orchestrator.py`):
- Completes tracks that are in the local library
- Lets tracks wait whose album Lidarr is downloading
- Downloads the rest from YouTube
- Updates local_library and marks tracked_tracks COMPLETED

### 4. Orchestrator Layer (src/lyra/orchestrator/)

**Purpose**: Main application logic coordination

**ApplicationOrchestrator** (`orchestrator.py`):
- Integrates all components
- Main workflow:
  1. Fetch recommendations from ListenBrainz
  2. Add artists to Lidarr
  3. Track recommended tracks for fallback
  4. Download from YouTube what Lidarr is not downloading
- Methods:
  - `add_artists_from_recommendations()`: Add new artists
  - `run_fallback()`: Execute YouTube fallback
  - `ensure_library_indexed()`: Scan and cache local library

### 5. CLI Layer (src/lyra/cli/)

**Purpose**: Interactive and command-line interfaces

**InteractiveDownloader** (`interactive.py`):
- The flow: search or link, review of the tags, download, next step
- Prints nothing and reads no key itself; it talks to an `InteractiveIO`

**Views** (`views.py`):
- One class per screen, drawn with Rich, plus the same content as plain lines
- Text from outside only enters a Rich `Text`, never markup

**Terminals** (`io.py`):
- `TuiIO`: full screens on the alternate screen, download progress, text input with `questionary`
- `PlainIO`: numbered menus, for `--plain`, pipes and dumb terminals

**Keyboard** (`keys.py`):
- Reads one key at a time; the only module that uses `termios` or `msvcrt`

**CLIDatabaseIntegration** (`db_integration.py`):
- Records manual downloads to local_library
- Integrates CLI operations with database

## Data Flow

### Workflow 1: Artist Addition from Recommendations

```
1. ListenBrainzClient.get_recommendations()
   ↓ (Returns: [(recording_mbid, title, artists)])
   ↓
2. ApplicationOrchestrator.add_artists_from_recommendations()
   ├─ Filter existing artists in Lidarr, by MBID and by name
   ├─ Filter already tracked artists
   ├─ Add new artist to Lidarr
   └─ StateManager.add_artist() → artists table
   ↓
3. Track recommended tracks
   └─ TrackStateManager.add_tracked_track() → tracked_tracks (NEW)
```

If ListenBrainz or Lidarr cannot be asked, this step stops and tracks nothing.

### Workflow 2: Fallback

```
1. ApplicationOrchestrator.run_fallback()
   ↓
2. TrackStateManager.get_pending_tracked_tracks()
   └─ status NEW, WAITING_LIDARR or QUEUED_FALLBACK, and the retry backoff has
      elapsed; never tried ones first
   ↓
3. StateManager.track_exists() → tracks in local_library become COMPLETED
   ↓
   Stop if no indexed file of the download root exists (unmounted disk)
   ↓
4. LidarrClient.get_queued_tracks() → tracks of the albums Lidarr is downloading
   ├─ Lidarr cannot be asked: stop the run, change nothing
   ├─ Its artist was added in this run, or adding it failed: stays as it is
   ├─ Lidarr is downloading it: WAITING_LIDARR, for FALLBACK_HOURS at most
   └─ Every other track: QUEUED_FALLBACK
   ↓
5. For each queued track, FALLBACK_MAX_PER_RUN at most:
   ├─ TrackStateManager.claim() → RUNNING, unless another process has it
   ├─ MusicBrainzClient.get_recording() → the length of the recording, if it can be asked
   ├─ choose_result() → the search result with the right artist, title and length
   ├─ Downloader.download_track() → YouTube yt-dlp, into a .lyra-partial-* folder
   ├─ MetadataHandler.apply_metadata() → ID3 tags, then the file is moved into place
   ├─ StateManager.add_local_track() → local_library
   ├─ TrackStateManager.mark_tracked_track_completed() → status=COMPLETED
   ├─ On failure: TrackStateManager.record_failed_attempt()
   │  └─ QUEUED_FALLBACK, retried after 1, 2, 4, ... 24 h; DEAD after FALLBACK_MAX_ATTEMPTS
   └─ If YouTube refuses or is unreachable, or 3 tracks in a row fail with
      the same error: stop the run, count nothing
```

A track still RUNNING after two hours belongs to a process that died, and is queued again.

### Workflow 3: Local Library Indexing

```
1. StateManager.ensure_library_indexed(force_rescan=False)
   ↓
2. LibraryScanner.scan_library()
   │  (runs before every job, so loop mode sees files Lidarr adds later)
   ├─ Walk LIBRARY_PATH
   ├─ Skip files whose path is already indexed (--rescan reads all again)
   ├─ Find audio files (mp3, flac, m4a, aac, ogg, opus, wav)
   ├─ Extract ID3 metadata or infer from filename
   └─ StateManager.add_local_track() → local_library
   ↓
   After all roots: remove rows whose file was deleted
   (not under a root without any audio file, which may be an unmounted disk)
   ↓
3. Indexes created for fast lookups
   └─ CREATE INDEX on (artist, title, recording_mbid)
```

## Configuration

All configuration via environment variables (see `.env.example`):

- **ListenBrainz**: API token, server URL
- **Lidarr**: API key, server URL, quality profile ID
- **Paths**: LIBRARY_PATH, DB_PATH, DOWNLOAD_FOLDER
- **Thresholds**: MAX_ARTISTS_PER_RUN, MAX_ARTISTS_PER_DAY, FALLBACK_HOURS, FALLBACK_MAX_PER_RUN, API_RATE_LIMIT_DELAY

## Key Design Principles

1. **Separation of Concerns**: Each module has single responsibility
2. **Singleton Database**: Single DatabaseConnection for all components
3. **Type Hints**: Full type annotations throughout
4. **Error Handling**: Comprehensive try-catch with logging
5. **Rate Limiting**: Respects API rate limits
6. **Idempotency**: Safe to run multiple times without duplicates
7. **Cache-First**: Always checks local_library before external APIs
