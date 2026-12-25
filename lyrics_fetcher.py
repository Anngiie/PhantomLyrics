"""
Phantom Lyrics - Lyrics Fetcher
=================================
Handles querying the LRCLib API to fetch synchronized lyrics (LRC format),
parsing the LRC timestamps, and storing the result for the UI to display.

Songs LRCLib doesn't have synced are looked up on YouTube Music.

LRCLib API: https://lrclib.net
  - Search: GET https://lrclib.net/api/search?q=artist+title
  - Get by ID: GET https://lrclib.net/api/get/{id}

LRC Format (example):
    [00:12.00] First line of the song
    [00:15.50] Second line of the song
    [00:18.20] Third line with more words

Each line is stored as a tuple: (timestamp_seconds, text)
"""

import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterator, Optional

import requests

logger = logging.getLogger(__name__)

# ─── Data Structures ───────────────────────────────────────────


@dataclass
class LyricLine:
    """A single line of lyrics with its timestamp in seconds."""

    timestamp: float  # Time in seconds when this line should appear
    text: str         # The lyric text (empty string for instrumental breaks)


@dataclass
class LyricsResult:
    """The result of a lyrics fetch, including parsed lines and metadata."""

    title: str = ""
    artist: str = ""
    synced_lines: list[LyricLine] = field(default_factory=list)
    plain_lyrics: str = ""  # Fallback: unsynced lyrics
    source_url: str = ""    # URL of the LRCLib entry (useful for debugging)
    fetched_at: float = 0.0  # Unix timestamp of when this was fetched
    sync_offset: float = 0.0  # User-adjusted offset in seconds (persisted)

    @property
    def has_synced_lyrics(self) -> bool:
        """Whether we have timestamped (synced) lyrics."""
        return len(self.synced_lines) > 0

    @property
    def duration_hint(self) -> float:
        """The timestamp of the last line — useful as a rough song duration."""
        if self.synced_lines:
            return self.synced_lines[-1].timestamp
        return 0.0


# ─── LRC Parser ────────────────────────────────────────────────

# Matches LRC timestamp tags like [00:12.50] or [01:23.45]
_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")


def parse_lrc(lrc_text: str) -> list[LyricLine]:
    """
    Parse an LRC (LyRiCs) formatted string into a list of LyricLine objects.

    Handles:
      - Standard [mm:ss.xx] timestamps
      - Multiple timestamps per line (the line is duplicated for each)
      - Empty lines / instrumental markers
      - Metadata tags ([ti:...], [ar:...], etc.) are ignored

    Args:
        lrc_text: Raw LRC string, one line per timestamp group.

    Returns:
        Sorted list of LyricLine objects by timestamp.
    """
    lines: list[LyricLine] = []

    for raw_line in lrc_text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue

        # Find all timestamp tags on this line
        tags = list(_LRC_TAG_RE.finditer(raw_line))

        if not tags:
            continue  # Metadata line or blank

        # Extract the lyric text (everything after the last tag)
        last_tag_end = tags[-1].end()
        text = raw_line[last_tag_end:].strip()

        # If multiple tags, create a line for each tag
        for tag in tags:
            minutes = int(tag.group(1))
            seconds = int(tag.group(2))
            centis = tag.group(3)
            # The fractional part may be 1-3 digits (tenths, centiseconds, or
            # milliseconds). Scale by its own length so [00:12.5] = 12.5s and
            # [00:12.345] = 12.345s (instead of truncating to 12.34s).
            fraction = int(centis) / (10 ** len(centis)) if centis else 0.0
            timestamp = minutes * 60.0 + seconds + fraction
            lines.append(LyricLine(timestamp=timestamp, text=text))

    # Sort by timestamp — important for correct display order
    lines.sort(key=lambda l: l.timestamp)
    return lines


# ─── LRCLib API Client ─────────────────────────────────────────


# Use a session for connection reuse across requests
_session = requests.Session()
_session.headers.update(
    {
        "User-Agent": "PhantomLyrics/1.0 (Desktop Overlay; +https://github.com/Anngiie/PhantomLyrics)",
        "Accept": "application/json",
    }
)

# ─── YouTube Music (fallback source) ───────────────────────────
# Unofficial: these are the requests music.youtube.com and its Android app make.
# They need no account or API key. Only the Android client gets synced lyrics.

