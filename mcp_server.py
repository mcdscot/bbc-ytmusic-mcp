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
    create_playlist_client,
    create_search_client,
    fetch_bbc_playlist,
    format_sync_summary,
    match_track,
    sync_playlist,
    sync_sixmusic_playlist,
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
        "matching tracks on YouTube Music, idempotently syncing BBC playlists, "
        "and creating or updating arbitrary YouTube Music playlists."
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
