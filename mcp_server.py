#!/usr/bin/env python3
"""MCP server wrapping the BBC Radio 6 Music → YouTube Music sync library.

Supports both:
- Local `stdio` transport (default) for Antigravity, Claude Desktop, Cursor, etc.
- Remote `streamable-http` transport (e.g. on Fly.io) with stateless HTTP
  sessions (scale-to-zero friendly), `/healthz`, and constant-time Bearer token
  authentication via `MCP_API_KEY`.
"""

from __future__ import annotations

import argparse
import hmac
import os
import sys
from pathlib import Path
from typing import Any, Literal, Sequence

import requests
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from sixmusic import (
    BBC_PLAYLIST_URL,
    BBCParseError,
    BBCPlaylist,
    MatchedTrack,
    SixMusicError,
    SyncResult,
    Track,
    YTMusicConfigError,
    YTMusicOAuthError,
    YTMusicSyncError,
    add_to_playlist as _add_to_playlist,
    create_playlist_client,
    create_search_client,
    create_ytmusic_client,
    delete_playlist_safe as _delete_playlist_safe,
    edit_playlist_metadata as _edit_playlist_metadata,
    fetch_bbc_playlist,
    format_sync_summary,
    get_album_details as _get_album_details,
    get_artist_details as _get_artist_details,
    get_library as _get_library,
    match_track,
    rate_song as _rate_song,
    remove_from_playlist as _remove_from_playlist,
    save_album as _save_album,
    save_artists as _save_artists,
    save_song_to_library as _save_song_to_library,
    search_ytmusic as _search_ytmusic,
    sync_playlist,
    sync_sixmusic_playlist,
    unsubscribe_artists as _unsubscribe_artists,
)
from sixmusic.ytmusic_client import (
    DEFAULT_OAUTH_PATH,
    ENV_OAUTH_JSON,
    ENV_OAUTH_PATH,
    VALID_PRIVACY_STATUSES,
)

PROJECT_ROOT = Path(__file__).resolve().parent
ENV_MCP_API_KEY = "MCP_API_KEY"
ENV_MCP_TRANSPORT = "MCP_TRANSPORT"
HEALTH_PATH = "/healthz"
MCP_HTTP_PATH = "/mcp"

mcp = MCPServer(
    name="sixmusic-ytmusic",
    title="BBC Radio 6 Music → YouTube Music",
    instructions=(
        "Tools for reading BBC Radio 6 Music and other BBC playlist pages, "
        "searching YouTube Music (songs, artists, albums, playlists), idempotently "
        "syncing BBC playlists, managing YouTube Music playlists (create, edit, "
        "append, remove, delete), subscribing to artists, rating/saving tracks "
        "and albums, and reading the authenticated YouTube Music library."
    ),
)


def resolve_oauth_path() -> Path | None:
    """Resolve oauth.json reliably, returning None when YTMUSIC_OAUTH_JSON is used."""
    env_path = os.environ.get(ENV_OAUTH_PATH, "").strip()
    if env_path:
        return Path(env_path)

    if os.environ.get(ENV_OAUTH_JSON, "").strip():
        return None

    cwd_candidate = Path(DEFAULT_OAUTH_PATH)
    if cwd_candidate.is_file():
        return cwd_candidate

    return PROJECT_ROOT / DEFAULT_OAUTH_PATH


def _raise_tool_error(exc: Exception, *, url: str | None = None) -> None:
    """Translate domain and network failures into detailed MCP ToolError messages."""
    if isinstance(exc, YTMusicConfigError):
        raise ToolError(f"Missing YouTube OAuth configuration: {exc}") from exc
    if isinstance(exc, YTMusicOAuthError):
        raise ToolError(f"YouTube OAuth error: {exc}") from exc
    if isinstance(exc, YTMusicSyncError):
        raise ToolError(f"YouTube API error: {exc}") from exc
    if isinstance(exc, BBCParseError):
        raise ToolError(f"Playlist parse error: {exc}") from exc
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else "unknown"
        reason = exc.response.reason if exc.response is not None else ""
        target = url or (exc.response.url if exc.response is not None else "requested URL")
        detail = f"HTTP {status} {reason}".strip()
        raise ToolError(f"Failed to fetch {target}: {detail}.") from exc
    if isinstance(exc, requests.RequestException):
        target = f" {url}" if url else ""
        raise ToolError(f"Network error fetching{target}: {exc}") from exc
    if isinstance(exc, SixMusicError):
        raise ToolError(str(exc)) from exc
    raise ToolError(str(exc)) from exc


