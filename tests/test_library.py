"""Offline unit tests for YouTube Music library, catalog, and playlist tools."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

import mcp_server
from sixmusic.library import (
    SAVED_ALBUMS_PLAYLIST_NAME,
    SAVED_SONGS_PLAYLIST_NAME,
    add_to_playlist,
    delete_playlist_safe,
    edit_playlist_metadata,
    get_album_details,
    get_artist_details,
    get_library,
    rate_song,
    remove_from_playlist,
    save_album,
    save_artists,
    save_song_to_library,
    search_ytmusic,
    unsubscribe_artists,
)
from sixmusic.models import YTMusicQuotaError, YTMusicSyncError
from sixmusic.ytmusic_client import YouTubeDataPlaylistClient


class FakeSearchClient:
    """In-memory fake for unauthenticated YTMusic catalog queries."""

    def __init__(
        self,
        *,
        search_responses: dict[tuple[str, str | None], list[dict[str, Any]]] | None = None,
        artists: dict[str, dict[str, Any]] | None = None,
        albums: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.search_responses = search_responses or {}
        self.artists = artists or {}
        self.albums = albums or {}

    def search(
        self,
        query: str,
        filter: str | None = None,
        limit: int = 20,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        results = self.search_responses.get((query, filter), [])
        return list(results[:limit])

    def get_artist(self, channelId: str) -> dict[str, Any]:
        return self.artists[channelId]

    def get_album(self, browseId: str) -> dict[str, Any]:
        return self.albums[browseId]


class FakeAuthYTMusicClient(FakeSearchClient):
    """In-memory fake for authenticated ytmusicapi library operations."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.library_edits: list[list[str]] = []
        self.rated_playlists: list[tuple[str, Any]] = []
        self.library_artists: list[dict[str, Any]] = []
        self.library_albums: list[dict[str, Any]] = []
        self.library_songs: list[dict[str, Any]] = []

    def edit_song_library_status(self, feedbackTokens: list[str] | None = None) -> dict[str, Any]:
        self.library_edits.append(list(feedbackTokens or []))
        return {"status": "STATUS_SUCCEEDED"}

    def rate_playlist(self, playlistId: str, rating: Any) -> dict[str, Any]:
        self.rated_playlists.append((playlistId, rating))
        return {"status": "STATUS_SUCCEEDED"}

    def get_library_artists(self, limit: int = 25, order: str | None = None) -> list[dict[str, Any]]:
        return self.library_artists[:limit]

    def get_library_albums(self, limit: int = 25, order: str | None = None) -> list[dict[str, Any]]:
        return self.library_albums[:limit]

    def get_library_songs(self, limit: int = 25, order: str | None = None) -> list[dict[str, Any]]:
        return self.library_songs[:limit]


