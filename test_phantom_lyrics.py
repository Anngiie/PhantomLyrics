"""
Phantom Lyrics - Unit Tests
============================
Tests for the pure functions: title cleaning, artist/title splitting,
LRC parsing, and matching songs from the lyrics sources.

Run with:
    python -m pytest test_phantom_lyrics.py -v

Or without pytest:
    python test_phantom_lyrics.py
"""

import base64
import hashlib
import os
from unittest.mock import patch

from title_utils import clean_youtube_title, split_artist_title, resolve_song, clean_artist
import lyrics_fetcher
from lyrics_fetcher import (
    LyricLine,
    LyricsResult,
    parse_lrc,
    _parse_ytmusic_lyrics,
    _parse_ytmusic_songs,
    _pick_ytmusic_song,
    _search_lrclib,
    _title_similarity,
)
from phantom_lyrics import decide_lock
from spotify_client import (
    make_pkce_pair,
    parse_playback,
    interpolate_position,
    is_premium_required,
    is_missing_permissions,
    has_required_scopes,
    SCOPES,
    SpotifyClient,
)
from config import _load_spotify_client_id


# ─── clean_youtube_title ──────────────────────────────────────

def test_clean_basic_youtube_title():
    raw = "Linkin Park - In the End (Official Video) - YouTube"
    assert clean_youtube_title(raw) == "Linkin Park - In the End"

def test_clean_firefox_em_dash_suffix():
    raw = "Motörhead – The Hammer (Official Audio) - YouTube — Mozilla Firefox"
    assert clean_youtube_title(raw) == "Motörhead – The Hammer"

def test_clean_tab_counter_prefix():
    raw = "(226) Motörhead – The Hammer (Official Audio) - YouTube — Mozilla Firefox"
    assert clean_youtube_title(raw) == "Motörhead – The Hammer"

def test_clean_bracketed_tags():
    raw = "Artist - Song [MV] - YouTube"
    assert clean_youtube_title(raw) == "Artist - Song"

def test_clean_no_tags():
    raw = "Artist - Song Name"
    assert clean_youtube_title(raw) == "Artist - Song Name"

def test_clean_empty_string():
    assert clean_youtube_title("") == ""


# ─── split_artist_title ───────────────────────────────────────

def test_split_hyphen():
    artist, title = split_artist_title("Linkin Park - In the End")
    assert artist == "Linkin Park"
    assert title == "In the End"

def test_split_en_dash():
    artist, title = split_artist_title("Motörhead – The Hammer")
    assert artist == "Motörhead"
    assert title == "The Hammer"

def test_split_em_dash():
    artist, title = split_artist_title("Artist — Song")
    assert artist == "Artist"
    assert title == "Song"

def test_split_keeps_hyphenated_artist():
    assert split_artist_title("Jay-Z - 99 Problems") == ("Jay-Z", "99 Problems")

def test_split_no_separator():
    artist, title = split_artist_title("Just A Title")
    assert artist == ""
    assert title == "Just A Title"


# ─── parse_lrc ────────────────────────────────────────────────

def test_parse_basic_lrc():
    lrc = "[00:12.00]First line\n[00:15.50]Second line\n[00:18.20]Third line"
    lines = parse_lrc(lrc)
    assert len(lines) == 3
    assert lines[0].timestamp == 12.0
    assert lines[0].text == "First line"
    assert lines[1].timestamp == 15.5
    assert lines[2].timestamp == 18.2

def test_parse_skips_metadata_tags():
    lrc = "[ti:Song Title]\n[ar:Artist]\n[00:12.00]Actual lyric"
    lines = parse_lrc(lrc)
    assert len(lines) == 1
    assert lines[0].text == "Actual lyric"

def test_parse_empty_string():
    assert parse_lrc("") == []

def test_parse_multiple_timestamps_per_line():
    lrc = "[00:12.00][00:45.00]Repeated line"
    lines = parse_lrc(lrc)
    assert len(lines) == 2
    assert lines[0].timestamp == 12.0
    assert lines[1].timestamp == 45.0
    assert lines[0].text == "Repeated line"
    assert lines[1].text == "Repeated line"

