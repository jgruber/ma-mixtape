"""
Tests of the provider, loaded by a real server.

Mixtape reads Spotify's public catalog and streams audio from YouTube via
yt-dlp. The YouTube playback leg requires a PO Token sidecar that is not
available in the catalog's CI environment, so streaming is exercised in
the maintainer's local devcontainer against a running PO Token Generator
addon. The test below verifies what the community CI can run without
external infrastructure: the server loads the provider, and the anonymous
Spotify search returns at least one track.
"""

from music_assistant_models.enums import MediaType, ProviderTier
from music_assistant_models.media_items import Track

from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests import DOMAIN


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_search_returns_tracks(mass: MusicAssistant) -> None:
    """An added provider searches the catalog and returns at least one track."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, MusicProvider)

    # "music" is a common query that Spotify's public search returns tracks
    # for in every region; the exact track that tops the list depends on
    # the live catalog, so verify shape rather than identity.
    result = await provider.search("music", [MediaType.TRACK])
    assert result.tracks, "Spotify search returned no tracks"
    assert isinstance(result.tracks[0], Track)