class FakeDataAPIClient:
    """In-memory fake matching YouTubeDataPlaylistClient."""

    def __init__(
        self,
        *,
        subscriptions: list[dict[str, Any]] | None = None,
        playlists: dict[str, dict[str, Any]] | None = None,
        liked_songs: list[dict[str, Any]] | None = None,
        quota_limit_after_writes: int | None = None,
        fail_video_ids: set[str] | None = None,
    ) -> None:
        self.subscriptions = list(subscriptions or [])
        self.playlists = dict(playlists or {})
        self.liked_songs = list(liked_songs or [])
        self.subscribed_calls: list[str] = []
        self.unsubscribed_calls: list[str] = []
        self.rated_videos: list[tuple[str, str]] = []
        self.deleted_playlists: list[str] = []
        self.created_playlists: list[dict[str, Any]] = []
        self.add_calls: list[tuple[str, list[str]]] = []
        self.quota_limit_after_writes = quota_limit_after_writes
        self.fail_video_ids = set(fail_video_ids or ())
        self._write_ops = 0
        self.quota_units_used = 0
        self._next_sub_id = 100
        self._next_set_id = 100
        self._next_playlist_id = 1

    def _consume_write_quota(self, operation: str) -> None:
        if (
            self.quota_limit_after_writes is not None
            and self._write_ops >= self.quota_limit_after_writes
        ):
            raise YTMusicQuotaError(
                f"YouTube Data API daily quota exceeded during {operation}: quotaExceeded."
            )
        self._write_ops += 1
        self.quota_units_used += 50

    def get_library_subscriptions(
        self, limit: int | None = 50, order: str | None = None
    ) -> list[dict[str, Any]]:
        self.quota_units_used += 1
        subs = list(self.subscriptions)
        if order in {"alphabetical", "a_to_z"}:
            subs.sort(key=lambda s: str(s.get("artist", "")).lower())
        elif order == "z_to_a":
            subs.sort(key=lambda s: str(s.get("artist", "")).lower(), reverse=True)
        return subs if limit is None else subs[:limit]

    def subscribe_artist(self, channel_id: str) -> dict[str, Any]:
        self._consume_write_quota(f"subscribing to '{channel_id}'")
        self.subscribed_calls.append(channel_id)
        for sub in self.subscriptions:
            if sub.get("channelId") == channel_id:
                return {"subscriptionId": sub["subscriptionId"], "channelId": channel_id, "alreadySubscribed": True}
        self._next_sub_id += 1
        sub_id = f"SUB_{self._next_sub_id}"
        self.subscriptions.append(
            {"subscriptionId": sub_id, "channelId": channel_id, "artist": channel_id}
        )
        return {"subscriptionId": sub_id, "channelId": channel_id, "alreadySubscribed": False}

    def unsubscribe_subscription(self, subscription_id: str) -> str:
        self._consume_write_quota(f"unsubscribing '{subscription_id}'")
        self.unsubscribed_calls.append(subscription_id)
        self.subscriptions = [s for s in self.subscriptions if s.get("subscriptionId") != subscription_id]
        return "STATUS_SUCCEEDED"

    def rate_video(self, video_id: str, rating: str) -> str:
        self._consume_write_quota(f"rating '{video_id}'")
        self.rated_videos.append((video_id, rating))
        return "STATUS_SUCCEEDED"

    def get_liked_songs(self, limit: int | None = 50) -> list[dict[str, Any]]:
        self.quota_units_used += 1
        return self.liked_songs if limit is None else self.liked_songs[:limit]

    def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]:
        self.quota_units_used += 1
        items = [
            {
                "playlistId": pid,
                "title": p["title"],
                "description": p.get("description", ""),
                "privacy": p.get("privacy", "PRIVATE"),
                "count": len(p.get("tracks", [])),
                "owned": p.get("owned", True),
            }
            for pid, p in self.playlists.items()
        ]
        return items if limit is None else items[:limit]

    def create_playlist(
        self,
        title: str,
        description: str,
        privacy_status: str = "PRIVATE",
        video_ids: list[str] | None = None,
        source_playlist: str | None = None,
    ) -> str:
        self._consume_write_quota(f"creating playlist '{title}'")
        pid = f"PL_CREATED_{self._next_playlist_id}"
        self._next_playlist_id += 1
        self.playlists[pid] = {
            "title": title,
            "description": description,
            "privacy": privacy_status.upper(),
            "owned": True,
            "tracks": [],
        }
        self.created_playlists.append(
            {
                "playlist_id": pid,
                "title": title,
                "description": description,
                "privacy_status": privacy_status.upper(),
            }
        )
        if video_ids:
            self.add_playlist_items(pid, video_ids, duplicates=False)
        return pid

    def get_playlist(self, playlistId: str, limit: int | None = 100) -> dict[str, Any]:
        self.quota_units_used += 1
        p = self.playlists[playlistId]
        tracks = list(p.get("tracks", []))
        return {"id": playlistId, "title": p["title"], "tracks": tracks if limit is None else tracks[:limit]}

    def edit_playlist(
        self,
        playlistId: str,
        *,
        title: str | None = None,
        description: str | None = None,
        privacy_status: str | None = None,
    ) -> dict[str, Any]:
        self.quota_units_used += 1
        self._consume_write_quota(f"editing playlist '{playlistId}'")
        p = self.playlists[playlistId]
        if title is not None:
            p["title"] = title
        if description is not None:
            p["description"] = description
        if privacy_status is not None:
            p["privacy"] = privacy_status.upper()
        return {
            "playlistId": playlistId,
            "title": p["title"],
            "description": p.get("description", ""),
            "privacy": p.get("privacy", "PRIVATE"),
        }

    def add_playlist_items(
        self,
        playlistId: str,
        videoIds: list[str] | None = None,
        duplicates: bool = False,
    ) -> dict[str, Any]:
        p = self.playlists[playlistId]
        ids = list(videoIds or [])
        self.add_calls.append((playlistId, ids))
        edit_results: list[dict[str, Any]] = []
        for vid in ids:
            self._consume_write_quota(f"adding '{vid}' to '{playlistId}'")
            if vid in self.fail_video_ids:
                raise YTMusicSyncError(f"Video '{vid}' is unavailable (HTTP 404).")
            self._next_set_id += 1
            set_id = f"SET_{self._next_set_id}"
            p.setdefault("tracks", []).append(
                {"videoId": vid, "setVideoId": set_id, "title": vid}
            )
            edit_results.append(
                {"videoId": vid, "setVideoId": set_id, "alreadyPresent": False}
            )
        return {"status": "STATUS_SUCCEEDED", "playlistEditResults": edit_results}

    def remove_playlist_items(self, playlistId: str, videos: list[dict[str, Any]]) -> str:
        p = self.playlists[playlistId]
        for video in videos:
            self._consume_write_quota(f"removing track from '{playlistId}'")
            set_id = video["setVideoId"]
            p["tracks"] = [t for t in p.get("tracks", []) if t.get("setVideoId") != set_id]
        return "STATUS_SUCCEEDED"

    def delete_playlist(self, playlistId: str) -> str:
        self._consume_write_quota(f"deleting playlist '{playlistId}'")
        self.deleted_playlists.append(playlistId)
        self.playlists.pop(playlistId, None)
        return "STATUS_SUCCEEDED"


