"""
Phantom Lyrics - Spotify Source
===============================
Adds Spotify as a lyrics-driving source alongside the browser extension.

A background poller queries the Spotify Web API's ``/me/player`` endpoint,
interpolates the playback position between polls, and reports the track in the
same shape the browser extension uses — so it plugs straight into the existing
lyrics pipeline. Because the Web API is a remote control over Spotify Connect,
this works with whatever device is active (desktop app, phone, or web player).

Playback control (play/pause, next, previous, seek) is routed to the Web API
and requires a Premium account; on a non-Premium account Spotify returns 403
and the controls disable themselves.

Auth uses the Authorization Code with PKCE flow (no client secret), so nothing
sensitive is stored or shipped. Tokens live in
``~/.phantom_lyrics/spotify_token.json``.
"""

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable, Optional
from urllib.parse import urlencode, urlparse, parse_qs

import requests

from config import CONFIG_DIR

logger = logging.getLogger(__name__)

# ─── Spotify endpoints ───────────────────────────────────────────
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"

# Read playback state + control playback + read currently-playing track.
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"

TOKEN_FILE = CONFIG_DIR / "spotify_token.json"

# Refresh a little before the token actually expires, to avoid racing 401s.
_TOKEN_EXPIRY_MARGIN_S = 60

_SUCCESS_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'><title>Phantom Lyrics</title>"
    "<style>body{background:#111;color:#eee;font-family:Segoe UI,sans-serif;"
    "display:flex;height:100vh;margin:0;align-items:center;justify-content:center}"
    "div{text-align:center}</style></head><body><div>"
    "<h2>&#127925; Spotify connected</h2>"
    "<p>You can close this tab and return to Phantom Lyrics.</p>"
    "</div></body></html>"
)


# ─── Pure helpers (unit-tested) ──────────────────────────────────


def make_pkce_pair() -> tuple[str, str]:
    """
    Return (code_verifier, code_challenge) for the PKCE flow.

    The verifier is a high-entropy URL-safe string (43-128 chars); the
    challenge is its base64url-encoded SHA-256 digest with padding stripped
    (Spotify's required "S256" method).
    """
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def parse_playback(data: dict) -> Optional[dict]:
    """
    Turn a ``/me/player`` JSON response into the flat track dict the app uses,
    or None if nothing usable is playing.

    Uses the primary (first) artist, which is how lyrics databases index tracks
    — joining every featured artist tends to hurt the LRCLib match rate.
    """
    item = data.get("item")
    if not item:
        return None
    artists = item.get("artists") or []
    artist = artists[0].get("name", "") if artists else ""
    return {
        "is_playing": bool(data.get("is_playing")),
        "progress_ms": data.get("progress_ms") or 0,
        "duration_ms": item.get("duration_ms") or 0,
        "artist": artist,
        "title": item.get("name", "") or "",
        "album": (item.get("album") or {}).get("name", "") or "",
        "track_id": item.get("id", "") or "",
    }


def interpolate_position(base_pos_s: float, elapsed_s: float, is_playing: bool,
                         duration_s: float) -> float:
    """
    Estimate the current playback position (seconds) between network polls.

    While playing, advance the last polled position by the wall-clock time
    elapsed since that poll, clamped to the track duration. While paused, the
    position is frozen at the last polled value.
    """
    if not is_playing:
        return base_pos_s
    pos = base_pos_s + max(0.0, elapsed_s)
    if duration_s > 0:
        pos = min(pos, duration_s)
    return pos


def is_premium_required(error_body: dict) -> bool:
    """
    True when a Spotify 403 body is the *permanent* "Premium required" block —
    the account can't control playback at all — rather than a transient
    contextual 403 like "Restriction violated" (reason UNKNOWN) that a Premium
    account also hits, e.g. skipping to previous at the start of a queue.

    Only the permanent case should latch the controls off; a transient 403
    should fail just the one command and leave the buttons working.
    """
    err = error_body.get("error") or {}
    if err.get("reason") == "PREMIUM_REQUIRED":
        return True
    return "premium required" in str(err.get("message", "")).lower()


