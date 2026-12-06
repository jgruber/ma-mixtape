# Mixtape

A Music Assistant community provider that reads Spotify's publicly accessible
[open.spotify.com](https://open.spotify.com) web pages for playlists and
metadata, then plays the matched tracks from YouTube using the same audio
pipeline as the [Boombox](https://github.com/jgruber/ma-boombox) provider.

**Mixtape never streams audio from Spotify itself.** It only reads Spotify's
public web pages for discovery. All playback is served by YouTube through
`yt-dlp`.

Mixtape does not substitute for Spotify Premium. If you have Premium and want
Spotify's own audio, keep the official Spotify provider installed alongside
this one; use Mixtape only to browse Spotify's public catalog and play its
tracks through YouTube.

## What Mixtape does

- Search Spotify's public catalog for tracks and artists.
- Open a Spotify playlist, album, or track URL and resolve it against Spotify's
  public web pages.
- For each track, find the closest matching YouTube video using an additive
  scoring heuristic ported from the spotube project.
- Play the matched audio from YouTube via `yt-dlp` and the Boombox audio
  pipeline.

## What Mixtape does not do

- No Spotify audio playback. Audio only ever comes from YouTube.
- No Spotify account, no login, no OAuth, no Premium.
- No library sync, no personalized recommendations.
- No downloads to keep. The audio is streamed only for immediate playback.

## Install

Mixtape will be installable from Music Assistant's Marketplace once admitted
to the community catalog. Until then, Mixtape is installable through the
Custom Provider Installer plugin by pointing at this repository.

### Dependencies

Mixtape shares its YouTube audio pipeline with Boombox. Playing YouTube audio
on a modern logged-out YouTube session requires a PO Token, which is served by
the **YT Music PO Token Generator** add-on. Install that add-on from the
official Music Assistant add-on repository before installing Mixtape; the
default PO token server URL (`http://127.0.0.1:4416`) points at it and needs no
further configuration.

Python requirements install from the manifest:

- `spotapi` — read Spotify's public open.spotify.com pages
- `ytmusicapi` — search YouTube Music for candidate tracks
- `yt-dlp` — resolve YouTube stream URLs
- `bgutil-ytdlp-pot-provider` — the yt-dlp plugin that talks to the PO Token
  Generator add-on

## Configuration

Mixtape has one optional setting:

- **Market** (default `US`) — a two-letter ISO country code, informational for
  the UI. Spotify derives the real market from the request's IP address.

## How Mixtape finds a match on YouTube

For each Spotify track, Mixtape:

1. Asks YouTube Music for up to ten candidate videos using the query
   `<primary artist> <track name>`.
2. Scores each candidate with the spotube algorithm (co-artist match, title
   match, `official video`/`official audio` labels, combined bonuses).
3. Picks the highest-scoring candidate and resolves its audio stream through
   `yt-dlp`.

## Pasted URLs in search

Pasting an open.spotify.com URL or a `spotify:` URI into the Music Assistant
search box short-circuits to a direct lookup against that specific track,
album, playlist, or artist. Both shapes are accepted:

- `https://open.spotify.com/track/<id>`
- `https://open.spotify.com/album/<id>`
- `https://open.spotify.com/playlist/<id>`
- `https://open.spotify.com/artist/<id>`
- `spotify:track:<id>` (and the `album`/`playlist`/`artist` variants)

## Limits

- Anonymous open.spotify.com only exposes text search for tracks and artists.
  Album and playlist discovery via text search needs authentication; paste an
  album or playlist URL instead.
- The YouTube match is a best-effort heuristic. A track with an unusual title,
  unusual spelling, or a cover rendition may land on the wrong video; the
  spotube scoring heuristic has been tuned to minimise this but cannot
  eliminate it.
- When YouTube restricts a track regionally, playback may fail even when
  Spotify shows the track as available.

## Support

Mixtape is maintained in this repository. Help with Mixtape comes from here,
not from the Music Assistant project. For a bug or a feature request, open an
issue in this repository using the **Get help** button in the Music Assistant
app, or the [issue tracker](https://github.com/jgruber/ma-mixtape/issues).

Help with Music Assistant itself is at the
[Music Assistant support repository](https://github.com/music-assistant/support/issues/new/choose).

## Credits

- [spotube](https://github.com/team-spotube/spotube) — the additive matching
  heuristic that picks the best YouTube video for a given Spotify track is
  ported from spotube's `rankResults()`.
- [spotapi](https://pypi.org/project/spotapi/) — the Python client that talks
  to Spotify's public open.spotify.com pages.

## Licence

Apache-2.0.
