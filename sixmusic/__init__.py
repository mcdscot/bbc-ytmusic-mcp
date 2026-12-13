"""BBC Radio 6 Music to YouTube Music playlist sync library."""

from sixmusic.bbc import (
    BBC_PLAYLIST_URL,
    fetch_bbc_playlist,
    format_date_range,
    parse_bbc_playlist,
    parse_generic_bbc_playlist,
)
from sixmusic.matcher import match_track, match_tracks
from sixmusic.models import (
    BBCParseError,
    BBCPlaylist,
    ListTier,
    MatchedTrack,
    MatchSummary,
    SixMusicError,
    SyncResult,
    Track,
    YTMusicConfigError,
    YTMusicOAuthError,
    YTMusicSyncError,
)
from sixmusic.sync import format_sync_summary, sync_sixmusic_playlist
from sixmusic.ytmusic_client import (
    YouTubeDataPlaylistClient,
    create_playlist_client,
    create_search_client,
    create_ytmusic_client,
    load_refreshing_token,
    sync_playlist,
)

__all__ = [
    "BBC_PLAYLIST_URL",
    "BBCParseError",
    "BBCPlaylist",
    "ListTier",
    "MatchedTrack",
    "MatchSummary",
    "SixMusicError",
    "SyncResult",
    "Track",
    "YouTubeDataPlaylistClient",
    "YTMusicConfigError",
    "YTMusicOAuthError",
    "YTMusicSyncError",
    "create_playlist_client",
    "create_search_client",
    "create_ytmusic_client",
    "fetch_bbc_playlist",
    "format_date_range",
    "format_sync_summary",
    "load_refreshing_token",
    "match_track",
    "match_tracks",
    "parse_bbc_playlist",
    "parse_generic_bbc_playlist",
    "sync_playlist",
    "sync_sixmusic_playlist",
]