class TestSaveArtistsAndTier1(unittest.TestCase):
    def _make_search_client(self) -> FakeSearchClient:
        return FakeSearchClient(
            search_responses={
                ("Bicep", "artists"): [
                    {"resultType": "artist", "artist": "Bicep", "browseId": "UC_BICEP_BROWSE", "subscribers": "300K"},
                    {"resultType": "artist", "artist": "Bicep Tribute", "browseId": "UC_OTHER"},
                ],
                ("Strokes", "artists"): [
                    {"resultType": "artist", "artist": "The Strokes", "browseId": "UC_STROKES_BROWSE"},
                ],
                ("Bjork", "artists"): [
                    {"resultType": "artist", "artist": "Björk", "browseId": "UC_BJORK_BROWSE"},
                ],
                ("Phoenix", "artists"): [
                    {"resultType": "artist", "artist": "Phoenix", "browseId": "UC_PHOENIX_1", "subscribers": "500K"},
                    {"resultType": "artist", "artist": "Phoenix", "browseId": "UC_PHOENIX_2", "subscribers": "2K"},
                ],
                ("Totally Made Up Band", "artists"): [
                    {"resultType": "artist", "artist": "Unrelated Artist", "browseId": "UC_WRONG"},
                ],
            },
            artists={
                "UC_BICEP_BROWSE": {"name": "Bicep", "channelId": "UC_BICEP_REAL"},
                "UC_STROKES_BROWSE": {"name": "The Strokes", "channelId": "UC_STROKES_REAL"},
                "UC_BJORK_BROWSE": {"name": "Björk", "channelId": "UC_BJORK_REAL"},
            },
        )

    def test_save_artists_handles_strict_match_dedupe_ambiguous_unmatched_and_idempotency(self) -> None:
        search_client = self._make_search_client()
        api_client = FakeDataAPIClient(
            subscriptions=[
                {"subscriptionId": "SUB_1", "channelId": "UC_BJORK_REAL", "artist": "Björk"},
            ]
        )
        sleeps: list[float] = []

        # Dry run resolves and checks subscriptions without writing
        dry = save_artists(
            search_client,
            api_client,
            ["Bicep", "Strokes", "Bjork", "Phoenix", "Totally Made Up Band"],
            dry_run=True,
            delay_seconds=0.25,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["counts"]["would_subscribe"], 2)
        self.assertEqual(dry["counts"]["already_subscribed"], 1)
        self.assertEqual(dry["counts"]["ambiguous"], 1)
        self.assertEqual(dry["counts"]["unmatched"], 1)
        self.assertEqual(api_client.subscribed_calls, [])
        self.assertEqual(sleeps, [])

        # Real run subscribes using resolved channelId (UC_BICEP_REAL, not browseId), with delay between writes
        res = save_artists(
            search_client,
            api_client,
            ["Bicep", "Strokes", "Bjork", "Phoenix", "Totally Made Up Band", "bicep"],
            dry_run=False,
            delay_seconds=0.25,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(res["total"], 5)  # deduplicated "bicep"
        self.assertEqual(res["counts"]["subscribed"], 2)
        self.assertEqual(res["counts"]["already_subscribed"], 1)
        self.assertEqual(res["counts"]["ambiguous"], 1)
        self.assertEqual(res["counts"]["unmatched"], 1)
        self.assertEqual(api_client.subscribed_calls, ["UC_BICEP_REAL", "UC_STROKES_REAL"])
        self.assertEqual(sleeps, [0.25])  # only between the 2 writes

        ambiguous_item = next(r for r in res["results"] if r["query"] == "Phoenix")
        self.assertEqual(len(ambiguous_item["candidates"]), 2)

        # Re-running is idempotent: zero new subscribes
        api_client.subscribed_calls.clear()
        rerun = save_artists(
            search_client,
            api_client,
            ["Bicep", "Strokes", "Bjork"],
            dry_run=False,
            delay_seconds=0.25,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(rerun["counts"]["subscribed"], 0)
        self.assertEqual(rerun["counts"]["already_subscribed"], 3)
        self.assertEqual(api_client.subscribed_calls, [])

    def test_search_ytmusic_normalizes_and_validates_filter(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Bicep", "artists"): [
                    {
                        "resultType": "artist",
                        "artist": "Bicep",
                        "browseId": "UC_BICEP_BROWSE",
                        "thumbnails": [{"url": "https://img/big.jpg", "width": 226}],
                    }
                ]
            }
        )
        res = search_ytmusic(search_client, "Bicep", filter="artists", limit=5)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["browse_id"], "UC_BICEP_BROWSE")
        self.assertEqual(res["results"][0]["thumbnail_url"], "https://img/big.jpg")

        with patch("mcp_server.create_search_client", return_value=search_client):
            with self.assertRaises(ToolError):
                mcp_server.search_ytmusic("Bicep", filter="invalid")  # type: ignore[arg-type]