def _serialize_track(track: Track) -> dict[str, Any]:
    return {
        "artist": track.artist,
        "title": track.title,
        "list_tier": track.list_tier,
        "is_new": track.is_new,
        "is_moved": track.is_moved,
    }


def _serialize_matched_track(matched: MatchedTrack) -> dict[str, Any]:
    return {
        "artist": matched.track.artist,
        "title": matched.track.title,
        "list_tier": matched.track.list_tier,
        "video_id": matched.video_id,
        "ytm_title": matched.ytm_title,
        "ytm_artists": list(matched.ytm_artists),
        "result_type": matched.result_type,
        "used_fallback": matched.used_fallback,
    }


def _serialize_bbc_playlist(playlist: BBCPlaylist) -> dict[str, Any]:
    return {
        "playlist_name": playlist.playlist_name,
        "raw_date_range": playlist.raw_date_range,
        "short_date_range": playlist.short_date_range,
        "total_tracks": len(playlist.tracks),
        "counts_by_tier": dict(playlist.counts_by_tier),
        "new_count": sum(1 for t in playlist.tracks if t.is_new),
        "moved_count": sum(1 for t in playlist.tracks if t.is_moved),
        "tracks": [_serialize_track(t) for t in playlist.tracks],
    }


def _serialize_sync_result(result: SyncResult) -> dict[str, Any]:
    return {
        "playlist_name": result.playlist_name,
        "playlist_id": result.playlist_id,
        "created": result.created,
        "dry_run": result.dry_run,
        "raw_date_range": result.bbc_playlist.raw_date_range,
        "counts_by_tier": dict(result.bbc_playlist.counts_by_tier),
        "total_bbc_tracks": len(result.bbc_playlist.tracks),
        "matched_count": len(result.matched),
        "unmatched_count": len(result.unmatched),
        "tracks_added": result.tracks_added,
        "tracks_removed": result.tracks_removed,
        "matched": [_serialize_matched_track(m) for m in result.matched],
        "unmatched": [_serialize_track(t) for t in result.unmatched],
        "summary": format_sync_summary(result),
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get BBC Radio 6 Music Playlist",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_bbc_6music_playlist(bbc_url: str = BBC_PLAYLIST_URL) -> dict[str, Any]:
    """Fetch and parse a BBC playlist page (6 Music A/B/C lists or generic BBC playlist articles).

    Returns the week's date range (when present), derived playlist title,
    per-list counts, and every parsed track with list_tier (A/B/C or null),
    is_new, and is_moved flags.
    """
    try:
        playlist = fetch_bbc_playlist(url=bbc_url)
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc, url=bbc_url)
    return _serialize_bbc_playlist(playlist)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Match Track on YouTube Music",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def match_track_on_ytmusic(artist: str, title: str) -> dict[str, Any]:
    """Search YouTube Music for a single track (songs first, unfiltered fallback).

    Verifies both artist and title to avoid wrong-artist matches. Does not
    require YouTube OAuth credentials.
    """
    clean_artist = artist.strip()
    clean_title = title.strip()
    if not clean_artist or not clean_title:
        raise ToolError("Both 'artist' and 'title' must be non-empty.")

    track = Track(artist=clean_artist, title=clean_title, list_tier="A")
    try:
        search_client = create_search_client()
        matched = match_track(search_client, track)
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)

    return {
        "matched": matched is not None,
        "artist": clean_artist,
        "title": clean_title,
        "match": _serialize_matched_track(matched) if matched is not None else None,
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Preview 6 Music → YouTube Music Sync",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def preview_sixmusic_sync(
    bbc_url: str = BBC_PLAYLIST_URL,
    playlist_name: str | None = None,
) -> dict[str, Any]:
    """Dry-run a BBC playlist sync without creating or modifying any YouTube playlist.

    Fetches the BBC playlist (6 Music by default, or any BBC playlist article
    URL) and matches all parsed tracks on YouTube Music. Pass `playlist_name`
    to preview with an explicit YouTube Music playlist name instead of the
    derived name. Does not require YouTube OAuth credentials.
    """
    try:
        result = sync_sixmusic_playlist(
            bbc_url=bbc_url,
            playlist_name=playlist_name,
            dry_run=True,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc, url=bbc_url)
    return _serialize_sync_result(result)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Sync 6 Music Playlist to YouTube Music",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def sync_sixmusic_to_ytmusic(
    bbc_url: str = BBC_PLAYLIST_URL,
    dry_run: bool = False,
    playlist_name: str | None = None,
) -> dict[str, Any]:
    """Create or idempotently update a private YouTube Music playlist from a BBC playlist page.

    Defaults to BBC Radio 6 Music and derives the name "6 Music Playlist -
    {date range}". Pass `bbc_url` and optional `playlist_name` to sync another
    BBC playlist page (e.g. Radio 2 New Music Playlist) under an explicit name.
    Requires YTMUSIC_CLIENT_ID, YTMUSIC_CLIENT_SECRET, and oauth.json (or
    YTMUSIC_OAUTH_JSON) unless dry_run=True.
    """
    try:
        oauth_path = None if dry_run else resolve_oauth_path()
        result = sync_sixmusic_playlist(
            bbc_url=bbc_url,
            playlist_name=playlist_name,
            oauth_path=oauth_path,
            dry_run=dry_run,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc, url=bbc_url)
    return _serialize_sync_result(result)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Create or Update YouTube Music Playlist",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def create_playlist(
    name: str,
    video_ids: list[str],
    description: str = "",
    privacy: Literal["PRIVATE", "PUBLIC", "UNLISTED"] = "PRIVATE",
) -> dict[str, Any]:
    """Create or idempotently update a YouTube Music playlist with exact video IDs in order.

    If a playlist with `name` already exists in the authenticated account, it
    is updated in place so it contains exactly `video_ids` in order without
    creating a duplicate playlist. Requires server-side YouTube OAuth
    credentials (YTMUSIC_CLIENT_ID, YTMUSIC_CLIENT_SECRET, and oauth.json or
    YTMUSIC_OAUTH_JSON).
    """
    clean_name = name.strip()
    if not clean_name:
        raise ToolError("Playlist 'name' must be a non-empty string.")

    normalized_privacy = privacy.strip().upper()
    if normalized_privacy not in VALID_PRIVACY_STATUSES:
        raise ToolError(
            f"Invalid privacy '{privacy}'. Must be one of: PRIVATE, PUBLIC, UNLISTED."
        )

    cleaned_ids = [vid.strip() for vid in video_ids if isinstance(vid, str) and vid.strip()]
    unique_ids = list(dict.fromkeys(cleaned_ids))

    try:
        client = create_playlist_client(oauth_path=resolve_oauth_path())
        write_result = sync_playlist(
            client,
            title=clean_name,
            description=description,
            video_ids=unique_ids,
            privacy_status=normalized_privacy,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)

    return {
        "playlist_id": write_result.playlist_id,
        "playlist_name": clean_name,
        "privacy": normalized_privacy,
        "created": write_result.created,
        "status": "created" if write_result.created else "updated",
        "tracks_added": write_result.tracks_added,
        "tracks_removed": write_result.tracks_removed,
        "total_tracks": len(unique_ids),
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get YouTube Music Playlist Contents",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_playlist(
    playlist_id: str | None = None,
    playlist_name: str | None = None,
) -> dict[str, Any]:
    """Read back the tracks currently in a YouTube Music playlist by ID or name.

    Pass either `playlist_id` or `playlist_name`. Useful for verifying the
    contents and track order after creating or syncing a playlist. Requires
    server-side YouTube OAuth credentials.
    """
    clean_id = playlist_id.strip() if isinstance(playlist_id, str) else ""
    clean_name = playlist_name.strip() if isinstance(playlist_name, str) else ""
    if not clean_id and not clean_name:
        raise ToolError("Provide either 'playlist_id' or 'playlist_name'.")

    try:
        client = create_playlist_client(oauth_path=resolve_oauth_path())
        resolved_name: str | None = clean_name or None
        if not clean_id:
            playlists = client.get_library_playlists(limit=None)
            for item in playlists:
                if item.get("title") == clean_name and isinstance(item.get("playlistId"), str):
                    clean_id = item["playlistId"]
                    break
            if not clean_id:
                raise ToolError(f"Playlist '{clean_name}' was not found in your YouTube Music library.")

        data = client.get_playlist(clean_id, limit=None)
    except ToolError:
        raise
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)

    tracks = [
        {
            "video_id": item.get("videoId", ""),
            "title": item.get("title", ""),
        }
        for item in (data.get("tracks") or [])
        if isinstance(item, dict) and item.get("videoId")
    ]
    return {
        "playlist_id": clean_id,
        "playlist_name": resolved_name or data.get("title"),
        "track_count": len(tracks),
        "tracks": tracks,
    }


