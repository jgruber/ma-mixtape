"""
Async wrappers around spotapi + ytmusicapi for the Mixtape provider.

spotapi (https://pypi.org/project/spotapi/, 2.x) calls the same GraphQL
queries that Spotify's open.spotify.com web interface issues from any
browser session — public URLs that a logged-out visitor can reach without
an OAuth client_id or user login. Its public surface is `spotapi.Public`
for direct lookups and searches, and `spotapi.Artist` for artist
discographies.

Because spotapi returns typed dataclasses (Track, AlbumDetails,
PlaylistDetails, ...) rather than the flat dict shape the parsers expect,
each wrapper here normalises the response into a Web-API-shaped dict.
Keeping the normalisers in one place means `parsers.py` is agnostic of
the data source.

spotapi 2.x is natively async — search and list methods return
``AsyncGenerator[Sequence[T], None]`` and detail getters are coroutines,
so no ``asyncio.to_thread`` bridge is needed.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import urllib.parse
from collections.abc import AsyncGenerator, Callable
from typing import Any, cast

import aiohttp
import spotapi
import ytmusicapi

from .constants import QUALITY_FORMAT_SELECTORS, SPOTIFY_URL, YT_DOMAIN
from .matcher import Candidate

_LOGGER = logging.getLogger(__name__)


# ---------------- normalisation helpers (spotapi 2.x -> Web-API dict shape) ----------------


def _id_from_uri(uri: str | None) -> str:
    """``spotify:album:ABC123`` -> ``ABC123``; empty string on anything else."""
    return uri.rsplit(":", 1)[-1] if uri and ":" in uri else ""


def _norm_image_sources(sources: Any) -> list[dict[str, Any]]:
    """
    Spotapi's `Sources` list (url/height/width) -> flat dicts, biggest first.

    Width and height may be ``None`` on some surfaces (playlist header images);
    fall back to 0 so sort is stable.
    """
    out: list[dict[str, Any]] = []
    for s in sources or []:
        url = getattr(s, "url", None)
        if not url:
            continue
        out.append(
            {
                "url": url,
                "width": getattr(s, "width", None) or 0,
                "height": getattr(s, "height", None) or 0,
            }
        )
    return out


def _norm_artist_items(items: Any) -> list[dict[str, Any]]:
    """
    `Artists.items` / `FirstArtistGroup.items` -> ``[{id, name}, ...]``.

    Search `Track.artists.items[i]` is an ``ArtistItem`` with only ``uri`` +
    ``profile`` (no ``id``); detail `TrackDetails.first_artist.items[i]` is a
    ``FirstArtistItem`` with ``id``. getattr falls back through both.
    """
    out: list[dict[str, Any]] = []
    for a in items or []:
        aid = getattr(a, "id", None) or _id_from_uri(getattr(a, "uri", None))
        profile = getattr(a, "profile", None)
        name = getattr(profile, "name", None) if profile else None
        if not aid:
            continue
        out.append({"id": aid, "name": name or ""})
    return out


def _norm_album_of_track(album: Any) -> dict[str, Any] | None:
    """Collapse `AlbumOfTrack` / `PlaylistTrackAlbum` into the parser's album dict."""
    if album is None:
        return None
    aid = getattr(album, "id", None) or _id_from_uri(getattr(album, "uri", None))
    cover = getattr(album, "cover_art", None)
    sources = getattr(cover, "sources", None) if cover is not None else None
    return {
        "id": aid,
        "name": getattr(album, "name", "") or "",
        "images": _norm_image_sources(sources),
    }


def _norm_track_from_search(t: Any) -> dict[str, Any]:
    """Normalise a `Track` (from `search_tracks`) to Web-API shape."""
    duration = getattr(t, "duration", None)
    content_rating = getattr(t, "content_rating", None)
    playability = getattr(t, "playability", None)
    artists = getattr(t, "artists", None)
    tid = getattr(t, "id", None) or _id_from_uri(getattr(t, "uri", None))
    return {
        "id": tid,
        "name": getattr(t, "name", "") or "",
        "duration_ms": getattr(duration, "total_milliseconds", None) if duration else None,
        "disc_number": 1,
        "track_number": 0,
        "is_playable": getattr(playability, "playable", True) if playability else True,
        "explicit": getattr(content_rating, "label", None) == "EXPLICIT",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/track/{tid}"} if tid else {},
        "artists": _norm_artist_items(getattr(artists, "items", None) if artists else None),
        "album": _norm_album_of_track(getattr(t, "album_of_track", None)),
    }