class TestTier2AndTier3LibraryTools(unittest.TestCase):
    def test_rate_song_by_artist_title_and_video_id(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Factory Floor Continuation", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_ff1",
                        "title": "Continuation",
                        "artists": [{"name": "Factory Floor"}],
                    }
                ]
            }
        )
        api_client = FakeDataAPIClient()

        rated = rate_song(search_client, api_client, artist="Factory Floor", title="Continuation", rating="LIKE")
        self.assertEqual(rated["status"], "rated")
        self.assertEqual(rated["video_id"], "vid_ff1")
        self.assertEqual(rated["quota_units_spent"], 50)
        self.assertEqual(api_client.rated_videos, [("vid_ff1", "LIKE")])

        unmatched = rate_song(search_client, api_client, artist="Nobody", title="Nothing", rating="LIKE")
        self.assertEqual(unmatched["status"], "unmatched")
        self.assertEqual(unmatched["quota_units_spent"], 0)

        direct = rate_song(search_client, api_client, video_id="vid_direct", rating="INDIFFERENT")
        self.assertEqual(direct["status"], "rated")
        self.assertEqual(direct["quota_units_spent"], 50)
        self.assertEqual(api_client.rated_videos[-1], ("vid_direct", "INDIFFERENT"))

    def test_save_song_to_library_writes_to_saved_songs_playlist_without_liking(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Erika de Casier Whispers", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_whispers",
                        "title": "Whispers",
                        "artists": [{"name": "Erika de Casier"}],
                    }
                ]
            }
        )
        api_client = FakeDataAPIClient()

        # First save creates private "Saved Songs" playlist (1 list + 50 create + 50 insert = 101 units)
        saved = save_song_to_library(
            search_client, api_client, artist="Erika de Casier", title="Whispers"
        )
        self.assertEqual(saved["status"], "added_to_playlist")
        self.assertEqual(saved["playlist_name"], SAVED_SONGS_PLAYLIST_NAME)
        self.assertTrue(saved["playlist_created"])
        self.assertEqual(saved["playlist_privacy"], "PRIVATE")
        self.assertEqual(saved["video_id"], "vid_whispers")
        self.assertEqual(saved["counts"], {"added": 1, "already_present": 0, "error": 0})
        self.assertEqual(saved["tracks"][0]["status"], "added")
        self.assertEqual(saved["quota_units_spent"], 101)
        self.assertIn("Saved Songs", saved["message"])
        self.assertNotIn("saved to library", saved["message"].lower())
        self.assertEqual(api_client.rated_videos, [])  # Never touches videos.rate / Liked Songs
        json.dumps(saved)

        # Re-running is idempotent: skips duplicate, spends only 2 read units (1 list + 1 playlistItems.list)
        already = save_song_to_library(
            search_client, api_client, artist="Erika de Casier", title="Whispers"
        )
        self.assertEqual(already["status"], "already_in_playlist")
        self.assertFalse(already["playlist_created"])
        self.assertEqual(already["counts"], {"added": 0, "already_present": 1, "error": 0})
        self.assertEqual(already["quota_units_spent"], 2)

        # Supports direct video_id without searching
        by_vid = save_song_to_library(search_client, api_client, video_id="vid_direct_99")
        self.assertEqual(by_vid["status"], "added_to_playlist")
        self.assertEqual(by_vid["video_id"], "vid_direct_99")
        self.assertEqual(by_vid["quota_units_spent"], 52)  # 1 list + 1 get + 50 insert
        self.assertEqual(api_client.rated_videos, [])

        # Unmatched artist+title spends 0 Data API quota
        unmatched = save_song_to_library(
            search_client, api_client, artist="Nobody", title="Nonexistent"
        )
        self.assertEqual(unmatched["status"], "unmatched")
        self.assertEqual(unmatched["quota_units_spent"], 0)

        # remove=True deletes from "Saved Songs" playlist
        removed = save_song_to_library(
            search_client, api_client, artist="Erika de Casier", title="Whispers", remove=True
        )
        self.assertEqual(removed["status"], "removed_from_playlist")
        self.assertEqual(removed["counts"], {"removed": 1, "not_in_playlist": 0, "error": 0})
        self.assertEqual(removed["quota_units_spent"], 52)

        # Removing again reports not_in_playlist without spending write quota
        removed_again = save_song_to_library(
            search_client, api_client, artist="Erika de Casier", title="Whispers", remove=True
        )
        self.assertEqual(removed_again["status"], "not_in_playlist")
        self.assertEqual(removed_again["quota_units_spent"], 2)

        # Quota exhaustion on save_song_to_library reports quota_exceeded cleanly
        exhausted_api = FakeDataAPIClient(quota_limit_after_writes=0)
        exhausted = save_song_to_library(search_client, exhausted_api, video_id="vid_exhaust")
        self.assertEqual(exhausted["status"], "quota_exceeded")
        self.assertTrue(exhausted["quota_exceeded"])
        self.assertEqual(exhausted["counts"], {"added": 0, "already_present": 0, "error": 1})
        self.assertEqual(exhausted["quota_units_spent"], 1)  # only playlists.list succeeded

    def test_save_album_appends_tracks_in_order_dedupes_and_reports_honestly(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Bicep Isles", "albums"): [
                    {
                        "resultType": "album",
                        "title": "Isles",
                        "artists": [{"name": "Bicep"}],
                        "browseId": "MPREb_ISLES",
                        "year": "2021",
                    }
                ],
                ("Bicep Isles Deluxe", "albums"): [
                    {
                        "resultType": "album",
                        "title": "Isles Delux",
                        "artists": [{"name": "Bicep"}],
                        "browseId": "MPREb_AMB_1",
                    },
                    {
                        "resultType": "album",
                        "title": "Isles Delux",
                        "artists": [{"name": "Bicep"}],
                        "browseId": "MPREb_AMB_2",
                    },
                ],
                ("Nobody Missing Album", "albums"): [],
            },
            albums={
                "MPREb_ISLES": {
                    "title": "Isles",
                    "artists": [{"name": "Bicep"}],
                    "year": "2021",
                    "audioPlaylistId": "OLAK5uy_ISLES",
                    "tracks": [
                        {"trackNumber": 1, "videoId": "v1", "title": "Atlas"},
                        {"trackNumber": 2, "videoId": "v2", "title": "Apricots"},
                        {"trackNumber": 3, "videoId": "v3", "title": "Saku"},
                    ],
                }
            },
        )
        api_client = FakeDataAPIClient()

        # First run creates private "Saved Albums" playlist and appends 3 tracks in order
        res = save_album(search_client, api_client, artist="Bicep", album="Isles")
        self.assertEqual(res["status"], "added_to_playlist")
        self.assertEqual(res["playlist_name"], SAVED_ALBUMS_PLAYLIST_NAME)
        self.assertTrue(res["playlist_created"])
        self.assertEqual(res["playlist_privacy"], "PRIVATE")
        self.assertEqual(res["total_tracks"], 3)
        self.assertEqual(res["counts"], {"added": 3, "already_present": 0, "error": 0})
        self.assertEqual([t["video_id"] for t in res["tracks"]], ["v1", "v2", "v3"])
        self.assertEqual([t["status"] for t in res["tracks"]], ["added", "added", "added"])
        self.assertEqual(res["quota_units_spent"], 201)  # 1 list + 50 create + 150 inserts
        self.assertEqual(
            res["quota_breakdown"],
            {"playlists_list": 1, "playlists_insert": 50, "playlist_items_insert": 150},
        )
        self.assertFalse(res["quota_exceeded"])
        self.assertIn("Saved Albums", res["message"])
        self.assertNotIn("album saved to library", res["message"].lower())
        pid = res["playlist_id"]
        self.assertEqual(
            [t["videoId"] for t in api_client.playlists[pid]["tracks"]],
            ["v1", "v2", "v3"],
        )
        json.dumps(res)

        # Re-running is idempotent: skips all 3 tracks and spends only 2 read units
        rerun = save_album(search_client, api_client, artist="Bicep", album="Isles")
        self.assertEqual(rerun["status"], "already_in_playlist")
        self.assertFalse(rerun["playlist_created"])
        self.assertEqual(rerun["counts"], {"added": 0, "already_present": 3, "error": 0})
        self.assertEqual(rerun["quota_units_spent"], 2)

        # Ambiguous and unmatched albums spend 0 quota and never guess
        ambiguous = save_album(search_client, api_client, artist="Bicep", album="Isles Deluxe")
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.assertEqual(len(ambiguous["candidates"]), 2)
        self.assertEqual(ambiguous["quota_units_spent"], 0)

        unmatched = save_album(search_client, api_client, artist="Nobody", album="Missing Album")
        self.assertEqual(unmatched["status"], "unmatched")
        self.assertEqual(unmatched["quota_units_spent"], 0)

        # remove=True removes tracks from "Saved Albums"
        removed = save_album(search_client, api_client, artist="Bicep", album="Isles", remove=True)
        self.assertEqual(removed["status"], "removed_from_playlist")
        self.assertEqual(removed["counts"], {"removed": 3, "not_in_playlist": 0, "error": 0})
        self.assertEqual(removed["quota_units_spent"], 152)
        self.assertEqual(api_client.playlists[pid]["tracks"], [])

    def test_save_album_stops_loudly_on_mid_album_quota_exhaustion_and_reports_unplayable_tracks(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Bicep Isles", "albums"): [
                    {
                        "resultType": "album",
                        "title": "Isles",
                        "artists": [{"name": "Bicep"}],
                        "browseId": "MPREb_ISLES",
                    }
                ]
            },
            albums={
                "MPREb_ISLES": {
                    "title": "Isles",
                    "artists": [{"name": "Bicep"}],
                    "audioPlaylistId": "OLAK5uy_ISLES",
                    "tracks": [
                        {"trackNumber": 1, "videoId": "v1", "title": "Atlas"},
                        {"trackNumber": 2, "videoId": None, "title": "Unavailable Interlude"},
                        {"trackNumber": 3, "videoId": "v3", "title": "Apricots"},
                        {"trackNumber": 4, "videoId": "v4", "title": "Saku"},
                        {"trackNumber": 5, "videoId": "v5", "title": "Lido"},
                    ],
                }
            },
        )
        # Playlist already exists with v1; quota allows only 1 write (v3), then runs out on v4
        api_client = FakeDataAPIClient(
            playlists={
                "PL_SAVED_ALBUMS": {
                    "title": SAVED_ALBUMS_PLAYLIST_NAME,
                    "privacy": "PRIVATE",
                    "owned": True,
                    "tracks": [{"videoId": "v1", "setVideoId": "SET_1", "title": "Atlas"}],
                }
            },
            quota_limit_after_writes=1,
        )

        res = save_album(search_client, api_client, artist="Bicep", album="Isles")
        self.assertEqual(res["status"], "partial_quota_exceeded")
        self.assertTrue(res["quota_exceeded"])
        self.assertEqual(res["counts"], {"added": 1, "already_present": 1, "error": 3})
        self.assertEqual(
            [t["status"] for t in res["tracks"]],
            ["already_present", "error", "added", "error", "error"],
        )
        # Stopped immediately on v4: v5 was never sent to add_playlist_items
        self.assertEqual(
            api_client.add_calls,
            [("PL_SAVED_ALBUMS", ["v3"]), ("PL_SAVED_ALBUMS", ["v4"])],
        )
        self.assertIn("no playable videoId", res["tracks"][1]["error"])
        self.assertIn("quota", res["tracks"][3]["error"].lower())
        self.assertIn("Not attempted", res["tracks"][4]["error"])
        self.assertEqual(res["quota_units_spent"], 52)  # 1 list + 1 get + 50 for v3 (v4 failed with quotaExceeded)
        self.assertIn("Apricots", res["message"])
        self.assertIn("Stopped early", res["message"])
        json.dumps(res)

    def test_edit_playlist_add_remove_and_delete_confirmation_gate(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Hailee Steinfeld Starving", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_hailee",
                        "title": "Starving",
                        "artists": [{"name": "Hailee Steinfeld"}],
                    }
                ]
            }
        )
        api_client = FakeDataAPIClient(
            playlists={
                "PL_R2": {
                    "title": "Old R2 Title",
                    "description": "Original desc",
                    "privacy": "PRIVATE",
                    "owned": True,
                    "tracks": [{"videoId": "vid_existing", "setVideoId": "SET_1", "title": "Track 1"}],
                }
            }
        )

        # Rename preserves description and privacy
        edited = edit_playlist_metadata(
            api_client,
            playlist_name="Old R2 Title",
            title="Radio 2 New Music Playlist",
        )
        self.assertEqual(edited["title"], "Radio 2 New Music Playlist")
        self.assertEqual(edited["description"], "Original desc")
        self.assertEqual(edited["privacy"], "PRIVATE")

        # Append one matched track + one duplicate + one unmatched without replacing existing tracks
        added = add_to_playlist(
            search_client,
            api_client,
            playlist_name="Radio 2 New Music Playlist",
            video_ids=["vid_existing"],
            tracks=[
                {"artist": "Hailee Steinfeld", "title": "Starving"},
                {"artist": "Unknown", "title": "Missing"},
            ],
        )
        self.assertEqual(added["added_count"], 1)
        self.assertEqual(added["already_present_count"], 1)
        self.assertEqual(added["unmatched_count"], 1)
        self.assertEqual(
            [t["videoId"] for t in api_client.playlists["PL_R2"]["tracks"]],
            ["vid_existing", "vid_hailee"],
        )

        # Remove appended track
        removed = remove_from_playlist(
            search_client,
            api_client,
            playlist_id="PL_R2",
            tracks=[{"artist": "Hailee Steinfeld", "title": "Starving"}],
        )
        self.assertEqual(removed["removed_count"], 1)
        self.assertEqual(
            [t["videoId"] for t in api_client.playlists["PL_R2"]["tracks"]],
            ["vid_existing"],
        )

        # Destructive delete requires confirm=True
        preview_del = delete_playlist_safe(api_client, playlist_id="PL_R2", confirm=False)
        self.assertEqual(preview_del["status"], "confirmation_required")
        self.assertIn("PL_R2", api_client.playlists)

        confirmed_del = delete_playlist_safe(api_client, playlist_id="PL_R2", confirm=True)
        self.assertEqual(confirmed_del["status"], "deleted")
        self.assertNotIn("PL_R2", api_client.playlists)

    def test_get_library_routes_data_api_and_ytmusicapi_cleanly(self) -> None:
        api_client = FakeDataAPIClient(
            playlists={"PL_1": {"title": "Mix", "owned": True, "tracks": []}},
            subscriptions=[{"subscriptionId": "S1", "channelId": "UC1", "artist": "Bicep"}],
            liked_songs=[{"videoId": "v1", "title": "Glue", "channelTitle": "Bicep"}],
        )
        auth_client = FakeAuthYTMusicClient()
        auth_client.library_artists = [{"browseId": "UC1", "artist": "Bicep", "subscribers": "300K"}]

        auth_called = False

        def auth_factory() -> FakeAuthYTMusicClient:
            nonlocal auth_called
            auth_called = True
            return auth_client

        # Playlists, subscriptions, and liked_songs do NOT require ytmusicapi OAuth
        for kind in ("playlists", "subscriptions", "liked_songs"):
            res = get_library(api_client, auth_factory, kind=kind)
            self.assertEqual(res["count"], 1)
        self.assertFalse(auth_called)

        # Artists shelf uses ytmusicapi OAuth
        artists_res = get_library(api_client, auth_factory, kind="artists")
        self.assertTrue(auth_called)
        self.assertEqual(artists_res["items"][0]["name"], "Bicep")

    def test_get_artist_get_album_and_unsubscribe_confirmation_gate(self) -> None:
        search_client = FakeSearchClient(
            search_responses={
                ("Bicep", "artists"): [
                    {"resultType": "artist", "artist": "Bicep", "browseId": "UC_BICEP_BROWSE"}
                ],
                ("Bicep Isles", "albums"): [
                    {
                        "resultType": "album",
                        "title": "Isles",
                        "artists": [{"name": "Bicep"}],
                        "browseId": "MPREb_ISLES",
                    }
                ],
            },
            artists={
                "UC_BICEP_BROWSE": {
                    "name": "Bicep",
                    "channelId": "UC_BICEP_REAL",
                    "subscribers": "300K",
                    "songs": {"results": [{"videoId": "v_glue", "title": "Glue"}]},
                    "albums": {"results": [{"browseId": "MPREb_ISLES", "title": "Isles", "year": "2021"}]},
                }
            },
            albums={
                "MPREb_ISLES": {
                    "title": "Isles",
                    "artists": [{"name": "Bicep"}],
                    "year": "2021",
                    "audioPlaylistId": "OLAK5uy_ISLES",
                    "tracks": [{"videoId": "v_atlas", "title": "Atlas", "artists": [{"name": "Bicep"}]}],
                }
            },
        )
        artist_info = get_artist_details(search_client, artist_name="Bicep")
        self.assertEqual(artist_info["channel_id"], "UC_BICEP_REAL")
        self.assertEqual(artist_info["top_songs"][0]["video_id"], "v_glue")

        album_info = get_album_details(search_client, artist="Bicep", album="Isles")
        self.assertEqual(album_info["audio_playlist_id"], "OLAK5uy_ISLES")
        self.assertEqual(album_info["tracks"][0]["title"], "Atlas")

        api_client = FakeDataAPIClient(
            subscriptions=[{"subscriptionId": "SUB_BICEP", "channelId": "UC_BICEP_REAL", "artist": "Bicep"}]
        )
        preview = unsubscribe_artists(search_client, api_client, artists=["Bicep"], confirm=False)
        self.assertEqual(preview["status"], "confirmation_required")
        self.assertEqual(preview["counts"]["would_unsubscribe"], 1)
        self.assertEqual(api_client.unsubscribed_calls, [])

        confirmed = unsubscribe_artists(search_client, api_client, artists=["Bicep"], confirm=True)
        self.assertEqual(confirmed["counts"]["unsubscribed"], 1)
        self.assertEqual(api_client.unsubscribed_calls, ["SUB_BICEP"])
        json.dumps(confirmed)