@mcp.tool(
    annotations=ToolAnnotations(
        title="Save (Subscribe to) Artists on YouTube Music",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def save_artists(
    artists: list[str],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Subscribe to one or more artists in YouTube Music with strict name matching.

    Resolves each artist name strictly (case/diacritic-insensitive, allowing
    leading 'The' variance) — unmatched or ambiguous names are reported rather
    than guessed. Checks existing library subscriptions first so already
    subscribed artists are skipped idempotently. Pass `dry_run=True` to preview
    resolution and dedupe without subscribing.
    """
    if not artists:
        raise ToolError("'artists' must contain at least one artist name.")

    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _save_artists(
            search_client,
            api_client,
            artists,
            dry_run=dry_run,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get YouTube Music Library Subscriptions",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_library_subscriptions(
    limit: int | None = 50,
    order: Literal[
        "alphabetical", "relevance", "unread", "a_to_z", "z_to_a", "recently_added"
    ]
    | None = None,
) -> dict[str, Any]:
    """List artists/channels currently subscribed in your YouTube Music library.

    Pass `limit=None` to return all subscriptions. Requires server-side YouTube
    OAuth credentials.
    """
    try:
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        subs = api_client.get_library_subscriptions(limit=limit, order=order)
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)

    items = [
        {
            "subscription_id": s.get("subscriptionId"),
            "channel_id": s.get("channelId"),
            "name": s.get("artist"),
            "description": s.get("description", ""),
            "subscribed_at": s.get("subscribedAt"),
            "thumbnail_url": s.get("thumbnailUrl"),
        }
        for s in (subs or [])
        if isinstance(s, dict)
    ]
    return {"count": len(items), "subscriptions": items}


@mcp.tool(
    annotations=ToolAnnotations(
        title="Search YouTube Music",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def search_ytmusic(
    query: str,
    filter: Literal["songs", "videos", "albums", "artists", "playlists"] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search YouTube Music across songs, videos, albums, artists, or playlists.

    Does not require YouTube OAuth credentials.
    """
    try:
        search_client = create_search_client()
        return _search_ytmusic(search_client, query, filter=filter, limit=limit)
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Rate Song on YouTube Music",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def rate_song(
    rating: Literal["LIKE", "DISLIKE", "INDIFFERENT"] = "LIKE",
    artist: str | None = None,
    title: str | None = None,
    video_id: str | None = None,
) -> dict[str, Any]:
    """Like, dislike, or clear rating (`INDIFFERENT`) on a YouTube Music track.

    Provide either `video_id` directly, or both `artist` and `title` (matched
    strictly via YouTube Music search — never guesses). Note: `LIKE` adds the
    track to Liked Songs.
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _rate_song(
            search_client,
            api_client,
            rating=rating,
            artist=artist,
            title=title,
            video_id=video_id,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Save Song to 'Saved Songs' Playlist (Data API)",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def save_song_to_library(
    artist: str | None = None,
    title: str | None = None,
    video_id: str | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """Add (or remove with `remove=True`) a song in the private 'Saved Songs' playlist via YouTube Data API v3.

    Provide either `video_id` directly or both `artist` and `title` (matched
    strictly via unauthenticated YouTube Music search — never guesses). Because
    YouTube Data API v3 has no native library-song save (and `videos.rate` would
    pollute Liked Songs), this appends to a private 'Saved Songs' playlist
    (created if missing, deduped, idempotent) and reports quota units spent
    (50 units per playlist/item write).
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _save_song_to_library(
            search_client,
            api_client,
            artist=artist,
            title=title,
            video_id=video_id,
            remove=remove,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Save Album Tracks to 'Saved Albums' Playlist (Data API)",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def save_album(
    artist: str,
    album: str,
    remove: bool = False,
) -> dict[str, Any]:
    """Add (or remove with `remove=True`) an album's tracks in album order in the private 'Saved Albums' playlist.

    Resolves artist+album strictly via unauthenticated YouTube Music search and
    `get_album` (reports unmatched or ambiguous albums instead of guessing),
    then appends tracks via YouTube Data API v3 to a private 'Saved Albums'
    playlist (created if missing, deduped, idempotent). Reports per-track
    outcomes, quota units spent (50 units per track insert), and stops cleanly
    with exact landed tracks if daily quota runs out mid-album.
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _save_album(
            search_client,
            api_client,
            artist=artist,
            album=album,
            remove=remove,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Edit YouTube Music Playlist Metadata",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def edit_playlist(
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    privacy: Literal["PRIVATE", "PUBLIC", "UNLISTED"] | None = None,
) -> dict[str, Any]:
    """Rename or update the description/privacy of an existing YouTube Music playlist.

    Identify the playlist by `playlist_id` or `playlist_name`. Unspecified
    fields preserve their current values.
    """
    try:
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _edit_playlist_metadata(
            api_client,
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            title=title,
            description=description,
            privacy=privacy,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get YouTube Music Library Collection",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_library(
    kind: Literal["playlists", "subscriptions", "liked_songs", "artists", "albums", "songs"],
    limit: int | None = 50,
    order: str | None = None,
) -> dict[str, Any]:
    """Read items from your YouTube Music library by collection `kind`.

    Supports `playlists`, `subscriptions`, `liked_songs`, `artists`, `albums`,
    and `songs`. `playlists`, `subscriptions`, and `liked_songs` use the
    official YouTube Data API v3; `artists`, `albums`, and `songs` use
    ytmusicapi OAuth.
    """
    try:
        oauth_path = resolve_oauth_path()
        api_client = create_playlist_client(oauth_path=oauth_path)
        return _get_library(
            api_client,
            lambda: create_ytmusic_client(oauth_path=oauth_path),
            kind=kind,
            limit=limit,
            order=order,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Add Tracks to YouTube Music Playlist",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def add_to_playlist(
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    video_ids: list[str] | None = None,
    tracks: list[dict[str, str]] | None = None,
    allow_duplicates: bool = False,
) -> dict[str, Any]:
    """Append tracks to an existing YouTube Music playlist without replacing its contents.

    Accepts `video_ids` and/or `tracks` (`[{"artist": "...", "title": "..."}]`).
    Skips tracks already present unless `allow_duplicates=True` and reports any
    unmatched tracks explicitly.
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _add_to_playlist(
            search_client,
            api_client,
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            video_ids=video_ids,
            tracks=tracks,
            allow_duplicates=allow_duplicates,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Remove Tracks from YouTube Music Playlist",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def remove_from_playlist(
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    video_ids: list[str] | None = None,
    tracks: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Remove specific tracks from an existing YouTube Music playlist.

    Identify the playlist by `playlist_id` or `playlist_name`, and pass
    `video_ids` and/or `tracks` (`[{"artist": "...", "title": "..."}]`).
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _remove_from_playlist(
            search_client,
            api_client,
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            video_ids=video_ids,
            tracks=tracks,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get YouTube Music Artist Overview",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_artist(
    artist_name: str | None = None,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Get an artist's top songs, albums, singles, and related artists on YouTube Music.

    Pass either `artist_name` (strictly matched) or `channel_id` / `browse_id`.
    Does not require YouTube OAuth credentials.
    """
    try:
        search_client = create_search_client()
        return _get_artist_details(
            search_client,
            artist_name=artist_name,
            channel_id=channel_id,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get YouTube Music Album Tracklist",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
def get_album(
    artist: str | None = None,
    album: str | None = None,
    browse_id: str | None = None,
) -> dict[str, Any]:
    """Get an album's metadata, audioPlaylistId, and full tracklist on YouTube Music.

    Pass either `browse_id` or both `artist` and `album`. Does not require
    YouTube OAuth credentials.
    """
    try:
        search_client = create_search_client()
        return _get_album_details(
            search_client,
            artist=artist,
            album=album,
            browse_id=browse_id,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Delete YouTube Music Playlist (Destructive)",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
def delete_playlist(
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Permanently delete an owned YouTube Music playlist.

    DESTRUCTIVE: Only call with `confirm=True` after explicit user confirmation.
    When `confirm=False` (default), resolves the playlist and returns a preview
    without deleting anything.
    """
    try:
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _delete_playlist_safe(
            api_client,
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            confirm=confirm,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Unsubscribe from YouTube Music Artists (Destructive)",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
def unsubscribe_artists(
    artists: list[str] | None = None,
    channel_ids: list[str] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Unsubscribe from one or more artists/channels in your YouTube Music library.

    DESTRUCTIVE: Only call with `confirm=True` after explicit user confirmation.
    When `confirm=False` (default), resolves matching subscriptions and returns
    a preview without unsubscribing.
    """
    try:
        search_client = create_search_client()
        api_client = create_playlist_client(oauth_path=resolve_oauth_path())
        return _unsubscribe_artists(
            search_client,
            api_client,
            artists=artists,
            channel_ids=channel_ids,
            confirm=confirm,
        )
    except (SixMusicError, requests.RequestException) as exc:
        _raise_tool_error(exc)


class BearerAuthASGIMiddleware:
    """Require `Authorization: Bearer <token>` on all HTTP routes except health checks."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_key: str,
        exempt_paths: set[str] | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("MCP_API_KEY must be a non-empty string.")
        self._app = app
        self._api_key = api_key
        self._exempt_paths = exempt_paths if exempt_paths is not None else {HEALTH_PATH}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in self._exempt_paths:
            await self._app(scope, receive, send)
            return

        auth_header = ""
        for raw_name, raw_value in scope.get("headers") or ():
            if raw_name.lower() == b"authorization":
                auth_header = raw_value.decode("latin-1").strip()
                break

        scheme, _, provided_token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not provided_token or not hmac.compare_digest(
            provided_token, self._api_key
        ):
            response = JSONResponse(
                {"error": "Unauthorized. Provide a valid Authorization: Bearer token."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self._app(scope, receive, send)


async def _healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "sixmusic-ytmusic"})


def build_http_app(*, api_key: str, host: str = "0.0.0.0") -> ASGIApp:
    """Build the stateless Streamable HTTP ASGI app with Bearer auth and /healthz."""
    starlette_app = mcp.streamable_http_app(
        streamable_http_path=MCP_HTTP_PATH,
        stateless_http=True,
        host=host,
    )
    starlette_app.router.routes.append(Route(HEALTH_PATH, endpoint=_healthz, methods=["GET"]))
    return BearerAuthASGIMiddleware(starlette_app, api_key=api_key, exempt_paths={HEALTH_PATH})


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the BBC Radio 6 Music → YouTube Music MCP server."
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.environ.get(ENV_MCP_TRANSPORT, "stdio"),
        help="MCP transport mode (default: stdio, or MCP_TRANSPORT env var).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "0.0.0.0"),
        help="Bind host for streamable-http transport (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8080")),
        help="Bind port for streamable-http transport (default: 8080).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return 0

    api_key = os.environ.get(ENV_MCP_API_KEY, "").strip()
    if not api_key:
        print(
            f"Configuration error: {ENV_MCP_API_KEY} must be set when running with "
            "--transport streamable-http. Generate one with `openssl rand -hex 32`.",
            file=sys.stderr,
        )
        return 1

    app = build_http_app(api_key=api_key, host=args.host)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