_YTMUSIC_WEB = {"clientName": "WEB_REMIX", "clientVersion": "1.20261201.01.00"}
_YTMUSIC_ANDROID = {"clientName": "ANDROID_MUSIC", "clientVersion": "7.21.50"}
_YTMUSIC_SONGS_FILTER = "EgWKAQIIAWoMEA4QChADEAQQCRAF"

_ytmusic_session = requests.Session()
_ytmusic_session.headers.update({"User-Agent": "Mozilla/5.0"})

# How far apart, in seconds, two lengths of the same recording can be.
_DURATION_TOLERANCE = 2.0

# Simple in-memory cache to avoid re-fetching the same song
_cache: dict[str, LyricsResult] = {}
_MAX_CACHE_SIZE = 100

# Disk cache — persists across runs so previously played songs load instantly
# and work offline.
_CACHE_DIR = Path.home() / ".phantom_lyrics"
_CACHE_FILE = _CACHE_DIR / "lyrics_cache.json"


def _serialize_result(result: LyricsResult) -> dict:
    """Serialize a LyricsResult to a JSON-compatible dict."""
    return {
        "title": result.title,
        "artist": result.artist,
        "synced_lines": [{"timestamp": l.timestamp, "text": l.text} for l in result.synced_lines],
        "plain_lyrics": result.plain_lyrics,
        "source_url": result.source_url,
        "fetched_at": result.fetched_at,
        "sync_offset": result.sync_offset,
    }


def _deserialize_result(data: dict) -> LyricsResult:
    """Reconstruct a LyricsResult from a dict (disk cache load)."""
    return LyricsResult(
        title=data.get("title", ""),
        artist=data.get("artist", ""),
        synced_lines=[LyricLine(timestamp=l["timestamp"], text=l["text"]) for l in data.get("synced_lines", [])],
        plain_lyrics=data.get("plain_lyrics", ""),
        source_url=data.get("source_url", ""),
        fetched_at=data.get("fetched_at", 0.0),
        sync_offset=data.get("sync_offset", 0.0),
    )


def _save_cache_to_disk() -> None:
    """Write the in-memory cache to disk so it survives restarts."""
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {key: _serialize_result(r) for key, r in _cache.items()}
        _CACHE_FILE.write_text(json.dumps(payload))
    except Exception:
        logger.debug("Could not write lyrics cache to disk.", exc_info=True)


def _load_cache_from_disk() -> None:
    """Load the disk cache into memory on startup."""
    try:
        if _CACHE_FILE.exists():
            raw = _CACHE_FILE.read_text().strip()
            if not raw:
                return
            payload = json.loads(raw)
            for key, data in payload.items():
                _cache[key] = _deserialize_result(data)
            # Enforce the cap in case the on-disk file holds more than
            # _MAX_CACHE_SIZE entries (drop the oldest first, FIFO).
            while len(_cache) > _MAX_CACHE_SIZE:
                del _cache[next(iter(_cache))]
            logger.info(f"Loaded {len(_cache)} cached lyrics from disk.")
    except Exception:
        logger.debug("Could not load lyrics cache from disk.", exc_info=True)


def init_cache() -> None:
    """Load the disk cache into memory. Call once on app startup."""
    _load_cache_from_disk()


def save_sync_offset(artist: str, title: str, offset: float) -> None:
    """Update the sync offset for a cached song and persist to disk."""
    key = _cache_key(artist, title)
    if key in _cache:
        _cache[key].sync_offset = offset
        _save_cache_to_disk()


def _cache_key(artist: str, title: str) -> str:
    """Normalize artist + title into a cache key."""
    return f"{artist.lower().strip()}|{title.lower().strip()}"


