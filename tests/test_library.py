"""Offline unit tests for YouTube Music library, catalog, and playlist tools."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError
from ytmusicapi.models.content.enums import LikeStatus

import mcp_server
from sixmusic.library import (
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
    ) -> None:
        self.subscriptions = list(subscriptions or [])
        self.playlists = dict(playlists or {})
        self.liked_songs = list(liked_songs or [])
        self.subscribed_calls: list[str] = []
        self.unsubscribed_calls: list[str] = []
        self.rated_videos: list[tuple[str, str]] = []
        self.deleted_playlists: list[str] = []
        self._next_sub_id = 100
        self._next_set_id = 100

    def get_library_subscriptions(
        self, limit: int | None = 50, order: str | None = None
    ) -> list[dict[str, Any]]:
        subs = list(self.subscriptions)
        if order in {"alphabetical", "a_to_z"}:
            subs.sort(key=lambda s: str(s.get("artist", "")).lower())
        elif order == "z_to_a":
            subs.sort(key=lambda s: str(s.get("artist", "")).lower(), reverse=True)
        return subs if limit is None else subs[:limit]

    def subscribe_artist(self, channel_id: str) -> dict[str, Any]:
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
        self.unsubscribed_calls.append(subscription_id)
        self.subscriptions = [s for s in self.subscriptions if s.get("subscriptionId") != subscription_id]
        return "STATUS_SUCCEEDED"

    def rate_video(self, video_id: str, rating: str) -> str:
        self.rated_videos.append((video_id, rating))
        return "STATUS_SUCCEEDED"

    def get_liked_songs(self, limit: int | None = 50) -> list[dict[str, Any]]:
        return self.liked_songs if limit is None else self.liked_songs[:limit]

    def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]:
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

    def get_playlist(self, playlistId: str, limit: int | None = 100) -> dict[str, Any]:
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
        for vid in videoIds or []:
            self._next_set_id += 1
            p.setdefault("tracks", []).append(
                {"videoId": vid, "setVideoId": f"SET_{self._next_set_id}", "title": vid}
            )
        return {"status": "STATUS_SUCCEEDED"}

    def remove_playlist_items(self, playlistId: str, videos: list[dict[str, Any]]) -> str:
        p = self.playlists[playlistId]
        remove_set_ids = {v["setVideoId"] for v in videos}
        p["tracks"] = [t for t in p.get("tracks", []) if t.get("setVideoId") not in remove_set_ids]
        return "STATUS_SUCCEEDED"

    def delete_playlist(self, playlistId: str) -> str:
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
        self.assertEqual(api_client.rated_videos, [("vid_ff1", "LIKE")])

        unmatched = rate_song(search_client, api_client, artist="Nobody", title="Nothing", rating="LIKE")
        self.assertEqual(unmatched["status"], "unmatched")

        direct = rate_song(search_client, api_client, video_id="vid_direct", rating="INDIFFERENT")
        self.assertEqual(direct["status"], "rated")
        self.assertEqual(api_client.rated_videos[-1], ("vid_direct", "INDIFFERENT"))

    def test_save_song_to_library_uses_feedback_tokens_and_checks_existing(self) -> None:
        auth_client = FakeAuthYTMusicClient(
            search_responses={
                ("Erika de Casier Whispers", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_whispers",
                        "title": "Whispers",
                        "artists": [{"name": "Erika de Casier"}],
                        "inLibrary": False,
                        "feedbackTokens": {"add": "TOK_ADD_1", "remove": "TOK_REM_1"},
                    }
                ]
            }
        )
        saved = save_song_to_library(auth_client, artist="Erika de Casier", title="Whispers")
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(auth_client.library_edits, [["TOK_ADD_1"]])

        # When already in library, adding is a no-op
        auth_client.search_responses[("Erika de Casier Whispers", "songs")][0]["inLibrary"] = True
        already = save_song_to_library(auth_client, artist="Erika de Casier", title="Whispers")
        self.assertEqual(already["status"], "already_in_library")
        self.assertEqual(len(auth_client.library_edits), 1)

        removed = save_song_to_library(auth_client, artist="Erika de Casier", title="Whispers", remove=True)
        self.assertEqual(removed["status"], "removed")
        self.assertEqual(auth_client.library_edits[-1], ["TOK_REM_1"])

    def test_save_album_resolves_strictly_and_rates_audio_playlist(self) -> None:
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
                ]
            },
            albums={
                "MPREb_ISLES": {
                    "title": "Isles",
                    "artists": [{"name": "Bicep"}],
                    "year": "2021",
                    "audioPlaylistId": "OLAK5uy_ISLES",
                    "tracks": [{"videoId": "v1", "title": "Atlas"}],
                }
            },
        )
        auth_client = FakeAuthYTMusicClient()

        res = save_album(search_client, auth_client, artist="Bicep", album="Isles")
        self.assertEqual(res["status"], "saved")
        self.assertEqual(res["audio_playlist_id"], "OLAK5uy_ISLES")
        self.assertEqual(auth_client.rated_playlists, [("OLAK5uy_ISLES", LikeStatus.LIKE)])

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


if __name__ == "__main__":
    unittest.main()