def _norm_track_from_details(t: Any) -> dict[str, Any]:
    """Normalise a `TrackDetails` (from `get_track`) to Web-API shape."""
    first = getattr(t, "first_artist", None)
    other = getattr(t, "other_artists", None)
    artist_items: list[Any] = []
    if first is not None:
        artist_items.extend(getattr(first, "items", None) or [])
    if other is not None:
        artist_items.extend(getattr(other, "items", None) or [])
    duration = getattr(t, "duration", None)
    content_rating = getattr(t, "content_rating", None)
    playability = getattr(t, "playability", None)
    tid = getattr(t, "id", None) or _id_from_uri(getattr(t, "uri", None))
    return {
        "id": tid,
        "name": getattr(t, "name", "") or "",
        "duration_ms": getattr(duration, "total_milliseconds", None) if duration else None,
        "disc_number": 1,  # TrackDetails has no disc_number; parsers.py defaults to 1
        "track_number": getattr(t, "track_number", 0) or 0,
        "is_playable": getattr(playability, "playable", True) if playability else True,
        "explicit": getattr(content_rating, "label", None) == "EXPLICIT",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/track/{tid}"} if tid else {},
        "artists": _norm_artist_items(artist_items),
        "album": _norm_album_of_track(getattr(t, "album_of_track", None)),
    }


def _norm_track_from_album_track(t: Any, album_dict: dict[str, Any] | None) -> dict[str, Any]:
    """
    Normalise an `AlbumTrack` (from `get_album_tracks`) to Web-API shape.

    ``AlbumTrack`` carries disc + track number but no inline album; the caller
    threads through the album dict from `get_album` so each track knows which
    album it belongs to.
    """
    duration = getattr(t, "duration", None)
    content_rating = getattr(t, "content_rating", None)
    playability = getattr(t, "playability", None)
    artists = getattr(t, "artists", None)
    tid = _id_from_uri(getattr(t, "uri", None))
    return {
        "id": tid,
        "name": getattr(t, "name", "") or "",
        "duration_ms": getattr(duration, "total_milliseconds", None) if duration else None,
        "disc_number": getattr(t, "disc_number", 1) or 1,
        "track_number": getattr(t, "track_number", 0) or 0,
        "is_playable": getattr(playability, "playable", True) if playability else True,
        "explicit": getattr(content_rating, "label", None) == "EXPLICIT",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/track/{tid}"} if tid else {},
        "artists": _norm_artist_items(getattr(artists, "items", None) if artists else None),
        "album": album_dict,
    }


def _norm_track_from_playlist_track(t: Any) -> dict[str, Any]:
    """Normalise a `PlaylistTrack` (from `get_playlist_tracks`) to Web-API shape."""
    duration = getattr(t, "track_duration", None)
    content_rating = getattr(t, "content_rating", None)
    playability = getattr(t, "playability", None)
    artists = getattr(t, "artists", None)
    tid = _id_from_uri(getattr(t, "uri", None))
    return {
        "id": tid,
        "name": getattr(t, "name", "") or "",
        "duration_ms": getattr(duration, "total_milliseconds", None) if duration else None,
        "disc_number": 1,
        "track_number": 0,
        "is_playable": getattr(playability, "playable", True) if playability else True,
        "explicit": getattr(content_rating, "label", None) == "EXPLICIT",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/track/{tid}"} if tid else {},
        "artists": _norm_artist_items(getattr(artists, "items", None) if artists else None),
        "album": _norm_album_of_track(getattr(t, "album_of_track", None)),
    }


