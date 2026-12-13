"""High-level orchestration for syncing BBC playlists to YouTube Music.

Structured as pure library functions so it can be called from a CLI, an MCP
server, or a scheduled job without rewriting core logic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sixmusic.bbc import BBC_PLAYLIST_URL, fetch_bbc_playlist
from sixmusic.matcher import match_tracks
from sixmusic.models import BBCPlaylist, SyncResult
from sixmusic.ytmusic_client import (
    call_ytmusic,
    create_playlist_client,
    create_search_client,
    sync_playlist,
)


def sync_sixmusic_playlist(
    *,
    yt: Any | None = None,
    search_client: Any | None = None,
    playlist_client: Any | None = None,
    bbc_url: str = BBC_PLAYLIST_URL,
    bbc_playlist: BBCPlaylist | None = None,
    playlist_name: str | None = None,
    oauth_path: str | Path | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    dry_run: bool = False,
) -> SyncResult:
    """Fetch a BBC playlist, match tracks on YouTube Music, and sync the playlist.

    Uses unauthenticated `ytmusicapi` search by default (immune to YouTube's
    internal `youtubei` OAuth HTTP 400 errors) and the official YouTube Data
    API v3 with the user's OAuth token (`oauth.json` or `YTMUSIC_OAUTH_JSON`)
    for playlist management.
    """
    resolved_playlist_client = playlist_client if playlist_client is not None else yt
    if not dry_run and resolved_playlist_client is None:
        # Fail fast if OAuth env vars or oauth.json are missing before making network calls.
        resolved_playlist_client = create_playlist_client(
            oauth_path=oauth_path,
            client_id=client_id,
            client_secret=client_secret,
        )

    resolved_search_client = search_client if search_client is not None else yt
    if resolved_search_client is None:
        resolved_search_client = create_search_client()

    playlist = bbc_playlist if bbc_playlist is not None else fetch_bbc_playlist(url=bbc_url)
    explicit_name = playlist_name.strip() if isinstance(playlist_name, str) and playlist_name.strip() else None
    target_playlist_name = explicit_name if explicit_name is not None else playlist.playlist_name

    match_summary = call_ytmusic(
        "searching tracks",
        match_tracks,
        resolved_search_client,
        playlist.tracks,
    )
    ordered_video_ids = [m.video_id for m in match_summary.matched]

    if dry_run:
        return SyncResult(
            bbc_playlist=playlist,
            playlist_name=target_playlist_name,
            playlist_id=None,
            created=False,
            matched=match_summary.matched,
            unmatched=match_summary.unmatched,
            tracks_added=0,
            tracks_removed=0,
            dry_run=True,
        )

    if explicit_name is None and playlist.is_tiered and playlist.raw_date_range:
        description = (
            f"BBC Radio 6 Music Playlist ({playlist.raw_date_range}) — "
            "A, B and C List singles."
        )
    elif playlist.raw_date_range:
        description = f"{target_playlist_name} ({playlist.raw_date_range})."
    else:
        description = f"{target_playlist_name}."

    write_result = sync_playlist(
        resolved_playlist_client,
        title=target_playlist_name,
        description=description,
        video_ids=ordered_video_ids,
        privacy_status="PRIVATE",
    )

    return SyncResult(
        bbc_playlist=playlist,
        playlist_name=target_playlist_name,
        playlist_id=write_result.playlist_id,
        created=write_result.created,
        matched=match_summary.matched,
        unmatched=match_summary.unmatched,
        tracks_added=write_result.tracks_added,
        tracks_removed=write_result.tracks_removed,
        dry_run=False,
    )


def format_sync_summary(result: SyncResult) -> str:
    """Render a concise human-readable summary of a sync run."""
    counts = result.bbc_playlist.counts_by_tier
    total_found = len(result.bbc_playlist.tracks)
    new_count = sum(1 for t in result.bbc_playlist.tracks if t.is_new)
    moved_count = sum(1 for t in result.bbc_playlist.tracks if t.is_moved)

    if result.dry_run:
        action = "Dry run (no playlist changes made)"
    elif result.created:
        action = f"Created private playlist (id: {result.playlist_id})"
    else:
        action = f"Updated existing playlist (id: {result.playlist_id})"

    if result.bbc_playlist.is_tiered:
        found_line = (
            f"BBC tracks found: {total_found} "
            f"(A List: {counts['A']}, B List: {counts['B']}, C List: {counts['C']}; "
            f"new: {new_count}, moved: {moved_count})"
        )
    else:
        found_line = f"BBC tracks found: {total_found}"

    lines = [
        f"Playlist: {result.playlist_name}",
        f"Status:   {action}",
        found_line,
        f"Matched on YouTube Music: {len(result.matched)}/{total_found}",
    ]

    if not result.dry_run:
        removed_suffix = f", removed: {result.tracks_removed}" if result.tracks_removed else ""
        lines.append(f"Tracks added: {result.tracks_added}{removed_suffix}")

    if result.unmatched:
        lines.append(f"Unmatched tracks ({len(result.unmatched)}):")
        for track in result.unmatched:
            if track.list_tier is not None:
                lines.append(f"  - [{track.list_tier} List] {track.display_name}")
            else:
                lines.append(f"  - {track.display_name}")
    else:
        lines.append("Unmatched tracks: none")

    return "\n".join(lines)
