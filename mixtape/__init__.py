"""
Mixtape music provider for Music Assistant.

Reads Spotify's public open.spotify.com catalog (track metadata, album track
lists, playlist contents, artist discographies) by calling the same GraphQL
queries the web interface issues from any browser session. Mixtape never
streams audio from Spotify — Spotify's audio stream is a Premium service and
is out of scope. For playback, each matched track is resolved on YouTube with
yt-dlp and streamed from there.

Pasted Spotify URLs or URIs in the search box short-circuit to a direct
lookup, so e.g. ``https://open.spotify.com/playlist/37i9…`` resolves that
playlist instead of a text search.

Audio quality is whatever YouTube hands to an anonymous visitor — in practice
an m4a (AAC) format at roughly 128 kbps VBR, which YouTube itself labels as
its "medium" tier. The higher tiers (m4a 256 kbps, opus 320 kbps) are gated
behind an authenticated Premium session and are not reachable from here. This
provider does not try to reach them: it uses the same formats any logged-out
browser session is served, which is why it is a legitimate consumer of the
anonymous web catalog rather than a workaround for YouTube's or Spotify's
subscription tiers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlparse

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

from .constants import (
    CONF_MARKET,
    CONF_PO_TOKEN_SERVER_URL,
    DEFAULT_PO_TOKEN_SERVER_URL,
)
from .helpers import (
    extract_stream_format,
    sp_album,
    sp_artist,
    sp_artist_albums,
    sp_charts,
    sp_playlist,
    sp_search_artists,
    sp_search_tracks,
    sp_similar_tracks,
    sp_track,
    stream_in_chunks,
    ytm_search_candidates,
)
from .matcher import pick_best
from .parsers import (
    parse_album,
    parse_artist,
    parse_playlist,
    parse_track,
)


# --- Transitional shim: shareable-URL bug fix for hosts that haven't picked
# up the upstream fix yet. Upstream's ``_search_shareable_url`` hardcodes a
# whitelist that only lets a provider whose own domain matches the URL's
# service resolve it, which locks Mixtape (and every other stand-in
# provider) out of pasted-URL search. The fork at
# github.com/jgruber/music-assistant-server@b239ba4 carries the real fix; on
# any MA core that already has it, this shim detects the presence of
# ``MusicProvider.claims_shareable_url`` and returns without touching
# anything. On pre-fix cores, it installs the same per-provider claim path.
def _install_shareable_url_shim() -> None:  # noqa: C901, PLR0915 - the shim is one indivisible piece: runtime-import gate, per-provider claim path, and controller monkey-patch share state and must stay together
    """
    Install the shareable-URL fix at runtime on MA cores that lack it.

    Detects the presence of :meth:`MusicProvider.claims_shareable_url` on the
    base class; if absent (pre-fix core), replaces the controller's
    :meth:`_search_shareable_url` with the per-provider claim path the fix
    introduces. All imports are deferred because we patch private MA
    internals that are only loaded when the provider runs.
    """
    from music_assistant.models.music_provider import (  # noqa: PLC0415 - deferred: MA core only importable at provider-load time
        MusicProvider,
    )

    if hasattr(MusicProvider, "claims_shareable_url"):
        return  # fork fix already present

    from music_assistant_models.errors import (  # noqa: PLC0415 - deferred
        InvalidProviderID as _InvalidID,
    )
    from music_assistant_models.errors import (  # noqa: PLC0415 - deferred
        InvalidProviderURI as _InvalidURI,
    )
    from music_assistant_models.errors import (  # noqa: PLC0415 - deferred
        MusicAssistantError as _MAError,
    )
    from music_assistant_models.media_items import (  # noqa: PLC0415 - deferred
        SearchResults as _SearchResults,
    )

    from music_assistant.constants import (  # noqa: PLC0415 - deferred
        PROVIDERS_WITH_SHAREABLE_URLS as _LEGACY_WHITELIST,
    )
    from music_assistant.controllers.music import controller as _c  # noqa: PLC0415 - deferred
    from music_assistant.helpers.uri import parse_uri as _parse_uri  # noqa: PLC0415 - deferred

    async def _base_claims(self: Any, url_or_uri: str) -> tuple[MediaType, str] | None:
        """Default claim: the legacy whitelist says this provider serves the URL."""
        if self.domain not in _LEGACY_WHITELIST:
            return None
        try:
            media_type, provider_domain, item_id = await _parse_uri(url_or_uri, validate_id=True)
        except _MAError:
            return None
        if provider_domain != self.domain:
            return None
        return media_type, item_id

    MusicProvider.claims_shareable_url = _base_claims  # type: ignore[attr-defined]

    async def _patched_search_shareable_url(  # noqa: C901, PLR0912 - dispatcher across claimants is clearer as one function than as a split
        self: Any,
        search_query: str,
        media_types: list[MediaType] | None = None,
        providers: list[str] | None = None,
    ) -> Any:
        """Drop-in replacement for the pre-fix controller method; see the fix PR."""
        if media_types is None:
            media_types = list(MediaType)
        requested = set(providers) if providers is not None else None
        seen: set[tuple[str, MediaType, str]] = set()
        claimants: list[tuple[Any, MediaType, str]] = []
        any_in_scope = False
        for provider in self.mass.providers:
            if not isinstance(provider, MusicProvider):
                continue
            if requested is not None and (
                provider.instance_id not in requested and provider.domain not in requested
            ):
                continue
            any_in_scope = True
            try:
                claim = await provider.claims_shareable_url(search_query)  # type: ignore[attr-defined]  # method installed above on pre-fix cores; on patched cores we returned early
            except _MAError as err:
                self.logger.warning(
                    "Provider %s could not evaluate %r: %s",
                    provider.instance_id,
                    search_query,
                    err,
                )
                continue
            if claim is None:
                continue
            key = (provider.domain, claim[0], claim[1])
            if key in seen:
                continue
            seen.add(key)
            claimants.append((provider, claim[0], claim[1]))

        if not claimants:
            try:
                await _parse_uri(search_query, validate_id=True)
            except _InvalidURI:
                return None
            except _InvalidID as err:
                self.logger.warning("%s", str(err))
                return _SearchResults()
            return _SearchResults() if any_in_scope else None

        buckets: dict[MediaType, list[Any]] = {
            MediaType.ARTIST: [],
            MediaType.ALBUM: [],
            MediaType.TRACK: [],
            MediaType.PLAYLIST: [],
            MediaType.AUDIOBOOK: [],
            MediaType.PODCAST: [],
            MediaType.RADIO: [],
        }
        for provider, media_type, item_id in claimants:
            if media_type not in media_types:
                continue
            bucket = buckets.get(media_type)
            if bucket is None:
                continue
            try:
                item = await self.get_item(
                    media_type=media_type,
                    item_id=item_id,
                    provider_instance_id_or_domain=provider.instance_id,
                )
            except _MAError as err:
                self.logger.warning(
                    "Provider %s could not resolve shareable URL %s: %s",
                    provider.instance_id,
                    search_query,
                    err,
                )
                continue
            bucket.append(item)
        return _SearchResults(
            artists=buckets[MediaType.ARTIST],
            albums=buckets[MediaType.ALBUM],
            tracks=buckets[MediaType.TRACK],
            playlists=buckets[MediaType.PLAYLIST],
            audiobooks=buckets[MediaType.AUDIOBOOK],
            podcasts=buckets[MediaType.PODCAST],
            radio=buckets[MediaType.RADIO],
        )

    _c.MusicController._search_shareable_url = _patched_search_shareable_url  # type: ignore[method-assign, assignment]  # noqa: SLF001 - monkey-patch of MA's own private method is the shim's whole job


_install_shareable_url_shim()


if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

_LOGGER = logging.getLogger(__name__)

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.SIMILAR_TRACKS,
}

# Spotify URL and URI shapes we handle in search(). Captures (kind, id).
# Spotify IDs are 22-char base62; anchor + length-bound so a URL inside a
# longer string can't match, and so an obviously malformed id is rejected
# before we issue any Spotify request.
_SPOTIFY_URL_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?"
    r"(track|album|playlist|artist)/([A-Za-z0-9]{22})(?:[/?#].*)?",
    re.IGNORECASE,
)
_SPOTIFY_URI_RE = re.compile(r"spotify:(track|album|playlist|artist):([A-Za-z0-9]{22})")

# Default TTL for a resolved YouTube stream URL when the "expire" query param is absent.
DEFAULT_STREAM_URL_EXPIRATION = 3600


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialise the Mixtape provider — no account or credentials required."""
    return MixtapeProvider(mass, manifest, config, SUPPORTED_FEATURES)