def _release_date_from_date(date_obj: Any) -> str:
    """Flatten `ReleaseDate` / `ArtistReleaseDate` to ``YYYY-MM-DD`` or empty string."""
    if date_obj is None:
        return ""
    iso = getattr(date_obj, "iso_string", None)
    if iso:
        return str(iso)[:10]
    year = getattr(date_obj, "year", None)
    if not year:
        return ""
    month = getattr(date_obj, "month", None) or 1
    day = getattr(date_obj, "day", None) or 1
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _norm_album_from_details(a: Any) -> dict[str, Any]:
    """Normalise an `AlbumDetails` (from `get_album`) to Web-API shape."""
    artists = getattr(a, "artists", None)
    cover = getattr(a, "cover_art", None)
    sources = getattr(cover, "sources", None) if cover is not None else None
    tracks_v2 = getattr(a, "tracks_v2", None)
    total_tracks = getattr(tracks_v2, "total_count", None) if tracks_v2 is not None else None
    aid = _id_from_uri(getattr(a, "uri", None))
    return {
        "id": aid,
        "name": getattr(a, "name", "") or "",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/album/{aid}"} if aid else {},
        "images": _norm_image_sources(sources),
        "artists": _norm_artist_items(getattr(artists, "items", None) if artists else None),
        "release_date": _release_date_from_date(getattr(a, "date", None)),
        "album_type": (getattr(a, "type", None) or "album").lower(),
        "total_tracks": total_tracks,
        "label": getattr(a, "label", None),
    }


def _norm_album_from_release(r: Any) -> dict[str, Any]:
    """Normalise an `ArtistRelease` (from `get_artist_releases`) to Web-API shape."""
    cover = getattr(r, "cover_art", None)
    sources = getattr(cover, "sources", None) if cover is not None else None
    aid = getattr(r, "id", None) or _id_from_uri(getattr(r, "uri", None))
    return {
        "id": aid,
        "name": getattr(r, "name", "") or "",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/album/{aid}"} if aid else {},
        "images": _norm_image_sources(sources),
        "artists": [],
        "release_date": _release_date_from_date(getattr(r, "date", None)),
        "album_type": (getattr(r, "type", None) or "album").lower(),
        "label": getattr(r, "label", None),
    }


def _norm_artist_from_search(a: Any) -> dict[str, Any]:
    """Normalise an `Artist` (from `search_artists`) to Web-API shape."""
    profile = getattr(a, "profile", None)
    visuals = getattr(a, "visuals", None)
    avatar = getattr(visuals, "avatar_image", None) if visuals is not None else None
    sources = getattr(avatar, "sources", None) if avatar is not None else None
    aid = _id_from_uri(getattr(a, "uri", None))
    return {
        "id": aid,
        "name": (getattr(profile, "name", None) if profile is not None else "") or "",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/artist/{aid}"} if aid else {},
        "images": _norm_image_sources(sources),
        "genres": [],
    }


def _norm_artist_from_details(a: Any) -> dict[str, Any]:
    """Normalise an `ArtistDetails` (from `get_artist`) to Web-API shape."""
    profile = getattr(a, "profile", None)
    visuals = getattr(a, "visuals", None)
    avatar = getattr(visuals, "avatar_image", None) if visuals is not None else None
    sources = getattr(avatar, "sources", None) if avatar is not None else None
    aid = getattr(a, "id", None) or _id_from_uri(getattr(a, "uri", None))
    return {
        "id": aid,
        "name": (getattr(profile, "name", None) if profile is not None else "") or "",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/artist/{aid}"} if aid else {},
        "images": _norm_image_sources(sources),
        "genres": [],
    }