def test_parse_variable_fraction_digits():
    lines = parse_lrc("[00:10.5]Tenths\n[00:11.34]Centis\n[00:12.345]Millis")
    assert lines[0].timestamp == 10.5
    assert abs(lines[1].timestamp - 11.34) < 1e-9
    assert abs(lines[2].timestamp - 12.345) < 1e-9


# ─── _title_similarity ────────────────────────────────────────

def test_similarity_exact_match():
    assert _title_similarity("In the End", "In the End") == 1.0

def test_similarity_partial_match():
    assert _title_similarity("In the End (Remix)", "In the End") == 0.8

def test_similarity_no_match():
    assert _title_similarity("Completely Different", "In the End") == 0.0

def test_similarity_ignores_accents_and_punctuation():
    assert _title_similarity("Pogledaj dom svoj, anđele", "POGLEDAJ DOM SVOJ ANDJELE") == 1.0
    assert _title_similarity("Zar ja da ti brišem suze", "Zar ja da ti brisem suze") == 1.0

def test_similarity_partial_match_needs_whole_words():
    assert _title_similarity("Kajanje", "Ja") == 0.0


# ─── lyrics sources ───────────────────────────────────────────

BENZ = {"video_id": "x", "title": "Benz ili Bimmer", "artists": ["Rasta", "Alen Sakić"], "duration": 185}

def test_title_only_search_needs_same_title_and_length():
    entries = [
        {"id": 1, "trackName": "Suza", "duration": 240.0, "syncedLyrics": "[00:01.00]Wrong length"},
        {"id": 2, "trackName": "Suza i smeh", "duration": None, "syncedLyrics": "[00:01.00]No length"},
        {"id": 3, "trackName": "Kiša", "duration": 200.0, "syncedLyrics": "[00:01.00]Wrong title"},
        {"id": 4, "trackName": "Suza", "duration": 201.0, "syncedLyrics": "[00:01.00]Right"},
    ]
    with patch.object(lyrics_fetcher._session, "get") as get:
        get.return_value.json.return_value = entries
        assert _search_lrclib("", "Suza", 200.0).synced_lines[0].text == "Right"
        assert _search_lrclib("", "Suza", 300.0) is None

def test_artist_search_skips_other_songs_by_the_artist():
    other = {"id": 1, "trackName": "U tvoj osmeh stane sve", "artistName": "Obojeni Program", "syncedLyrics": "[00:01.00]Other"}
    right = {"id": 2, "trackName": "Kako to misliš: mi", "artistName": "Obojeni Program", "plainLyrics": "Right"}
    with (
        patch.object(lyrics_fetcher._session, "get") as get,
        patch.object(lyrics_fetcher, "_fetch_by_id", return_value=None),
    ):
        get.return_value.json.return_value = [other, right]
        assert _search_lrclib("Obojeni Program", "Kako to misliš mi").plain_lyrics == "Right"

def test_fallback_keeps_plain_lyrics_unless_it_has_synced():
    plain = LyricsResult(plain_lyrics="LRCLib")
    unsynced = LyricsResult(plain_lyrics="YouTube Music")
    synced = LyricsResult(synced_lines=[LyricLine(1.0, "YouTube Music")])
    for fallback, expected in [(None, plain), (unsynced, plain), (synced, synced)]:
        with (
            patch.object(lyrics_fetcher, "_cache", {}),
            patch.object(lyrics_fetcher, "_save_cache_to_disk"),
            patch.object(lyrics_fetcher, "_search_lrclib", return_value=plain),
            patch.object(lyrics_fetcher, "_search_ytmusic", return_value=fallback),
        ):
            assert lyrics_fetcher.search_lyrics("Bjesovi", "Ime", 293.0) is expected