class _DummyToken:
    def as_auth(self) -> str:
        return "Bearer fake-token"


class _DummyResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else json.dumps(payload)

    def json(self) -> dict[str, Any]:
        assert self._payload is not None
        return self._payload


class _DummySession:
    def __init__(self, responses: list[_DummyResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _DummyResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._responses.pop(0)


class TestYouTubeDataAPIV3Methods(unittest.TestCase):
    def test_subscribe_handles_duplicate_400_and_edit_playlist_preserves_fields(self) -> None:
        session = _DummySession(
            [
                _DummyResponse(
                    400,
                    {
                        "error": {
                            "message": "The subscription already exists.",
                            "errors": [{"reason": "subscriptionDuplicate"}],
                        }
                    },
                ),
                _DummyResponse(
                    200,
                    {
                        "items": [
                            {
                                "id": "PL_1",
                                "snippet": {"title": "Old", "description": "Keep me"},
                                "status": {"privacyStatus": "unlisted"},
                            }
                        ]
                    },
                ),
                _DummyResponse(
                    200,
                    {
                        "id": "PL_1",
                        "snippet": {"title": "New", "description": "Keep me"},
                        "status": {"privacyStatus": "unlisted"},
                    },
                ),
                _DummyResponse(204, None),
            ]
        )
        client = YouTubeDataPlaylistClient(_DummyToken(), session=session)  # type: ignore[arg-type]

        dup = client.subscribe_artist("UC_EXISTING")
        self.assertTrue(dup["alreadySubscribed"])

        edited = client.edit_playlist("PL_1", title="New")
        self.assertEqual(edited["title"], "New")
        self.assertEqual(edited["description"], "Keep me")
        self.assertEqual(edited["privacy"], "UNLISTED")
        put_body = session.calls[2]["json"]
        self.assertEqual(put_body["snippet"]["description"], "Keep me")

        self.assertEqual(client.rate_video("vid_1", "LIKE"), "STATUS_SUCCEEDED")
        self.assertEqual(session.calls[3]["params"], {"id": "vid_1", "rating": "like"})
        # 50 (400 dup POST) + 1 (GET playlists) + 50 (PUT playlists) + 50 (POST videos/rate)
        self.assertEqual(client.quota_units_used, 151)

    def test_quota_exceeded_raises_quota_error_and_tracks_units(self) -> None:
        session = _DummySession(
            [
                _DummyResponse(200, {"items": []}),
                _DummyResponse(200, {"id": "PL_NEW"}),
                _DummyResponse(
                    403,
                    {
                        "error": {
                            "message": "The request cannot be completed because you have exceeded your quota.",
                            "errors": [
                                {"reason": "quotaExceeded"},
                                {"reason": "forbidden"},
                            ],
                        }
                    },
                ),
            ]
        )
        client = YouTubeDataPlaylistClient(_DummyToken(), session=session)  # type: ignore[arg-type]

        self.assertEqual(client.get_library_playlists(), [])
        self.assertEqual(client.quota_units_used, 1)

        pid = client.create_playlist("Saved Albums", "desc", privacy_status="PRIVATE")
        self.assertEqual(pid, "PL_NEW")
        self.assertEqual(client.quota_units_used, 51)

        with self.assertRaises(YTMusicQuotaError) as ctx:
            client.add_playlist_items("PL_NEW", ["vid_1"])
        self.assertIsInstance(ctx.exception, YTMusicSyncError)
        # Rejected quotaExceeded call does not increment quota_units_used
        self.assertEqual(client.quota_units_used, 51)


if __name__ == "__main__":
    unittest.main()
