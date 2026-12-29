"""Data models and exceptions for the BBC Radio 6 Music to YouTube Music sync tool."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ListTier = Literal["A", "B", "C"]


class SixMusicError(Exception):
    """Base exception for the 6 Music playlist sync tool."""


class BBCParseError(SixMusicError):
    """Raised when the BBC Radio 6 Music playlist page cannot be parsed."""


class YTMusicConfigError(SixMusicError):
    """Raised when required environment variables or OAuth files are missing."""


class YTMusicOAuthError(SixMusicError):
    """Raised when YouTube Music rejects OAuth authentication (including HTTP 400 invalid argument)."""


class YTMusicSyncError(SixMusicError):
    """Raised when a YouTube Music API call fails during playlist sync."""


class YTMusicQuotaError(YTMusicSyncError):
    """Raised when the YouTube Data API daily quota is exceeded."""


@dataclass(frozen=True)
class Track:
    """A single track entry from a BBC playlist page."""

    artist: str
    title: str
    list_tier: ListTier | None = None
    is_new: bool = False
    is_moved: bool = False

    @property
    def display_name(self) -> str:
        return f"{self.artist} - {self.title}"


@dataclass(frozen=True)
class BBCPlaylist:
    """Parsed BBC weekly or article playlist."""

    raw_date_range: str
    short_date_range: str
    tracks: tuple[Track, ...]
    page_title: str | None = None

    @property
    def is_tiered(self) -> bool:
        return any(track.list_tier is not None for track in self.tracks)

    @property
    def playlist_name(self) -> str:
        if self.is_tiered and self.short_date_range:
            return f"6 Music Playlist - {self.short_date_range}"
        if self.page_title:
            return self.page_title
        if self.short_date_range:
            return f"BBC Playlist - {self.short_date_range}"
        return "BBC Playlist"

    def tracks_for_tier(self, tier: ListTier) -> list[Track]:
        return [track for track in self.tracks if track.list_tier == tier]

    @property
    def counts_by_tier(self) -> dict[ListTier, int]:
        return {
            "A": len(self.tracks_for_tier("A")),
            "B": len(self.tracks_for_tier("B")),
            "C": len(self.tracks_for_tier("C")),
        }


@dataclass(frozen=True)
class MatchedTrack:
    """A BBC track successfully matched to a YouTube Music item."""

    track: Track
    video_id: str
    ytm_title: str
    ytm_artists: tuple[str, ...]
    result_type: str
    used_fallback: bool = False


@dataclass(frozen=True)
class MatchSummary:
    """Result of matching all tracks from a BBC playlist against YouTube Music."""

    matched: tuple[MatchedTrack, ...]
    unmatched: tuple[Track, ...]


@dataclass(frozen=True)
class SyncResult:
    """End-to-end result of syncing the BBC Radio 6 Music playlist to YouTube Music."""

    bbc_playlist: BBCPlaylist
    playlist_name: str
    playlist_id: str | None
    created: bool
    matched: tuple[MatchedTrack, ...] = field(default_factory=tuple)
    unmatched: tuple[Track, ...] = field(default_factory=tuple)
    tracks_added: int = 0
    tracks_removed: int = 0
    dry_run: bool = False
