"""Constants for the Mixtape (Spotify catalog, YouTube playback) provider."""

from __future__ import annotations

CONF_MARKET = "market"
CONF_PO_TOKEN_SERVER_URL = "po_token_server_url"  # noqa: S105 - config key name, not a credential
# Kill switch for the daily yt-dlp auto-upgrade task: disable in case a bad
# yt-dlp release ever bricks extraction and you need the running pin to stick.
CONF_YTDLP_AUTO_UPDATE = "ytdlp_auto_update"

# bgutil-ytdlp-pot-provider's addon (ytm_po_token_generator) runs with
# host_network, so it is reachable from this add-on's container at
# localhost:4416. Expose as the default; an empty value disables the PO
# path and stream extraction will fail on current YouTube clients.
DEFAULT_PO_TOKEN_SERVER_URL = "http://127.0.0.1:4416"  # noqa: S105 - URL default, not a credential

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