class MixtapeProvider(MusicProvider):
    """Reads Spotify's public web catalog; plays each track via YouTube and yt-dlp."""

    @property
    def is_streaming_provider(self) -> bool:
        """Mixtape plays each track fresh from YouTube; nothing is downloaded locally."""
        return True

    @property
    def market(self) -> str:
        """Configured two-letter ISO country code for Spotify catalog scoping."""
        return str(self.config.get_value(CONF_MARKET) or "US")

    @property
    def po_token_server_url(self) -> str:
        """Validated URL of the bgutil-ytdlp-pot-provider server, empty if unusable."""
        value = str(self.config.get_value(CONF_PO_TOKEN_SERVER_URL) or "").strip()
        if not value:
            return ""
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https"):
            self.logger.warning(
                "PO Token server URL has unsupported scheme %r; ignoring",
                parsed.scheme,
            )
            return ""
        if not parsed.netloc:
            self.logger.warning("PO Token server URL has no host; ignoring")
            return ""
        return value

    async def loaded_in_mass(self) -> None:
        """Initialise per-instance caches."""
        self._album_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        # Spotify-track-id → best-match YouTube video_id. Populated by
        # ``get_stream_details`` and consulted by ``get_audio_stream`` on
        # resume/seek, because ``StreamDetails.data`` is marked
        # ``serialize="omit"`` and does not survive serialization.
        self._video_id_for_spotify: dict[str, str] = {}

    async def _cached_sp_album(self, album_id: str) -> dict[str, Any]:
        """
        Cache sp_album responses for a short TTL.

        MA calls ``get_album`` and ``get_album_tracks`` back-to-back for the
        same album when opening an album page; without this cache we would
        hit Spotify's pagination endpoints twice for every open.
        """
        cache = getattr(self, "_album_cache", None)
        if cache is None:
            return await sp_album(album_id)
        now = asyncio.get_running_loop().time()
        if entry := cache.get(album_id):
            ts, data = entry
            if now - ts < 300:
                return cast("dict[str, Any]", data)
        data = await sp_album(album_id)
        cache[album_id] = (now, data)
        return data

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Expose the market and PO-token server URL settings in the UI."""
        return (
            ConfigEntry(
                key=CONF_MARKET,
                type=ConfigEntryType.STRING,
                default_value="US",
                required=True,
                description=(
                    "Two-letter ISO country code for Spotify catalog availability "
                    "(e.g. US, GB, DE). Spotify derives the market from the request's "
                    "IP by default; this is informational for the UI."
                ),
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_PO_TOKEN_SERVER_URL,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_PO_TOKEN_SERVER_URL,
                required=False,
                description=(
                    "URL of a bgutil-ytdlp-pot-provider server. The upstream "
                    'Music Assistant addons repo ships one as "YouTube Music '
                    'PO Token Generator"; install and start it, then leave '
                    "this at the default. Mixtape and Boombox can share the "
                    "same token server. Without a PO token server, YouTube "
                    "returns no playable formats and track playback fails."
                ),
            ),
        )

    # ---------------- search ----------------

    async def claims_shareable_url(self, url_or_uri: str) -> tuple[MediaType, str] | None:
        """
        Claim Spotify public URLs/URIs and resolve them via our ``get_item``.

        Mixtape renders Spotify's public web catalog (any ``open.spotify.com``
        URL or ``spotify:`` URI for a track, album, playlist, or artist), so
        pasting one into MA's search box should land on Mixtape even on an
        install with no official Spotify provider configured. See
        :meth:`~music_assistant.models.music_provider.MusicProvider.claims_shareable_url`
        for how MA composes the shareable-URL path across providers that
        claim the same URL.
        """
        text = (url_or_uri or "").strip()
        match = _SPOTIFY_URL_RE.search(text) or _SPOTIFY_URI_RE.search(text)
        if match is None:
            return None
        kind, item_id = match.group(1).lower(), match.group(2)
        media_type = {
            "track": MediaType.TRACK,
            "album": MediaType.ALBUM,
            "playlist": MediaType.PLAYLIST,
            "artist": MediaType.ARTIST,
        }.get(kind)
        if media_type is None:
            return None
        return media_type, item_id

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Text-search Spotify's public catalog; URLs/URIs are handled upstream."""
        results = SearchResults()

        # Pasted Spotify URLs/URIs are resolved by the controller's shareable-URL
        # path via :meth:`claims_shareable_url` before this text-search method is
        # called, so ``search_query`` reaching here is always a text query.

        # Anonymous spotapi only exposes track and artist text search; album/playlist
        # discovery via Spotify needs auth. Users paste album/playlist URLs instead.
        want_tracks = MediaType.TRACK in media_types
        want_artists = MediaType.ARTIST in media_types
        if not (want_tracks or want_artists):
            return results

        # Run both legs in parallel so a slow spotapi cold-start doesn't
        # push the combined search past MA's per-provider search timeout.
        track_task = (
            asyncio.create_task(sp_search_tracks(search_query, limit=limit))
            if want_tracks
            else None
        )
        artist_task = (
            asyncio.create_task(sp_search_artists(search_query, limit=limit))
            if want_artists
            else None
        )
        if track_task is not None:
            try:
                results.tracks = self._parse_many(parse_track, await track_task)
            except Exception as err:  # noqa: BLE001
                self.logger.debug("Spotify track search failed: %s", err)
        if artist_task is not None:
            try:
                results.artists = self._parse_many(parse_artist, await artist_task)
            except Exception as err:  # noqa: BLE001
                self.logger.debug("Spotify artist search failed: %s", err)
        return results

    def _parse_many(
        self,
        parser: Callable[[str, str, dict[str, Any]], Any],
        items: Iterable[dict[str, Any]],
    ) -> list[Any]:
        """Parse each raw Spotify item with ``parser``, dropping unparsable ones."""
        out: list[Any] = []
        for item in items:
            try:
                out.append(parser(self.instance_id, self.domain, item))
            except ValueError as err:
                self.logger.debug("Skipping unparsable Spotify item: %s", err)
        return out

    # ---------------- item lookups ----------------

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Return a single Spotify artist by id."""
        raw = await sp_artist(prov_artist_id)
        return parse_artist(self.instance_id, self.domain, raw)

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Return the artist's albums from Spotify's public artist page."""
        raw = await sp_artist_albums(prov_artist_id)
        return self._parse_many(parse_album, raw)

    async def get_album(self, prov_album_id: str) -> Album:
        """Return a single Spotify album by id, short-TTL cached per-instance."""
        raw = await self._cached_sp_album(prov_album_id)
        return parse_album(self.instance_id, self.domain, raw)

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Return the album's tracks in their Spotify listing order."""
        raw = await self._cached_sp_album(prov_album_id)
        tracks: list[Track] = []
        for i, t in enumerate(raw.get("tracks") or [], start=1):
            try:
                parsed = parse_track(self.instance_id, self.domain, t)
                if not parsed.track_number:
                    parsed.track_number = i
                tracks.append(parsed)
            except ValueError:
                continue
        return tracks

    async def get_track(self, prov_track_id: str) -> Track:
        """Return a single Spotify track by id."""
        raw = await sp_track(prov_track_id)
        if not raw.get("id"):
            raise MediaNotFoundError(f"Spotify track {prov_track_id} not found")
        return parse_track(self.instance_id, self.domain, raw)

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """
        Return Spotify's "radio" tracks seeded from a given track.

        Spotify builds a short dynamically-generated playlist from any single
        track; we fetch that playlist and hand its tracks to MA. Each track
        resolves to a real YouTube stream only when MA calls
        :meth:`get_stream_details`, so recommending a track costs no yt-dlp
        work until the user actually plays it.
        """
        try:
            raw_tracks = await sp_similar_tracks(prov_track_id, limit=limit)
        except Exception as err:  # noqa: BLE001
            self.logger.debug("Spotify radio lookup failed for %s: %s", prov_track_id, err)
            return []
        out: list[Track] = []
        for raw in raw_tracks:
            try:
                out.append(parse_track(self.instance_id, self.domain, raw))
            except ValueError as err:
                self.logger.debug("Skipping similar track %s: %s", raw.get("id"), err)
        return out

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return a single Spotify playlist by id, header only."""
        raw = await sp_playlist(prov_playlist_id)
        return parse_playlist(self.instance_id, self.domain, raw)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return the playlist's tracks; no pagination (Spotify's public endpoint returns all)."""
        if page > 0:
            return []
        raw = await sp_playlist(prov_playlist_id)
        out: list[Track] = []
        for pos, item in enumerate(raw.get("tracks") or [], start=1):
            try:
                parsed = parse_track(self.instance_id, self.domain, item)
                parsed.position = pos
                out.append(parsed)
            except ValueError as err:
                self.logger.debug("Skipping playlist track at pos %d: %s", pos, err)
        return out

    # ---------------- streaming ----------------

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Resolve a YouTube stream for a Spotify track id.

        Flow:
          1. Fetch the Spotify track metadata (name, artists).
          2. Search YouTube Music for candidates with ``<primary_artist> <track_name>``.
          3. Score candidates with an additive heuristic (see :mod:`.matcher`)
             and pick the top.
          4. Resolve the chosen video_id via :func:`.helpers.extract_stream_format`.
        """
        video_id = await self._resolve_video_id(item_id)
        fmt = await extract_stream_format(
            video_id,
            po_token_server_url=self.po_token_server_url or None,
        )
        url = fmt["url"]
        expiration = DEFAULT_STREAM_URL_EXPIRATION
        if (parsed_q := parse_qs(urlparse(url).query)) and (
            expire_ts := parsed_q.get("expire", [None])[0]
        ):
            with contextlib.suppress(ValueError):
                expiration = max(60, int(expire_ts) - int(time.time()))

        audio_format = AudioFormat(
            content_type=ContentType.try_parse(fmt.get("audio_ext") or "unknown"),
        )
        if (ch := fmt.get("audio_channels")) and str(ch).isdigit():
            audio_format.channels = int(ch)
        if asr := fmt.get("asr"):
            audio_format.sample_rate = int(asr)

        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=audio_format,
            media_type=MediaType.TRACK,
            stream_type=StreamType.CUSTOM,
            # Byte-seeking into YouTube's m4a is unsafe: the mdat atom has no
            # self-synchronising headers, so a Range request past the moov
            # atom lands FFmpeg mid-container and it misreads the payload as
            # an mpeg4 video stream. Tell MA we can't do the seek ourselves;
            # it still exposes the seek UI (``allow_seek``) and applies the
            # time offset via ``ffmpeg -ss`` against the full-from-byte-0
            # stream we serve, which IS container-aware.
            can_seek=False,
            allow_seek=True,
            expiration=expiration,
            is_realtime=True,
            # Hand the resolved fmt and the YouTube video_id to
            # ``get_audio_stream`` on the first play so it can skip an extra
            # yt-dlp extract. StreamDetails.data is ``serialize="omit"``, so
            # it won't survive a pause/resume that rehydrates streamdetails;
            # get_audio_stream falls back to its own resolution path then.
            data={
                "video_id": video_id,
                "fmt": fmt,
                "abr_kbps": float(fmt.get("abr") or 0),
            },
        )

    async def _resolve_video_id(self, spotify_track_id: str) -> str:
        """
        Return the best-match YouTube video id for a Spotify track.

        Caches per-instance so a resume that rehydrates ``StreamDetails`` and
        drops ``data`` doesn't pay for Spotify metadata + YouTube Music search
        again. The underlying yt-dlp extraction still runs fresh each call,
        which keeps playable URLs ahead of their short expiration.
        """
        if cached := self._video_id_for_spotify.get(spotify_track_id):
            return cached
        sp_track_obj = await sp_track(spotify_track_id)
        if not sp_track_obj.get("id"):
            raise MediaNotFoundError(f"Spotify track {spotify_track_id} not found")
        candidates = await ytm_search_candidates(sp_track_obj, limit=10)
        if not candidates:
            raise MediaNotFoundError(
                f"No YouTube match for Spotify track {spotify_track_id} "
                f"('{sp_track_obj.get('name')}')"
            )
        best = pick_best(sp_track_obj, candidates)
        if not best:
            raise MediaNotFoundError(
                f"Could not rank a best YouTube match for Spotify track {spotify_track_id}"
            )
        self.logger.debug(
            "Mixtape match: spotify=%s(%s) -> yt=%s(%s)",
            sp_track_obj.get("name"),
            spotify_track_id,
            best.title,
            best.video_id,
        )
        self._video_id_for_spotify[spotify_track_id] = best.video_id
        return best.video_id

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Yield audio bytes for a track with bounded-Range chunking + retry.

        Prefers the pre-resolved ``fmt`` + ``video_id`` the first play of a
        track hands over in ``streamdetails.data``. On a pause/resume that
        drops ``data`` (``StreamDetails.data`` is ``serialize="omit"``), or
        on a seek beyond what the current URL can serve, re-resolves the
        video_id from the cache and extracts a fresh format. See
        :func:`.helpers.stream_in_chunks` for the chunking/retry contract.
        """
        data = streamdetails.data or {}
        fmt = data.get("fmt") if isinstance(data.get("fmt"), dict) else None
        video_id = data.get("video_id") or None
        if not video_id:
            video_id = await self._resolve_video_id(streamdetails.item_id)
        if fmt is None:
            fmt = await extract_stream_format(
                video_id,
                po_token_server_url=self.po_token_server_url or None,
            )
        start_byte = 0
        if seek_position > 0:
            abr_kbps = float(data.get("abr_kbps") or fmt.get("abr") or 0)
            if abr_kbps > 0:
                start_byte = int(seek_position * abr_kbps * 125)
        async for chunk in stream_in_chunks(
            self.mass.http_session,
            str(video_id),
            fmt,
            po_token_server_url=self.po_token_server_url or None,
            start_byte=start_byte,
            logger=self.logger,
        ):
            yield chunk

    # ---------------- browse ----------------

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Expose Spotify's public editorial charts as browsable playlists.

        Spotify's anonymous web catalog has almost no browse surface — only a
        small fixed set of chart playlists (Top 50 Global/USA, Today's Top
        Hits, ...) are reachable without login. They land at the browse root;
        everything beyond that relies on search or a pasted Spotify URL.

        The returned Playlist objects carry only their id + name; MA fetches
        the track list via ``get_playlist_tracks`` when the user clicks in,
        which keeps the browse response cheap.
        """
        try:
            charts = await sp_charts()
        except Exception as err:  # noqa: BLE001
            self.logger.debug("Failed to fetch Spotify charts: %s", err)
            return []
        return [
            Playlist(
                item_id=chart["id"],
                provider=self.instance_id,
                name=chart["name"],
                provider_mappings={
                    ProviderMapping(
                        item_id=chart["id"],
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                    )
                },
                is_editable=False,
            )
            for chart in charts
        ]
