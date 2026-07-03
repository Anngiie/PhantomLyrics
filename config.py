"""
Phantom Lyrics - Configuration
================================
Loads and saves user settings from ~/.phantom_lyrics/config.json.

All user-tweakable values (font, opacity, layout, timeouts) live here
instead of being hardcoded constants scattered across modules. The overlay
and other components read from the Config dataclass at init time.
"""

import json
import logging
import os
import sys
from dataclasses import dataclass, asdict, fields
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".phantom_lyrics"
CONFIG_FILE = CONFIG_DIR / "config.json"


@dataclass
class Config:
    """User-tweakable settings. Defaults match the original hardcoded values."""

    # ── Overlay layout ──
    overlay_width: int = 600
    max_visible_lines: int = 7
    line_spacing_px: int = 6
    title_gap_px: int = 12
    side_padding_px: int = 20
    bottom_padding_px: int = 40

    # ── Font ──
    font_family: str = "Segoe UI"
    font_size: int = 14

    # ── Opacity (0-255) ──
    active_line_alpha: int = 220
    inactive_line_alpha: int = 110
    song_info_alpha: int = 80

    # ── Text outline ──
    outline_width_px: float = 3.0

    # ── Auto-hide ──
    auto_hide_timeout_s: float = 10.0

    # ── WebSocket ──
    ws_host: str = "localhost"
    ws_port: int = 8765

    # ── Spotify (client_id comes from .env / env var, see load_config) ──
    spotify_client_id: str = ""
    spotify_redirect_port: int = 8888
    spotify_poll_interval_s: float = 1.0

    def save(self) -> None:
        """Write the current config to disk."""
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(json.dumps(asdict(self), indent=2))
        except Exception:
            logger.debug("Could not save config to disk.", exc_info=True)


def _find_env_file() -> Optional[Path]:
    """
    Locate a .env file holding the optional Spotify Client ID override.

    Checks next to a PyInstaller executable first (so a packaged build reads
    the .env sitting beside the .exe, not one buried in the unpacked bundle),
    then the source directory, then the current working directory.
    """
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / ".env")
    candidates.append(Path(__file__).resolve().parent / ".env")
    candidates.append(Path.cwd() / ".env")
    for path in candidates:
        if path.exists():
            return path
    return None


def _load_spotify_client_id() -> str:
    """
    Read a Spotify Client ID *override* from the environment or a .env file.

    Returns "" when neither is set, in which case the value stored in
    config.json (entered via the Settings dialog) is used instead. The Client
    ID is not a secret — PKCE embeds it in the client — so env/.env is just a
    dev-friendly override, not secret storage.
    """
    from_env = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    if from_env:
        return from_env
    try:
        env_file = _find_env_file()
        if env_file:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key.strip().lower() == "spotify_client_id":
                    return value.strip().strip('"').strip("'")
    except Exception:
        logger.debug("Could not read Spotify Client ID from .env.", exc_info=True)
    return ""


def load_config() -> Config:
    """
    Load config from disk, falling back to defaults for any missing or
    invalid fields. Returns a Config instance.
    """
    config = Config()
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text())
            valid_keys = {f.name for f in fields(Config)}
            for key, value in data.items():
                if key in valid_keys:
                    setattr(config, key, value)
            logger.info(f"Loaded config from {CONFIG_FILE}")
    except Exception:
        logger.debug("Could not load config from disk.", exc_info=True)

    # An env var / .env Client ID overrides whatever config.json holds.
    override = _load_spotify_client_id()
    if override:
        config.spotify_client_id = override
    return config