def is_missing_permissions(error_body: dict) -> bool:
    """
    True if a 401 body is Spotify's scope error ("Permissions missing"), as
    opposed to an expired token. Refreshing renews an expired token but keeps
    the same scopes, so a scope error needs a full re-authorization instead of
    a refresh-and-retry.
    """
    msg = str((error_body.get("error") or {}).get("message", "")).lower()
    return "permissions missing" in msg


def has_required_scopes(granted_scope: str) -> bool:
    """
    True if a space-separated granted-scope string covers every scope in
    SCOPES. A token minted before the playback-control scope was requested
    keeps its narrower scopes even across refreshes, which shows up as a 401
    "Permissions missing" on every control call — so we check up front and
    re-authorize instead of failing forever.
    """
    granted = set(granted_scope.split())
    return all(scope in granted for scope in SCOPES.split())


# ─── Callback server for the OAuth redirect ──────────────────────


class _CallbackHandler(BaseHTTPRequestHandler):
    """Catches Spotify's redirect to http://127.0.0.1:<port>/callback."""

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        parsed = urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        params = parse_qs(parsed.query)
        self.server.auth_code = params.get("code", [None])[0]
        self.server.auth_state = params.get("state", [None])[0]
        self.server.auth_error = params.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(_SUCCESS_HTML.encode("utf-8"))

    def log_message(self, *args) -> None:  # silence the default stderr logging
        pass


# ─── Spotify Web API client ──────────────────────────────────────