def _norm_playlist_from_details(p: Any, tracks: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Normalise a `PlaylistDetails` (from `get_playlist`) to Web-API shape.

    Playlist images live at ``images.items[i].sources`` — one ``ImageItem`` per
    extracted colour/crop. Take the first one's source list; biggest ends up
    first in ``_norm_image_sources``.
    """
    images = getattr(p, "images", None)
    image_items = getattr(images, "items", None) if images is not None else None
    image_sources: Any = None
    for item in image_items or ():
        srcs = getattr(item, "sources", None)
        if srcs:
            image_sources = srcs
            break
    owner_v2 = getattr(p, "owner_v2", None)
    owner_data = getattr(owner_v2, "data", None) if owner_v2 is not None else None
    owner_name = getattr(owner_data, "name", None) if owner_data is not None else ""
    owner_uri = getattr(owner_data, "uri", None) if owner_data is not None else ""
    pid = _id_from_uri(getattr(p, "uri", None))
    return {
        "id": pid,
        "name": getattr(p, "name", "") or "",
        "description": getattr(p, "description", "") or "",
        "external_urls": {"spotify": f"{SPOTIFY_URL}/playlist/{pid}"} if pid else {},
        "images": _norm_image_sources(image_sources),
        "owner": {
            "display_name": owner_name or "",
            "id": _id_from_uri(owner_uri) if owner_uri else "",
        },
        "tracks": tracks,
    }


# ---------------- Spotify (via spotapi 2.x) async wrappers ----------------


async def sp_search_tracks(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Paginated track search; returns up to ``limit`` normalised track dicts."""
    out: list[dict[str, Any]] = []
    async for page in spotapi.Public.search_tracks(query, limit=max(limit, 10)):
        for t in page:
            if len(out) >= limit:
                return out
            normalised = _norm_track_from_search(t)
            if normalised.get("id"):
                out.append(normalised)
        if len(out) >= limit:
            break
    return out


async def sp_search_artists(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Paginated artist search; returns up to ``limit`` normalised artist dicts."""
    out: list[dict[str, Any]] = []
    async for page in spotapi.Public.search_artists(query, limit=max(limit, 10)):
        for a in page:
            if len(out) >= limit:
                return out
            normalised = _norm_artist_from_search(a)
            if normalised.get("id"):
                out.append(normalised)
        if len(out) >= limit:
            break
    return out


async def sp_track(track_id: str) -> dict[str, Any]:
    """Fetch one track's details."""
    details = await spotapi.Public.get_track(f"spotify:track:{track_id}")
    return _norm_track_from_details(details)


async def sp_album(album_id: str) -> dict[str, Any]:
    """Fetch one album + its full track list."""
    uri = f"spotify:album:{album_id}"
    details = await spotapi.Public.get_album(uri)
    album_dict = _norm_album_from_details(details)
    album_ref = {
        "id": album_dict["id"],
        "name": album_dict["name"],
        "images": album_dict["images"],
    }
    tracks: list[dict[str, Any]] = []
    async for page in spotapi.Public.get_album_tracks(uri):
        for t in page:
            normalised = _norm_track_from_album_track(t, album_ref)
            if normalised.get("id"):
                tracks.append(normalised)
    album_dict["tracks"] = tracks
    return album_dict


async def sp_playlist(playlist_id: str) -> dict[str, Any]:
    """Fetch one playlist + its full track list."""
    uri = f"spotify:playlist:{playlist_id}"
    details = await spotapi.Public.get_playlist(uri)
    tracks: list[dict[str, Any]] = []
    async for page in spotapi.Public.get_playlist_tracks(uri):
        for t in page:
            normalised = _norm_track_from_playlist_track(t)
            if normalised.get("id"):
                tracks.append(normalised)
    return _norm_playlist_from_details(details, tracks)


async def sp_artist(artist_id: str) -> dict[str, Any]:
    """Fetch one artist's profile."""
    details = await spotapi.Public.get_artist(f"spotify:artist:{artist_id}")
    return _norm_artist_from_details(details)


async def sp_similar_tracks(track_id: str, limit: int = 25) -> list[dict[str, Any]]:
    """
    Return tracks similar to the given Spotify track.

    Spotify exposes a per-track "radio" in its anonymous web catalog: a
    dynamically generated playlist seeded from one track. We ask for that
    playlist and return its track list, filtering out the seed so callers
    don't get the same track they handed in.
    """
    seed_uri = f"spotify:track:{track_id}"
    radio = await spotapi.Public.get_radio(seed_uri)
    if not radio:
        return []
    playlist_id = getattr(radio, "id", None)
    if not playlist_id or getattr(radio, "kind", None) != "playlist":
        return []
    playlist_uri = f"spotify:playlist:{playlist_id}"
    tracks: list[dict[str, Any]] = []
    async for page in spotapi.Public.get_playlist_tracks(playlist_uri):
        for t in page:
            normalised = _norm_track_from_playlist_track(t)
            tid = normalised.get("id")
            if not tid or tid == track_id:
                continue
            tracks.append(normalised)
            if len(tracks) >= limit:
                return tracks
    return tracks


async def sp_charts() -> list[dict[str, str]]:
    """
    Return Spotify's public editorial charts as ``[{id, name}, ...]``.

    The anonymous web catalog exposes a small fixed set of chart playlists
    (Top 50 Global/USA, Today's Top Hits, ...) and nothing else by way of
    curated browse. ``list_charts`` is synchronous in spotapi 2.x, so we
    hop it onto a worker thread to keep the event loop responsive.
    """

    def _run() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for c in spotapi.Public.list_charts():
            playlist_id = getattr(c, "playlist_id", None)
            name = getattr(c, "name", None) or getattr(c, "key", None) or ""
            if playlist_id and name:
                out.append({"id": playlist_id, "name": name})
        return out

    return await asyncio.to_thread(_run)


async def sp_artist_albums(artist_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """Fetch an artist's album releases. ``get_artist_releases`` paginates."""
    uri = f"spotify:artist:{artist_id}"
    out: list[dict[str, Any]] = []
    async for page in spotapi.Public.get_artist_releases(uri, kind="albums"):
        for r in page:
            if len(out) >= limit:
                return out
            normalised = _norm_album_from_release(r)
            if normalised.get("id"):
                out.append(normalised)
        if len(out) >= limit:
            break
    return out


# ---------------- YouTube Music search (unchanged from the v1 code path) ----------------


_PAREN_RE = re.compile(r"[\(\[].*?[\)\]]")


def _normalise_track_name(name: str) -> str:
    return _PAREN_RE.sub(" ", name).strip()


async def ytm_search_candidates(spotify_track: dict[str, Any], limit: int = 10) -> list[Candidate]:
    """Search YouTube Music for playback candidates for a given Spotify track."""
    name = _normalise_track_name(spotify_track.get("name") or "")
    artists = [a.get("name") for a in (spotify_track.get("artists") or []) if a.get("name")]
    primary_artist = artists[0] if artists else ""
    query = f"{primary_artist} {name}".strip()

    def _run() -> list[Candidate]:
        ytm = ytmusicapi.YTMusic(language="en")
        results = ytm.search(query=query, filter="songs", limit=limit) or []
        out: list[Candidate] = []
        for r in results:
            vid = r.get("videoId")
            if not vid:
                continue
            channel_artists = tuple(
                (a.get("name") or "").casefold() for a in (r.get("artists") or []) if a.get("name")
            )
            duration = r.get("duration_seconds")
            if duration is None and isinstance(r.get("duration"), str):
                parts = r["duration"].split(":")
                try:
                    if len(parts) == 2:
                        duration = int(parts[0]) * 60 + int(parts[1])
                    elif len(parts) == 3:
                        duration = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                except ValueError:
                    duration = None
            out.append(
                Candidate(
                    video_id=str(vid),
                    title=r.get("title") or "",
                    channel_artists=channel_artists,
                    duration=duration,
                    raw=r,
                )
            )
        return out

    return await asyncio.to_thread(_run)


# ---------------- yt-dlp stream resolution ----------------
#
# Mixtape keeps its own copy of the YouTube stream-resolution logic so it does
# not depend on the Boombox provider being installed or loaded. The Boombox
# project maintains a sibling copy of the same cascade; fixes land in one
# repository and are ported to the other when either side's streaming
# behaviour changes.

_YT_DLP_MOD: Any = None


def _get_yt_dlp() -> Any:
    """Import yt_dlp lazily — the module is heavy and only needed at playback time."""
    global _YT_DLP_MOD  # noqa: PLW0603 - module-level lazy-import cache
    if _YT_DLP_MOD is None:
        _YT_DLP_MOD = importlib.import_module("yt_dlp")
    return _YT_DLP_MOD


def installed_ytdlp_version() -> str:
    """Return the version of the currently-loaded yt-dlp, or ``""`` if not importable."""
    try:
        return str(_get_yt_dlp().version.__version__)
    except Exception:  # noqa: BLE001 - a broken yt-dlp install is the exact case the updater fixes
        return ""


async def pypi_latest_version(http_session: aiohttp.ClientSession, project: str) -> str | None:
    """
    Return the latest release version of a PyPI project, or ``None`` on error.

    One small GET to the PyPI JSON API. The response is ~50 KiB and PyPI serves
    it with a sensible cache header, so even a daily call is near-free. Called
    only from the yt-dlp updater's idle loop.
    """
    try:
        async with http_session.get(
            f"https://pypi.org/pypi/{project}/json", timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
    except TimeoutError, aiohttp.ClientError, ValueError:
        return None
    version = data.get("info", {}).get("version")
    return str(version) if version else None


# yt-dlp player_client preference order. The entries are ordered by how well
# their format URLs behave with ffmpeg's default open-ended Range request;
# ios_producer (added in yt-dlp 2026.11.23) is used first, with tv_simply and
# mweb as fallbacks. On a 403 or transient failure mid-stream, the cascade
# falls through to the next entry.
_CLIENT_CASCADE_WITH_PO: tuple[str, ...] = ("ios_producer", "tv_simply")
_CLIENT_CASCADE_NO_PO: tuple[str, ...] = ("ios_producer", "tv_simply", "mweb")


async def extract_stream_format(  # noqa: PLR0913 - audio-stream resolution has many knobs; each has one clear purpose, so splitting hurts readability
    video_id: str,
    quality: str = "best",
    po_token_server_url: str | None = None,
    *,
    verbose: bool = False,
    exclude_clients: tuple[str, ...] = (),
    prefer_client: str | None = None,
) -> dict[str, Any]:
    """
    Resolve the best audio stream for a YouTube videoId.

    Returns the yt-dlp format dict for the chosen stream (keys: url, abr, asr,
    audio_channels, audio_ext, ...). The caller is responsible for consuming
    the url promptly because the signed URL expires.

    YouTube Music requires a PO Token for playback through yt-dlp's current
    anonymous clients; without one, the format list has no playable entries.
    Users install the "YouTube Music PO Token Generator" addon (shipped in the
    official Music Assistant add-ons repository) to provide one.
    """
    cascade = _CLIENT_CASCADE_WITH_PO if po_token_server_url else _CLIENT_CASCADE_NO_PO
    ordered = (prefer_client, *cascade) if prefer_client else cascade
    clients: list[str] = []
    for c in ordered:
        if c and c not in exclude_clients and c not in clients:
            clients.append(c)
    if not clients:
        raise RuntimeError(
            f"No player_client left to try for {video_id} (excluded: {', '.join(exclude_clients)})"
        )

    def _run() -> dict[str, Any]:
        yt_dlp = _get_yt_dlp()
        selector_expr = QUALITY_FORMAT_SELECTORS.get(quality, QUALITY_FORMAT_SELECTORS["best"])
        extractor_args: dict[str, Any] = {
            "youtube": {
                "skip": ["translated_subs", "dash"],
                "player_client": list(clients),
            },
        }
        if po_token_server_url:
            extractor_args["youtubepot-bgutilhttp"] = {"base_url": [po_token_server_url]}

        ydl_opts: dict[str, Any] = {
            "quiet": not verbose,
            "verbose": verbose,
            "extractor_args": extractor_args,
        }
        url = f"{YT_DOMAIN}/watch?" + urllib.parse.urlencode({"v": video_id})
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            selector = ydl.build_format_selector(selector_expr)
            fmt = next(selector({"formats": info["formats"]}), None)
            if not fmt:
                raise RuntimeError(f"No playable audio format for {video_id}")
            return cast("dict[str, Any]", fmt)

    return await asyncio.to_thread(_run)


def picked_client_of(fmt: dict[str, Any]) -> str:
    """Return the googlevideo URL's ``c=`` tag for a resolved format."""
    return str(
        urllib.parse.parse_qs(urllib.parse.urlparse(fmt.get("url", "")).query).get("c", ["?"])[0]
    )


def ytdlp_client_for_url_tag(url_tag: str) -> str | None:
    """
    Translate a googlevideo ``c=`` tag to yt-dlp's ``player_client`` key.

    YouTube's InnerTube client-name and yt-dlp's player_client key don't line
    up by casefolding; walk ``INNERTUBE_CLIENTS`` at runtime so new clients
    appear automatically as yt-dlp adds them.
    """
    if not url_tag or url_tag == "?":
        return None
    try:
        innertube_clients = _get_yt_dlp().extractor.youtube._base.INNERTUBE_CLIENTS  # noqa: SLF001 - yt_dlp exposes INNERTUBE_CLIENTS only on the private _base submodule
    except AttributeError, ImportError:
        return None
    target = url_tag.upper()
    for key, cfg in innertube_clients.items():
        client_name = ((cfg.get("INNERTUBE_CONTEXT") or {}).get("client") or {}).get("clientName")
        if client_name and str(client_name).upper() == target:
            return str(key)
    return None


# 1 MiB read window: bounded Range request; see Boombox for discussion.
_STREAM_CHUNK_BYTES = 1 << 20


async def stream_in_chunks(  # noqa: C901, PLR0912, PLR0913, PLR0915 - the client-cascade retry loop is one state machine; splitting it would scatter the invariant across helpers
    http_session: aiohttp.ClientSession,
    video_id: str,
    fmt: dict[str, Any],
    *,
    quality: str = "best",
    po_token_server_url: str | None = None,
    start_byte: int = 0,
    prefer_client: str | None = None,
    on_client_change: Callable[[str], None] | None = None,
    logger: logging.Logger | None = None,
) -> AsyncGenerator[bytes]:
    """
    Yield the audio bytes of ``video_id`` with bounded ``Range`` requests.

    Mirrors the Boombox implementation: ``Range: bytes=START-END`` reads with
    a cascade re-extract on 403 or transient failure mid-stream. Resumes at
    the same byte offset after a client switch; the m4a container is
    byte-addressable within the same codec, so a resume decodes cleanly.
    """
    log = logger or _LOGGER
    excluded: set[str] = set()
    current_fmt = fmt
    offset = start_byte
    total: int | None = None
    did_cascade = False
    change_reported = False

    def _exclude(url_tag: str) -> None:
        key = ytdlp_client_for_url_tag(url_tag)
        if key is None:
            raise RuntimeError(
                f"googlevideo URL for {video_id} carries unknown client tag "
                f"{url_tag!r}; cannot continue cascade"
            )
        excluded.add(key)

    while True:
        url = current_fmt["url"]
        end = offset + _STREAM_CHUNK_BYTES - 1
        headers = {"Range": f"bytes={offset}-{end}"}
        try:
            async with http_session.get(url, headers=headers) as resp:
                if resp.status == 416:
                    # Range request past end of file — track consumed.
                    return
                if resp.status == 403:
                    failing_tag = picked_client_of(current_fmt)
                    _exclude(failing_tag)
                    log.warning(
                        "googlevideo 403 for %s on client %s at byte offset %d; "
                        "retrying with next player_client (excluded: %s)",
                        video_id,
                        failing_tag,
                        offset,
                        ", ".join(sorted(excluded)) or "none",
                    )
                    current_fmt = await extract_stream_format(
                        video_id,
                        quality=quality,
                        po_token_server_url=po_token_server_url,
                        exclude_clients=tuple(excluded),
                        prefer_client=prefer_client,
                    )
                    did_cascade = True
                    continue
                resp.raise_for_status()
                if total is None:
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        size_part = cr.rsplit("/", 1)[1].strip()
                        if size_part and size_part != "*":
                            try:
                                total = int(size_part)
                            except ValueError:
                                total = None
                if did_cascade and not change_reported and on_client_change is not None:
                    winner_tag = picked_client_of(current_fmt)
                    winner_key = ytdlp_client_for_url_tag(winner_tag)
                    if winner_key:
                        try:
                            on_client_change(winner_key)
                        except Exception:
                            log.exception(
                                "on_client_change callback raised for %s; continuing stream",
                                winner_key,
                            )
                        change_reported = True
                chunk_bytes = 0
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    yield chunk
                    offset += len(chunk)
                    chunk_bytes += len(chunk)
                if chunk_bytes < _STREAM_CHUNK_BYTES:
                    return
        except aiohttp.ClientError as err:
            log.warning(
                "chunk fetch failed for %s at byte offset %d (%s); re-extracting",
                video_id,
                offset,
                err.__class__.__name__,
            )
            _exclude(picked_client_of(current_fmt))
            current_fmt = await extract_stream_format(
                video_id,
                quality=quality,
                po_token_server_url=po_token_server_url,
                exclude_clients=tuple(excluded),
                prefer_client=prefer_client,
            )
            did_cascade = True
            continue
        if total is not None and offset >= total:
            return
