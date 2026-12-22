# API Clients Documentation

## BaseAPIClient

Abstract base class providing common functionality for all API clients.

### Features

- **Rate Limiting**: Configurable delay between requests (default: 2 seconds)
- **Error Handling**: A GET answered with 429 or 503 is retried up to 3 times, after the wait named in `Retry-After` (at most 30 seconds)
- **Timeout Management**: Configurable request timeouts
- **Logging**: Comprehensive request/response logging

### Methods

```python
def get(self, url: str, params: dict = None) -> Optional[dict]:
    """Send GET request with rate limiting and error handling."""

def post(self, url: str, data: dict = None, json: dict = None) -> Optional[dict]:
    """Send POST request with rate limiting and error handling."""
```

## ListenBrainzClient

Fetches music recommendations from ListenBrainz.

### Configuration

```python
# Environment variables
LISTENBRAINZ_TOKEN=your_token_here
LISTENBRAINZ_SERVER=https://api.listenbrainz.org
```

### Methods

#### get_recommended_recording_mbids() → List[str]

Get raw list of recording MBIDs from recommendations.

**Returns**: List of MusicBrainz recording IDs

```python
from lyra.api import ListenBrainzClient

client = ListenBrainzClient()
mbids = client.get_recommended_recording_mbids()
# ['uuid1', 'uuid2', 'uuid3', ...]
```

#### get_recommendations() → List[Recommendation]

Get the recommended recordings with their title and credited artists, resolved
through ListenBrainz in batches of 50. `RECOMMENDATIONS_PER_RUN` says how many are read.

**Returns**: One `Recommendation(recording_mbid, title, artists)` per recording. `artists` holds `CreditedArtist(name, mbid)` entries, the main artist first.

```python
recommendations = client.get_recommendations()
# [
#     Recommendation('uuid1', 'Hey Jude', (CreditedArtist('The Beatles', 'uuid2'),)),
#     ...
# ]
```

### Rate Limiting

Default: 2 seconds between requests. Configure via:

```python
Config.API_RATE_LIMIT_DELAY = 1  # 1 second
```

## MusicBrainzClient

Resolves artist/title queries to recording metadata.

### Configuration

```python
# Environment variables
MUSICBRAINZ_SERVER=https://musicbrainz.org/ws/2
```

### Methods

#### search_recording(title: str, artist: str, album: Optional[str] = None) → Optional[Dict]

Search for recording metadata by title and artist.

**Parameters**:
- `title`: Track title
- `artist`: Artist name  
- `album`: Album name (optional)

**Returns**: Recording metadata dict or None

```python
from lyra.api import MusicBrainzClient

client = MusicBrainzClient()
result = client.search_recording('Hey Jude', 'The Beatles')
# {
#     'recording_mbid': 'uuid-here',
#     'title': 'Hey Jude',
#     'artist': 'The Beatles',
#     'album': 'Hey Jude',
#     'year': 2014,
#     'release_date': '2014-11-17',
#     'track_position': 1
# }
```

### Search Normalization

The client automatically:
- Removes parenthetical disambiguation (e.g., "(Remastered)" → removed)
- Tries title/artist combinations in different orders
- Handles special characters and encoding

## LidarrClient

Manages artist addition to Lidarr.

### Configuration

```python
# Environment variables
LIDARR_API_KEY=your_api_key
LIDARR_SERVER=http://localhost:8686
LIDARR_QUALITY_PROFILE_ID=1
LIDARR_METADATA_PROFILE_ID=1
LIDARR_ROOT_PATH=/music
```

### Methods

#### add_artist(artist_name: str, artist_mbid: Optional[str] = None) → Optional[str]

Add artist to Lidarr with quality settings. Only a result with the requested MBID or exactly the requested name is added.

**Parameters**:
- `artist_name`: Artist name
- `artist_mbid`: MusicBrainz artist ID; when given, Lidarr is asked for exactly that artist

**Returns**: The name Lidarr gives the artist if it was added, None otherwise

```python
from lyra.api import LidarrClient

client = LidarrClient()
name = client.add_artist('The Beatles')
```

#### get_existing_artists() → Dict[str, str]

Get the artists already in Lidarr.

**Returns**: Artist names by MusicBrainz artist ID

```python
existing = client.get_existing_artists()
# {'uuid1': 'The Beatles', 'uuid2': 'Pink Floyd', ...}
```

### Rate Limiting

MusicBrainz has strict rate limits:
- Default: 2 seconds between requests
- A GET is retried up to three times on 429, 500, 502, 503 and 504

## Error Handling

A request that gets no usable answer raises `APIError`, so a server that is down is not taken for an empty one:

```python
from lyra.api import ListenBrainzClient
from lyra.api.base import APIError

client = ListenBrainzClient()

try:
    recommendations = client.get_recommendations()
    if not recommendations:
        print("No recommendations available")
except APIError as e:
    print(f"API error: {e}")
```

## Timeout Behavior

10 seconds per request, 30 for Lidarr, which asks its own metadata server while it answers.

## Usage Example: Complete Integration

```python
from lyra.api import ListenBrainzClient, LidarrClient

# Initialize clients
lb_client = ListenBrainzClient()
lidarr_client = LidarrClient()

# 1. Get recommendations
recommendations = lb_client.get_recommendations()

# 2. Get existing artists in Lidarr
existing = lidarr_client.get_existing_artists()

# 3. Add new artists
for recommendation in recommendations:
    for artist in recommendation.artists:
        if artist.mbid not in existing:
            existing[artist.mbid] = artist.name
            if lidarr_client.add_artist(artist.name, artist_mbid=artist.mbid):
                print(f"Added: {artist.name}")
```