class SpotifyClient:
    """
    Handles PKCE auth, token persistence/refresh, and Web API calls.

    Reads (``get_playback``) work on any account; control methods require
    Premium. A confirmed "Premium required" 403 flips ``can_control`` off so
    the app stops hitting the control endpoints for the rest of the session.
    """

    def __init__(self, client_id: str, redirect_port: int = 8888) -> None:
        self._client_id = client_id
        self._port = redirect_port
        self._redirect_uri = f"http://127.0.0.1:{redirect_port}/callback"
        self._token: Optional[dict] = None
        self._token_lock = threading.Lock()
        self._last_is_playing = False
        self.can_control = True

    # ── Authorization ────────────────────────────────────────

    def ensure_authorized(self, interactive: bool = True) -> bool:
        """
        Make sure we hold a usable access token *with the scopes we need*,
        running the browser auth flow once if needed. Returns True on success.
        Blocking.

        A token stored before the playback-control scope was added keeps its
        old scopes across refreshes, so we re-authorize when the stored grant
        is missing a scope rather than let every control call 401.
        """
        if self._access_token() and self._has_required_scopes():
            return True
        if not interactive:
            return False
        if self._token is not None and not self._has_required_scopes():
            logger.warning(
                "Stored Spotify token predates the playback-control scope; "
                "re-authorizing so play/pause/next/seek work."
            )
        try:
            self._run_auth_flow()
        except Exception:
            logger.exception("Spotify authorization failed.")
            return False
        return self._token is not None

    def _has_required_scopes(self) -> bool:
        """Whether the current token was granted every scope in SCOPES."""
        return bool(self._token) and has_required_scopes(self._token.get("scope", ""))

    def _run_auth_flow(self) -> None:
        """Open the browser, capture the redirect code, exchange it for tokens."""
        verifier, challenge = make_pkce_pair()
        state = secrets.token_urlsafe(16)
        query = urlencode({
            "client_id": self._client_id,
            "response_type": "code",
            "redirect_uri": self._redirect_uri,
            "scope": SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "state": state,
        })
        code = self._capture_auth_code(f"{AUTH_URL}?{query}", state)

        resp = requests.post(TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._redirect_uri,
            "client_id": self._client_id,
            "code_verifier": verifier,
        }, timeout=15)
        resp.raise_for_status()
        self._store_token(resp.json())
        self.can_control = True  # a fresh grant may restore control (new scopes/plan)
        logger.info("Spotify authorized successfully.")

    def _capture_auth_code(self, auth_url: str, expected_state: str) -> str:
        """Run a one-shot local server that waits for the OAuth redirect."""
        server = HTTPServer(("127.0.0.1", self._port), _CallbackHandler)
        server.auth_code = server.auth_state = server.auth_error = None
        server.timeout = 1  # so handle_request returns and we can re-check the clock

        webbrowser.open(auth_url)
        logger.info("Opened browser for Spotify authorization — approve access there.")

        deadline = time.monotonic() + 180
        while server.auth_code is None and server.auth_error is None:
            if time.monotonic() > deadline:
                server.server_close()
                raise TimeoutError("Spotify authorization timed out (no redirect received).")
            server.handle_request()
        server.server_close()

        if server.auth_error:
            raise RuntimeError(f"Spotify authorization denied: {server.auth_error}")
        if expected_state and server.auth_state != expected_state:
            raise RuntimeError("Spotify authorization state mismatch (possible CSRF).")
        return server.auth_code

    # ── Token management ─────────────────────────────────────

    def _store_token(self, payload: dict, *, keep_refresh: Optional[str] = None) -> None:
        refresh = payload.get("refresh_token") or keep_refresh
        self._token = {
            "access_token": payload["access_token"],
            "refresh_token": refresh,
            "expires_at": time.time() + payload.get("expires_in", 3600) - _TOKEN_EXPIRY_MARGIN_S,
            "scope": payload.get("scope", ""),
        }
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(json.dumps(self._token))
        except Exception:
            logger.debug("Could not persist Spotify token to disk.", exc_info=True)

    def _load_token(self) -> None:
        try:
            if TOKEN_FILE.exists():
                self._token = json.loads(TOKEN_FILE.read_text())
        except Exception:
            logger.debug("Could not read stored Spotify token.", exc_info=True)
            self._token = None

    def _access_token(self) -> Optional[str]:
        """Return a valid access token, refreshing or loading from disk as needed."""
        with self._token_lock:
            if self._token is None:
                self._load_token()
            if self._token is None:
                return None
            if time.time() >= self._token["expires_at"]:
                self._refresh_locked()
            return self._token["access_token"] if self._token else None

    def _refresh_locked(self) -> None:
        """Refresh the access token. Caller must hold ``_token_lock``."""
        refresh_token = self._token.get("refresh_token")
        if not refresh_token:
            self._token = None
            return
        try:
            resp = requests.post(TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._client_id,
            }, timeout=15)
        except requests.RequestException:
            logger.debug("Spotify token refresh request failed (network).", exc_info=True)
            return  # keep the old token; a later call retries
        if resp.status_code != 200:
            logger.warning("Spotify token refresh rejected (%s) — re-auth needed.", resp.status_code)
            self._token = None
            return
        self._store_token(resp.json(), keep_refresh=refresh_token)

    def _headers(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    # ── Playback read ────────────────────────────────────────

    def get_playback(self) -> Optional[dict]:
        """
        Fetch the current playback state, or None when nothing is playing / no
        active device (HTTP 204) or on error.
        """
        token = self._access_token()
        if not token:
            return None
        try:
            resp = requests.get(f"{API_BASE}/me/player", headers=self._headers(token), timeout=10)
        except requests.RequestException:
            logger.debug("Spotify /me/player request failed (network).", exc_info=True)
            return None

        if resp.status_code == 401:  # token went stale between check and use
            self._force_refresh()
            token = self._access_token()
            if not token:
                return None
            try:
                resp = requests.get(f"{API_BASE}/me/player", headers=self._headers(token), timeout=10)
            except requests.RequestException:
                return None

        if resp.status_code == 204:
            return None
        if resp.status_code != 200:
            logger.debug("Spotify /me/player -> %s", resp.status_code)
            return None
        try:
            state = parse_playback(resp.json())
        except ValueError:
            return None
        if state is not None:
            self._last_is_playing = state["is_playing"]
        return state

    # ── Playback control (Premium) ───────────────────────────

    def play(self) -> bool:
        return self._control("PUT", "/me/player/play")

    def pause(self) -> bool:
        return self._control("PUT", "/me/player/pause")

    def next(self) -> bool:
        return self._control("POST", "/me/player/next")

    def previous(self) -> bool:
        return self._control("POST", "/me/player/previous")

    def seek(self, position_ms: int) -> bool:
        return self._control("PUT", "/me/player/seek", params={"position_ms": max(0, int(position_ms))})

    def play_pause(self) -> bool:
        """Toggle based on the last observed playback state."""
        if self._last_is_playing:
            if self.pause():
                self._last_is_playing = False
                return True
            return False
        if self.play():
            self._last_is_playing = True
            return True
        return False

    def _control(self, method: str, path: str, params: Optional[dict] = None) -> bool:
        # Once we've confirmed the account isn't Premium, stop hitting the API
        # on every button press — the controls have disabled themselves.
        if not self.can_control:
            return False
        token = self._access_token()
        if not token:
            return False
        try:
            resp = requests.request(method, f"{API_BASE}{path}",
                                    headers=self._headers(token), params=params, timeout=10)
        except requests.RequestException:
            logger.debug("Spotify control %s %s failed (network).", method, path, exc_info=True)
            return False

        if resp.status_code == 401:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            if is_missing_permissions(body):
                # Scope problem, not expiry: a refresh keeps the same scopes,
                # so stop trying until the user reconnects (tray → Connect
                # Spotify), which re-runs consent and grants the control scope.
                self.can_control = False
                logger.warning(
                    "Spotify playback control needs re-consent — reconnect via "
                    "the tray menu 'Connect Spotify'."
                )
                return False
            self._force_refresh()
            token = self._access_token()
            if not token:
                return False
            try:
                resp = requests.request(method, f"{API_BASE}{path}",
                                        headers=self._headers(token), params=params, timeout=10)
            except requests.RequestException:
                return False

        if resp.status_code == 403:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            if is_premium_required(body):
                self.can_control = False
                logger.warning("Spotify playback control disabled — account is not Premium.")
            else:
                # Transient/contextual 403 (e.g. "Restriction violated") — a
                # Premium account hits these too, so don't disable the controls.
                logger.debug("Spotify control %s %s -> 403: %s",
                             method, path, resp.text[:120])
            return False
        if resp.status_code not in (200, 202, 204):
            logger.debug("Spotify control %s %s -> %s: %s",
                         method, path, resp.status_code, resp.text[:120])
            return False
        return True

    def _force_refresh(self) -> None:
        with self._token_lock:
            if self._token:
                self._token["expires_at"] = 0  # mark stale
                self._refresh_locked()


# ─── Background poller ───────────────────────────────────────────


class SpotifyPoller:
    """
    Polls Spotify on a background thread and reports playback to the app.

    The network poll runs once per ``poll_interval_s``; between polls the
    position is interpolated and pushed every ``tick_interval_s`` so the lyric
    highlight stays smooth despite the slow poll rate.
    """

    def __init__(
        self,
        client: SpotifyClient,
        on_update: Callable[[dict], None],
        on_idle: Callable[[], None],
        poll_interval_s: float = 1.0,
        tick_interval_s: float = 0.15,
    ) -> None:
        self._client = client
        self._on_update = on_update
        self._on_idle = on_idle
        self._poll_interval_s = poll_interval_s
        self._tick_interval_s = tick_interval_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="spotify-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        if not self._client.ensure_authorized(interactive=True):
            logger.warning("Spotify not authorized — poller stopping.")
            return
        logger.info("Spotify poller started.")

        state: Optional[dict] = None
        base_pos_s = 0.0
        base_monotonic = time.monotonic()
        last_poll = 0.0

        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_poll >= self._poll_interval_s:
                last_poll = now
                fresh = self._client.get_playback()
                if fresh is None:
                    if state is not None:
                        state = None
                        self._on_idle()
                else:
                    state = fresh
                    base_pos_s = fresh["progress_ms"] / 1000.0
                    base_monotonic = time.monotonic()

            if state is not None:
                pos = interpolate_position(
                    base_pos_s,
                    time.monotonic() - base_monotonic,
                    state["is_playing"],
                    state["duration_ms"] / 1000.0,
                )
                self._on_update({
                    "currentTime": pos,
                    "duration": state["duration_ms"] / 1000.0,
                    "paused": not state["is_playing"],
                    "artist": state["artist"],
                    "title": state["title"],
                    "album": state["album"],
                    "hasMetadata": True,
                })

            self._stop.wait(self._tick_interval_s)

        logger.info("Spotify poller stopped.")