def test_parse_ytmusic_songs():
    def column(*texts):
        return {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": t} for t in texts]}}}

    item = {
        "playlistItemData": {"videoId": "x"},
        "flexColumns": [
            column("Benz ili Bimmer"),
            column("Rasta", " & ", "Alen Sakić", " • ", "Benz ili Bimmer", " • ", "3:05"),
            column("74M plays"),
        ],
    }
    response = {"contents": [{"musicShelfRenderer": {"contents": [{"musicResponsiveListItemRenderer": item}]}}]}
    assert _parse_ytmusic_songs(response) == [BENZ]

def test_pick_ytmusic_song_finds_artist_in_video_title():
    title = "RASTA FEAT. ALEN SAKIC - BENZ ILI BIMMER"
    assert _pick_ytmusic_song([BENZ], "Some Channel", title, 192.0) is BENZ

def test_pick_ytmusic_song_accepts_same_length_with_other_artist():
    assert _pick_ytmusic_song([BENZ], "Some Channel", "Benz ili Bimmer", 184.0) is BENZ

def test_pick_ytmusic_song_rejects_other_songs():
    assert _pick_ytmusic_song([BENZ], "Some Channel", "Benz ili Bimmer", 240.0) is None
    assert _pick_ytmusic_song([BENZ], "Rasta", "Kavasaki", 185.0) is None

def test_pick_ytmusic_song_needs_artist_outside_the_title():
    self_titled = {**BENZ, "title": "Kiša", "artists": ["Kiša"]}
    assert _pick_ytmusic_song([self_titled], "Some Channel", "Kiša pada", 240.0) is None
    assert _pick_ytmusic_song([self_titled], "Kiša", "Kiša", 240.0) is self_titled

def test_pick_ytmusic_song_prefers_closest_length():
    live = {**BENZ, "duration": 300}
    assert _pick_ytmusic_song([live, BENZ], "Rasta", "Benz ili Bimmer", 186.0) is BENZ

def test_parse_ytmusic_lyrics():
    timed = {"lyricLine": "Gde si", "cueRange": {"startTimeMilliseconds": "11580"}}
    assert _parse_ytmusic_lyrics({"a": {"timedLyricsData": [timed]}}) == ([LyricLine(11.58, "Gde si")], "Gde si")
    assert _parse_ytmusic_lyrics({"timedLyricsData": [{"lyricLine": "Gde si"}]}) == ([], "Gde si")
    assert _parse_ytmusic_lyrics({"musicMessageModel": {}}) == ([], "")


# ─── resolve_song ─────────────────────────────────────────────

def test_resolve_uses_metadata_when_present():
    assert resolve_song("Linkin Park", "In the End", True) == ("Linkin Park", "In the End")

def test_resolve_strips_topic_suffix():
    assert resolve_song("Adele - Topic", "Hello", True) == ("Adele", "Hello")

def test_resolve_strips_tags_from_metadata_title():
    assert resolve_song("Adele", "Hello (Official Video)", True) == ("Adele", "Hello")

def test_resolve_falls_back_to_title_parsing():
    # No usable metadata: parse a combined "Artist - Title - YouTube" string.
    assert resolve_song("", "Adele - Hello - YouTube", False) == ("Adele", "Hello")

def test_resolve_metadata_without_artist_falls_back():
    assert resolve_song("", "Adele - Hello", True) == ("Adele", "Hello")

def test_clean_artist_plain():
    assert clean_artist("Linkin Park") == "Linkin Park"


# ─── decide_lock ──────────────────────────────────────────────

def test_lock_claim_when_idle_and_playing():
    assert decide_lock(None, 1, True) == ("claim", 1)

def test_lock_ignore_when_idle_and_paused():
    assert decide_lock(None, 1, False) == ("ignore", None)

def test_lock_hold_while_active_plays():
    assert decide_lock(1, 1, True) == ("hold", 1)

def test_lock_release_when_active_pauses():
    assert decide_lock(1, 1, False) == ("release", None)

def test_lock_ignores_other_tab():
    assert decide_lock(1, 2, True) == ("ignore", 1)


# ─── Spotify: make_pkce_pair ──────────────────────────────────

def test_pkce_verifier_length_in_range():
    verifier, _ = make_pkce_pair()
    assert 43 <= len(verifier) <= 128

def test_pkce_challenge_is_s256_of_verifier():
    verifier, challenge = make_pkce_pair()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert challenge == expected

def test_pkce_challenge_is_url_safe_no_padding():
    _, challenge = make_pkce_pair()
    assert "=" not in challenge and "+" not in challenge and "/" not in challenge

def test_pkce_pairs_are_unique():
    assert make_pkce_pair()[0] != make_pkce_pair()[0]


# ─── Spotify: parse_playback ──────────────────────────────────

def _playback_json(**overrides):
    data = {
        "is_playing": True,
        "progress_ms": 42000,
        "item": {
            "name": "Blinding Lights",
            "artists": [{"name": "The Weeknd"}],
            "album": {"name": "After Hours"},
            "duration_ms": 200000,
            "id": "abc123",
        },
    }
    data.update(overrides)
    return data

def test_parse_playback_basic():
    state = parse_playback(_playback_json())
    assert state["artist"] == "The Weeknd"
    assert state["title"] == "Blinding Lights"
    assert state["album"] == "After Hours"
    assert state["progress_ms"] == 42000
    assert state["duration_ms"] == 200000
    assert state["is_playing"] is True

def test_parse_playback_uses_primary_artist():
    data = _playback_json()
    data["item"]["artists"] = [{"name": "Metro Boomin"}, {"name": "The Weeknd"}]
    assert parse_playback(data)["artist"] == "Metro Boomin"

def test_parse_playback_none_when_no_item():
    assert parse_playback({"is_playing": False, "item": None}) is None

def test_parse_playback_handles_missing_progress():
    data = _playback_json(progress_ms=None)
    assert parse_playback(data)["progress_ms"] == 0


# ─── Spotify: interpolate_position ────────────────────────────

def test_interpolate_advances_while_playing():
    assert interpolate_position(10.0, 2.0, True, 200.0) == 12.0

def test_interpolate_frozen_while_paused():
    assert interpolate_position(10.0, 2.0, False, 200.0) == 10.0

def test_interpolate_clamps_to_duration():
    assert interpolate_position(199.0, 5.0, True, 200.0) == 200.0

def test_interpolate_ignores_negative_elapsed():
    assert interpolate_position(10.0, -3.0, True, 200.0) == 10.0


# ─── Spotify: is_premium_required ─────────────────────────────

def test_premium_required_true_from_reason():
    body = {"error": {"status": 403, "message": "Player command failed: Premium required",
                      "reason": "PREMIUM_REQUIRED"}}
    assert is_premium_required(body) is True

def test_premium_required_true_from_message_without_reason():
    body = {"error": {"status": 403, "message": "Player command failed: Premium required"}}
    assert is_premium_required(body) is True

def test_premium_required_false_for_restriction_violated():
    body = {"error": {"status": 403, "message": "Player command failed: Restriction violated",
                      "reason": "UNKNOWN"}}
    assert is_premium_required(body) is False

def test_premium_required_false_for_empty_body():
    assert is_premium_required({}) is False


# ─── Spotify: scope handling ──────────────────────────────────

def test_has_required_scopes_true_for_full_grant():
    assert has_required_scopes(SCOPES) is True

def test_has_required_scopes_true_when_reordered_with_extras():
    granted = "user-read-currently-playing extra user-modify-playback-state user-read-playback-state"
    assert has_required_scopes(granted) is True

def test_has_required_scopes_false_when_control_scope_missing():
    # The exact real-world failure: read scope present, modify scope absent.
    granted = "user-read-playback-state user-read-currently-playing"
    assert has_required_scopes(granted) is False

def test_has_required_scopes_false_for_empty():
    assert has_required_scopes("") is False

def test_missing_permissions_true_for_scope_error():
    body = {"error": {"status": 401, "message": "Permissions missing"}}
    assert is_missing_permissions(body) is True

def test_missing_permissions_false_for_expired_token():
    body = {"error": {"status": 401, "message": "The access token expired"}}
    assert is_missing_permissions(body) is False


# ─── Spotify: control gating ──────────────────────────────────

def test_control_short_circuits_when_disabled():
    # can_control off → control calls return False without touching the network.
    client = SpotifyClient("fake_client_id")
    client.can_control = False
    assert client.play() is False
    assert client.pause() is False
    assert client.next() is False
    assert client.previous() is False
    assert client.seek(1000) is False


# ─── Spotify: Client ID override ──────────────────────────────

def test_client_id_env_var_takes_precedence():
    saved = os.environ.get("SPOTIFY_CLIENT_ID")
    os.environ["SPOTIFY_CLIENT_ID"] = "env_override_id"
    try:
        assert _load_spotify_client_id() == "env_override_id"
    finally:
        if saved is None:
            del os.environ["SPOTIFY_CLIENT_ID"]
        else:
            os.environ["SPOTIFY_CLIENT_ID"] = saved


# ─── Run without pytest ───────────────────────────────────────

if __name__ == "__main__":
    tests = [
        test_clean_basic_youtube_title, test_clean_firefox_em_dash_suffix,
        test_clean_tab_counter_prefix, test_clean_bracketed_tags,
        test_clean_no_tags, test_clean_empty_string,
        test_split_hyphen, test_split_en_dash, test_split_em_dash,
        test_split_keeps_hyphenated_artist, test_split_no_separator,
        test_parse_basic_lrc, test_parse_skips_metadata_tags,
        test_parse_empty_string, test_parse_multiple_timestamps_per_line,
        test_parse_variable_fraction_digits,
        test_similarity_exact_match, test_similarity_partial_match,
        test_similarity_no_match,
        test_similarity_ignores_accents_and_punctuation,
        test_similarity_partial_match_needs_whole_words,
        test_title_only_search_needs_same_title_and_length,
        test_artist_search_skips_other_songs_by_the_artist,
        test_fallback_keeps_plain_lyrics_unless_it_has_synced,
        test_parse_ytmusic_songs,
        test_pick_ytmusic_song_finds_artist_in_video_title,
        test_pick_ytmusic_song_accepts_same_length_with_other_artist,
        test_pick_ytmusic_song_rejects_other_songs,
        test_pick_ytmusic_song_needs_artist_outside_the_title,
        test_pick_ytmusic_song_prefers_closest_length,
        test_parse_ytmusic_lyrics,
        test_resolve_uses_metadata_when_present, test_resolve_strips_topic_suffix,
        test_resolve_strips_tags_from_metadata_title,
        test_resolve_falls_back_to_title_parsing,
        test_resolve_metadata_without_artist_falls_back, test_clean_artist_plain,
        test_lock_claim_when_idle_and_playing, test_lock_ignore_when_idle_and_paused,
        test_lock_hold_while_active_plays, test_lock_release_when_active_pauses,
        test_lock_ignores_other_tab,
        test_pkce_verifier_length_in_range, test_pkce_challenge_is_s256_of_verifier,
        test_pkce_challenge_is_url_safe_no_padding, test_pkce_pairs_are_unique,
        test_parse_playback_basic, test_parse_playback_uses_primary_artist,
        test_parse_playback_none_when_no_item, test_parse_playback_handles_missing_progress,
        test_interpolate_advances_while_playing, test_interpolate_frozen_while_paused,
        test_interpolate_clamps_to_duration, test_interpolate_ignores_negative_elapsed,
        test_premium_required_true_from_reason,
        test_premium_required_true_from_message_without_reason,
        test_premium_required_false_for_restriction_violated,
        test_premium_required_false_for_empty_body,
        test_has_required_scopes_true_for_full_grant,
        test_has_required_scopes_true_when_reordered_with_extras,
        test_has_required_scopes_false_when_control_scope_missing,
        test_has_required_scopes_false_for_empty,
        test_missing_permissions_true_for_scope_error,
        test_missing_permissions_false_for_expired_token,
        test_control_short_circuits_when_disabled,
        test_client_id_env_var_takes_precedence,
    ]
    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except AssertionError as e:
            print(f"  FAIL  {test.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"  ERROR {test.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed, {len(tests)} total")
    exit(1 if failed else 0)