def search_lyrics(artist: str, title: str, duration: float = 0.0) -> Optional[LyricsResult]:
    """
    Search for synchronized lyrics matching the given artist and title.

    Strategy (fallback chain):
      1. Check in-memory/disk cache.
      2. Search LRCLib (primary source).
      3. If LRCLib has nothing, search it by title and length only, in case
         the artist is wrong (e.g. the name of the channel that uploaded it).
      4. If there are still no synced lyrics, try YouTube Music (fallback source).
      5. Cache and return the result.

    Args:
        artist: Artist name (e.g., "Linkin Park").
        title: Song title (e.g., "In the End").
        duration: Length in seconds, or 0 if unknown.

    Returns:
        LyricsResult if found, None otherwise.
    """
    key = _cache_key(artist, title)

    # 1. Cache check
    if key in _cache:
        logger.debug(f"Cache hit: {artist} - {title}")
        return _cache[key]

    # 2. Try LRCLib first
    result = _search_lrclib(artist, title)

    # 3. Retry without the artist
    if result is None and artist and duration:
        result = _search_lrclib("", title, duration)

    # 4. Fallback to YouTube Music, keeping LRCLib's plain lyrics if it has none synced
    if result is None or not result.has_synced_lyrics:
        fallback = _search_ytmusic(artist, title, duration)
        if fallback and (result is None or fallback.has_synced_lyrics):
            result = fallback

    if result is None:
        logger.info(f"No results found for: {artist} - {title}")
        return None

    # 5. Cache (in-memory + disk)
    if len(_cache) >= _MAX_CACHE_SIZE:
        # Evict oldest entry (simple FIFO)
        oldest = next(iter(_cache))
        del _cache[oldest]
    _cache[key] = result
    _save_cache_to_disk()

    if result.has_synced_lyrics:
        logger.info(
            f"Got synced lyrics for '{result.title}': "
            f"{len(result.synced_lines)} lines"
        )
    else:
        logger.info(f"Got plain (unsynced) lyrics for '{result.title}'")

    return result


