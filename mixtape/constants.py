"""Constants for the Mixtape (Spotify catalog, YouTube playback) provider."""

from __future__ import annotations

CONF_MARKET = "market"

# Base URL for Spotify's public catalog pages. Used by the parsers when
# building provider-mapping URLs for the Music Assistant UI.
SPOTIFY_URL = "https://open.spotify.com"

# YouTube watch URL base, used by extract_stream_format when building the
# input URL it hands to yt-dlp.
YT_DOMAIN = "https://www.youtube.com"

# yt-dlp format selectors keyed by the audio-quality config value. "best"
# asks for the highest-quality audio-only format the extraction returns;
# "medium" and "low" let users cap bandwidth without needing to think in
# yt-dlp format selectors directly.
QUALITY_FORMAT_SELECTORS = {
    "best": "m4a/bestaudio",
    "medium": "bestaudio[abr<=128]/m4a",
    "low": "worstaudio[abr>=48]/worstaudio",
}
