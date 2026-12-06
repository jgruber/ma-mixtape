"""Constants for the spotube (Spotify-catalog, YouTube-playback) provider."""

from __future__ import annotations

CONF_MARKET = "market"

# Spotify's track preview URL is 30s; we don't use it for playback (we go through
# YouTube) but keep the constant for the parsers.
SPOTIFY_URL = "https://open.spotify.com"

# YouTube watch URL base, used by the vendored extract_stream_format.
YT_DOMAIN = "https://www.youtube.com"

# yt-dlp format selectors keyed by the audio-quality config value. Kept in sync
# with the Boombox copy so both providers extract the same format for a given
# quality setting; see boombox/ytmusic_anon/constants.py.
QUALITY_FORMAT_SELECTORS = {
    "best": "m4a/bestaudio",
    "medium": "bestaudio[abr<=128]/m4a",
    "low": "worstaudio[abr>=48]/worstaudio",
}