def _search_lrclib(artist: str, title: str, duration: float = 0.0) -> Optional[LyricsResult]:
    """
    Search LRCLib for lyrics (primary source).

    With a duration, only entries of that length count.
    """
    logger.info(f"Searching LRCLib for: {artist} - {title}")
    query = f"{artist} {title}".strip()

    try:
        resp = _session.get(
            "https://lrclib.net/api/search",
            params={"q": query},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.error(f"LRCLib search failed: {e}")
        return None

    # LRCLib also matches album names, so it can return other songs by the artist.
    results = [r for r in results if _title_similarity(r["trackName"], title) >= 0.8]
    if duration:
        results = [
            r for r in results
            if abs((r["duration"] or 0) - duration) <= _DURATION_TOLERANCE
        ]

    if not results:
        return None

    # Pick the best result
    best = _pick_best_result(results, title, artist)

    # Build the result
    synced = best.get("syncedLyrics") or ""
    plain = best.get("plainLyrics") or ""

    lyric_lines = parse_lrc(synced) if synced else []

    result = LyricsResult(
        title=best.get("trackName", title),
        artist=best.get("artistName", artist),
        synced_lines=lyric_lines,
        plain_lyrics=plain,
        source_url=f"https://lrclib.net/api/get/{best.get('id', '')}",
        fetched_at=time.time(),
    )

    # Handle edge case: search returned no synced lyrics, but has an ID
    # → try the direct GET endpoint which sometimes has more data.
    if not result.has_synced_lyrics and best.get("id"):
        logger.debug("Search returned plain lyrics only, trying direct fetch...")
        direct = _fetch_by_id(best["id"])
        if direct and direct.has_synced_lyrics:
            result = direct
            result.source_url = f"https://lrclib.net/api/get/{best['id']}"

    return result


def _search_ytmusic(artist: str, title: str, duration: float) -> Optional[LyricsResult]:
    """Search YouTube Music for lyrics (fallback source)."""
    logger.info(f"Searching YouTube Music for: {artist} - {title}")
    try:
        found = _ytmusic_request(
            "search", _YTMUSIC_WEB, query=f"{artist} {title}", params=_YTMUSIC_SONGS_FILTER
        )
        song = _pick_ytmusic_song(_parse_ytmusic_songs(found), artist, title, duration)
        if song is None:
            return None

        watch_page = _ytmusic_request("next", _YTMUSIC_WEB, videoId=song["video_id"])
        lyrics_id = next(
            (i for i in _find_all(watch_page, "browseId") if i.startswith("MPLY")), None
        )
        if lyrics_id is None:
            return None

        lyrics_page = _ytmusic_request("browse", _YTMUSIC_ANDROID, browseId=lyrics_id)
        synced, plain = _parse_ytmusic_lyrics(lyrics_page)
    except (requests.RequestException, LookupError, ValueError) as e:
        logger.error(f"YouTube Music search failed: {e!r}")
        return None

    if not plain:
        return None

    return LyricsResult(
        title=song["title"],
        artist=", ".join(song["artists"]),
        synced_lines=synced,
        plain_lyrics=plain,
        source_url=f"https://music.youtube.com/watch?v={song['video_id']}",
        fetched_at=time.time(),
    )


def _ytmusic_request(endpoint: str, client: dict, **body) -> dict:
    resp = _ytmusic_session.post(
        f"https://music.youtube.com/youtubei/v1/{endpoint}",
        json={"context": {"client": client}, **body},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def _find_all(node, key: str) -> Iterator:
    """Yield every value stored under `key`, however deeply it is nested."""
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _find_all(child, key)


def _parse_ytmusic_songs(response: dict) -> list[dict]:
    """Extract the songs from a YouTube Music search response."""
    songs = []
    for item in _find_all(response, "musicResponsiveListItemRenderer"):
        columns = [[run["text"] for run in runs] for runs in _find_all(item["flexColumns"], "runs")]
        # details: ["Rasta", " & ", "Alen Sakić", " • ", "Album", " • ", "3:05"]
        (title, *_), details = columns[:2]
        seconds = 0
        for part in details[-1].split(":"):
            seconds = seconds * 60 + int(part)
        songs.append({
            "video_id": item["playlistItemData"]["videoId"],
            "title": title,
            "artists": details[:details.index(" • ")][::2],
            "duration": seconds,
        })
    return songs


def _pick_ytmusic_song(
    songs: list[dict], artist: str, title: str, duration: float
) -> Optional[dict]:
    """Pick the song with this title and either the same artist or the same length."""
    # Music videos often have the artist in the title and the channel as artist.
    playing = f" {_normalize(f'{artist} {title}')} "

    def is_match(song: dict) -> bool:
        without_title = playing.replace(f" {_normalize(song['title'])} ", " ", 1)
        return _title_similarity(song["title"], title) >= 0.8 and (
            any(f" {_normalize(name)} " in without_title for name in song["artists"])
            or abs(song["duration"] - duration) <= _DURATION_TOLERANCE
        )

    return min(
        filter(is_match, songs),
        key=lambda s: (-_title_similarity(s["title"], title), abs(s["duration"] - duration)),
        default=None,
    )


def _parse_ytmusic_lyrics(response: dict) -> tuple[list[LyricLine], str]:
    """Extract (synced lines, plain lyrics). Unsynced lyrics have no cueRange."""
    lines = next(_find_all(response, "timedLyricsData"), [])
    synced = [
        LyricLine(int(line["cueRange"]["startTimeMilliseconds"]) / 1000, line["lyricLine"])
        for line in lines
        if "cueRange" in line
    ]
    return synced, "\n".join(line["lyricLine"] for line in lines)


def _normalize(text: str) -> str:
    """Lowercase and drop accents and punctuation, so "Kukavičluk!" matches "kukavicluk"."""
    text = unicodedata.normalize("NFKD", text.lower().replace("đ", "dj"))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", text))


def _title_similarity(a: str, b: str) -> float:
    """Rough title similarity score (0-1)."""
    a, b = _normalize(a), _normalize(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if f" {b} " in f" {a} " or f" {a} " in f" {b} ":
        return 0.8
    # Shared word count as a simple heuristic
    a_words = set(a.split())
    b_words = set(b.split())
    return len(a_words & b_words) / max(len(a_words), len(b_words))


def _pick_best_result(results: list[dict], title: str, artist: str) -> dict:
    """
    From the search results, pick the entry most likely to be correct.

    Heuristics (in order of importance):
      1. Has synced lyrics (syncedLyrics is non-empty).
      2. Title match quality (exact vs partial).
      3. Artist match quality (exact vs partial).
    """

    def score(r: dict) -> tuple:
        has_synced = bool(r.get("syncedLyrics"))
        title_match = r.get("trackName", "").lower() == title.lower()
        artist_match = r.get("artistName", "").lower() == artist.lower()
        # Sort key: (no_synced=higher-penalty, not_exact_title=penalty, not_exact_artist=penalty)
        return (not has_synced, not title_match, not artist_match)

    return min(results, key=score)


def _fetch_by_id(lrclib_id: int) -> Optional[LyricsResult]:
    """Fetch lyrics directly from LRCLib by ID."""
    try:
        resp = _session.get(
            f"https://lrclib.net/api/get/{lrclib_id}",
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.error(f"LRCLib direct fetch failed (ID={lrclib_id}): {e}")
        return None

    synced = data.get("syncedLyrics") or ""
    return LyricsResult(
        title=data.get("trackName", ""),
        artist=data.get("artistName", ""),
        synced_lines=parse_lrc(synced) if synced else [],
        plain_lyrics=data.get("plainLyrics", ""),
        source_url=f"https://lrclib.net/api/get/{lrclib_id}",
        fetched_at=time.time(),
    )
