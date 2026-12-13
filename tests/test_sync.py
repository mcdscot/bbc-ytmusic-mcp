"""Unit tests for playlist synchronisation, idempotency, YouTube Data API v3 client, and OAuth error handling."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ytmusicapi.exceptions import YTMusicServerError

import main as cli_main
from sixmusic.models import (
    BBCPlaylist,
    Track,
    YTMusicConfigError,
    YTMusicOAuthError,
    YTMusicSyncError,
)
from sixmusic.sync import format_sync_summary, sync_sixmusic_playlist
from sixmusic.ytmusic_client import (
    YouTubeDataPlaylistClient,
    create_playlist_client,
    create_ytmusic_client,
    load_refreshing_token,
    sync_playlist,
)


class InMemoryYTMusicClient:
    """Offline mock of ytmusicapi.YTMusic covering search and playlist CRUD."""

    def __init__(
        self,
        search_map: dict[tuple[str, str | None], list[dict[str, Any]]],
        *,
        existing_playlists: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.search_map = search_map
        self.playlists: dict[str, dict[str, Any]] = existing_playlists or {}
        self.created_calls: list[dict[str, Any]] = []
        self.added_calls: list[tuple[str, list[str]]] = []
        self.removed_calls: list[tuple[str, list[dict[str, Any]]]] = []
        self._next_set_id = 1

    def search(
        self,
        query: str,
        filter: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        return self.search_map.get((query, filter), [])

    def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]:
        return [
            {
                "playlistId": pid,
                "title": pdata["title"],
                "owned": pdata.get("owned", True),
            }
            for pid, pdata in self.playlists.items()
        ]

    def create_playlist(
        self,
        title: str,
        description: str,
        privacy_status: str = "PRIVATE",
        video_ids: list[str] | None = None,
        source_playlist: str | None = None,
    ) -> str:
        pid = f"PL_{len(self.playlists) + 1}"
        self.created_calls.append(
            {
                "title": title,
                "description": description,
                "privacy_status": privacy_status,
                "video_ids": list(video_ids) if video_ids else [],
            }
        )
        tracks = []
        for vid in video_ids or []:
            tracks.append({"videoId": vid, "setVideoId": f"SET_{self._next_set_id}"})
            self._next_set_id += 1
        self.playlists[pid] = {
            "title": title,
            "description": description,
            "privacy": privacy_status,
            "owned": True,
            "tracks": tracks,
        }
        return pid

    def get_playlist(
        self,
        playlistId: str,
        limit: int | None = 100,
        related: bool = False,
        suggestions_limit: int = 0,
    ) -> dict[str, Any]:
        return {
            "id": playlistId,
            "title": self.playlists[playlistId]["title"],
            "tracks": list(self.playlists[playlistId]["tracks"]),
        }

    def add_playlist_items(
        self,
        playlistId: str,
        videoIds: list[str] | None = None,
        source_playlist: str | None = None,
        duplicates: bool = False,
    ) -> dict[str, Any]:
        ids = list(videoIds or [])
        self.added_calls.append((playlistId, ids))
        for vid in ids:
            self.playlists[playlistId]["tracks"].append(
                {"videoId": vid, "setVideoId": f"SET_{self._next_set_id}"}
            )
            self._next_set_id += 1
        return {"status": "STATUS_SUCCEEDED", "playlistEditResults": []}

    def remove_playlist_items(
        self,
        playlistId: str,
        videos: list[dict[str, Any]],
    ) -> str:
        self.removed_calls.append((playlistId, list(videos)))
        remove_set_ids = {v["setVideoId"] for v in videos}
        self.playlists[playlistId]["tracks"] = [
            t
            for t in self.playlists[playlistId]["tracks"]
            if t["setVideoId"] not in remove_set_ids
        ]
        return "STATUS_SUCCEEDED"


class FakeToken:
    def __init__(self, auth_header: str = "Bearer fake-token") -> None:
        self._auth_header = auth_header

    def as_auth(self) -> str:
        return self._auth_header


class FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else json.dumps(payload)

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("empty response")
        return self._payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> FakeResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "json": json,
                "headers": headers,
            }
        )
        return self._responses.pop(0)


class TestPlaylistSync(unittest.TestCase):
    def _sample_bbc_playlist(self) -> BBCPlaylist:
        return BBCPlaylist(
            raw_date_range="7 - 13 December 2026",
            short_date_range="7-13 Dec 2026",
            tracks=(
                Track(artist="Shygirl", title="Eternal", list_tier="A", is_new=True),
                Track(artist="Blondie", title="Come Back Home", list_tier="B", is_new=True),
                Track(artist="Spanish Horses", title="City I Believe", list_tier="C"),
            ),
        )

    def _sample_search_map(self) -> dict[tuple[str, str | None], list[dict[str, Any]]]:
        return {
            ("Shygirl Eternal", "songs"): [
                {
                    "resultType": "song",
                    "videoId": "vid_a1",
                    "title": "Eternal",
                    "artists": [{"name": "Shygirl"}],
                }
            ],
            ("Blondie Come Back Home", "songs"): [
                {
                    "resultType": "song",
                    "videoId": "vid_b1",
                    "title": "Come Back Home",
                    "artists": [{"name": "Blondie"}],
                }
            ],
            ("Spanish Horses City I Believe", "songs"): [],
            ("Spanish Horses City I Believe", None): [],
        }

    def test_creates_private_playlist_and_rerun_is_idempotent(self) -> None:
        playlist = self._sample_bbc_playlist()
        yt = InMemoryYTMusicClient(self._sample_search_map())

        first = sync_sixmusic_playlist(yt=yt, bbc_playlist=playlist)
        self.assertTrue(first.created)
        self.assertEqual(first.playlist_name, "6 Music Playlist - 7-13 Dec 2026")
        self.assertEqual(first.tracks_added, 2)
        self.assertEqual(first.tracks_removed, 0)
        self.assertEqual(len(first.unmatched), 1)
        self.assertEqual(first.unmatched[0].display_name, "Spanish Horses - City I Believe")

        self.assertEqual(len(yt.created_calls), 1)
        self.assertEqual(yt.created_calls[0]["privacy_status"], "PRIVATE")
        self.assertEqual(yt.created_calls[0]["video_ids"], ["vid_a1", "vid_b1"])

        # Re-run in the same week: no duplicate playlist and no duplicate tracks.
        second = sync_sixmusic_playlist(yt=yt, bbc_playlist=playlist)
        self.assertFalse(second.created)
        self.assertEqual(second.playlist_id, first.playlist_id)
        self.assertEqual(second.tracks_added, 0)
        self.assertEqual(second.tracks_removed, 0)
        self.assertEqual(len(yt.playlists), 1)
        self.assertEqual(len(yt.added_calls), 0)
        self.assertEqual(len(yt.removed_calls), 0)

        summary_text = format_sync_summary(first)
        self.assertIn("6 Music Playlist - 7-13 Dec 2026", summary_text)
        self.assertIn("A List: 1, B List: 1, C List: 1", summary_text)
        self.assertIn("Spanish Horses - City I Believe", summary_text)

    def test_updates_existing_playlist_adding_missing_and_removing_stale(self) -> None:
        playlist = self._sample_bbc_playlist()
        existing = {
            "PL_EXISTING": {
                "title": "6 Music Playlist - 7-13 Dec 2026",
                "owned": True,
                "tracks": [
                    {"videoId": "vid_a1", "setVideoId": "SET_KEEP"},
                    {"videoId": "vid_stale", "setVideoId": "SET_REMOVE"},
                ],
            }
        }
        yt = InMemoryYTMusicClient(self._sample_search_map(), existing_playlists=existing)

        result = sync_sixmusic_playlist(yt=yt, bbc_playlist=playlist)
        self.assertFalse(result.created)
        self.assertEqual(result.playlist_id, "PL_EXISTING")
        self.assertEqual(result.tracks_added, 1)
        self.assertEqual(result.tracks_removed, 1)
        self.assertEqual(
            [t["videoId"] for t in yt.playlists["PL_EXISTING"]["tracks"]],
            ["vid_a1", "vid_b1"],
        )

    def test_playlist_name_override_for_preview_and_idempotent_sync(self) -> None:
        playlist = self._sample_bbc_playlist()
        yt = InMemoryYTMusicClient(self._sample_search_map())

        preview = sync_sixmusic_playlist(
            yt=yt,
            bbc_playlist=playlist,
            playlist_name="Radio 2 New Music Playlist",
            dry_run=True,
        )
        self.assertTrue(preview.dry_run)
        self.assertEqual(preview.playlist_name, "Radio 2 New Music Playlist")
        self.assertEqual(len(yt.playlists), 0)

        created = sync_sixmusic_playlist(
            yt=yt,
            bbc_playlist=playlist,
            playlist_name="Radio 2 New Music Playlist",
        )
        self.assertTrue(created.created)
        self.assertEqual(created.playlist_name, "Radio 2 New Music Playlist")
        self.assertEqual(yt.created_calls[0]["title"], "Radio 2 New Music Playlist")

        rerun = sync_sixmusic_playlist(
            yt=yt,
            bbc_playlist=playlist,
            playlist_name="Radio 2 New Music Playlist",
        )
        self.assertFalse(rerun.created)
        self.assertEqual(rerun.playlist_id, created.playlist_id)
        self.assertEqual(rerun.tracks_added, 0)
        self.assertEqual(rerun.tracks_removed, 0)
        self.assertEqual(len(yt.playlists), 1)

    def test_sync_playlist_enforces_exact_order_on_update(self) -> None:
        existing = {
            "PL_ORDER": {
                "title": "Custom Mix",
                "owned": True,
                "tracks": [
                    {"videoId": "vid_b", "setVideoId": "SET_1"},
                    {"videoId": "vid_a", "setVideoId": "SET_2"},
                ],
            }
        }
        yt = InMemoryYTMusicClient({}, existing_playlists=existing)

        result = sync_playlist(
            yt,
            title="Custom Mix",
            description="Ordered",
            video_ids=["vid_a", "vid_b", "vid_c"],
        )
        self.assertFalse(result.created)
        self.assertEqual(result.playlist_id, "PL_ORDER")
        self.assertEqual(result.tracks_removed, 2)
        self.assertEqual(result.tracks_added, 3)
        self.assertEqual(
            [t["videoId"] for t in yt.playlists["PL_ORDER"]["tracks"]],
            ["vid_a", "vid_b", "vid_c"],
        )

    def test_translates_oauth_http_400_invalid_argument_cleanly(self) -> None:
        class BrokenOAuthClient(InMemoryYTMusicClient):
            def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]:
                raise YTMusicServerError(
                    "Server returned HTTP 400: Bad Request.\nRequest contains an invalid argument."
                )

        yt = BrokenOAuthClient(self._sample_search_map())
        with self.assertRaises(YTMusicOAuthError) as ctx:
            sync_sixmusic_playlist(yt=yt, bbc_playlist=self._sample_bbc_playlist())

        self.assertIn("400", str(ctx.exception))
        self.assertIn("invalid argument", str(ctx.exception).lower())

    def test_missing_env_vars_raises_clear_config_error(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(YTMusicConfigError) as ctx:
                create_playlist_client()
            self.assertIn("YTMUSIC_CLIENT_ID", str(ctx.exception))
            self.assertIn("YTMUSIC_CLIENT_SECRET", str(ctx.exception))

            with self.assertRaises(YTMusicConfigError):
                create_ytmusic_client()

    def test_load_refreshing_token_ignores_extra_oauth_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            oauth_file = Path(tmp_dir) / "oauth.json"
            oauth_file.write_text(
                json.dumps(
                    {
                        "scope": "https://www.googleapis.com/auth/youtube",
                        "token_type": "Bearer",
                        "access_token": "tok_access",
                        "refresh_token": "tok_refresh",
                        "expires_at": int(time.time()) + 3600,
                        "expires_in": 3600,
                        "refresh_token_expires_in": 604800,
                    }
                ),
                encoding="utf-8",
            )
            token = load_refreshing_token(
                oauth_path=oauth_file,
                client_id="fake-client-id",
                client_secret="fake-client-secret",
            )
            self.assertEqual(token.as_auth(), "Bearer tok_access")

    def test_load_refreshing_token_from_oauth_json_env_var(self) -> None:
        raw_oauth = json.dumps(
            {
                "scope": "https://www.googleapis.com/auth/youtube",
                "token_type": "Bearer",
                "access_token": "tok_env_access",
                "refresh_token": "tok_env_refresh",
                "expires_at": int(time.time()) + 3600,
                "expires_in": 3600,
                "refresh_token_expires_in": 604800,
            }
        )
        with patch.dict(
            os.environ,
            {
                "YTMUSIC_CLIENT_ID": "env-client-id",
                "YTMUSIC_CLIENT_SECRET": "env-client-secret",
                "YTMUSIC_OAUTH_JSON": raw_oauth,
            },
            clear=True,
        ):
            token = load_refreshing_token()
            self.assertEqual(token.as_auth(), "Bearer tok_env_access")
            self.assertIsNone(token.local_cache)

    def test_youtube_data_api_creates_private_playlist_and_inserts_tracks_in_order(self) -> None:
        session = FakeSession(
            [
                # GET playlists?mine=true (empty)
                FakeResponse(200, {"items": []}),
                # POST playlists
                FakeResponse(200, {"id": "PL_NEW_123"}),
                # POST playlistItems for vid_a1
                FakeResponse(200, {"id": "ITEM_1"}),
                # POST playlistItems for vid_b1
                FakeResponse(200, {"id": "ITEM_2"}),
            ]
        )
        client = YouTubeDataPlaylistClient(FakeToken(), session=session)  # type: ignore[arg-type]

        result = sync_playlist(
            client,
            title="6 Music Playlist - 7-13 Dec 2026",
            description="BBC Radio 6 Music Playlist",
            video_ids=["vid_a1", "vid_b1"],
            privacy_status="PRIVATE",
        )

        self.assertTrue(result.created)
        self.assertEqual(result.playlist_id, "PL_NEW_123")
        self.assertEqual(result.tracks_added, 2)
        self.assertEqual(result.tracks_removed, 0)

        self.assertEqual(session.requests[1]["method"], "POST")
        self.assertEqual(session.requests[1]["json"]["status"]["privacyStatus"], "private")
        self.assertEqual(
            session.requests[2]["json"]["snippet"]["resourceId"]["videoId"],
            "vid_a1",
        )
        self.assertEqual(
            session.requests[3]["json"]["snippet"]["resourceId"]["videoId"],
            "vid_b1",
        )
        self.assertEqual(session.requests[1]["headers"]["Authorization"], "Bearer fake-token")

    def test_youtube_data_api_updates_existing_playlist_with_pagination(self) -> None:
        session = FakeSession(
            [
                # GET playlists page 1
                FakeResponse(
                    200,
                    {
                        "items": [{"id": "PL_OTHER", "snippet": {"title": "Other Playlist"}}],
                        "nextPageToken": "PAGE_2",
                    },
                ),
                # GET playlists page 2
                FakeResponse(
                    200,
                    {
                        "items": [
                            {
                                "id": "PL_WEEK",
                                "snippet": {"title": "6 Music Playlist - 7-13 Dec 2026"},
                            }
                        ]
                    },
                ),
                # GET playlistItems for PL_WEEK
                FakeResponse(
                    200,
                    {
                        "items": [
                            {
                                "id": "ITEM_KEEP",
                                "contentDetails": {"videoId": "vid_a1"},
                                "snippet": {"title": "Eternal"},
                            },
                            {
                                "id": "ITEM_STALE",
                                "contentDetails": {"videoId": "vid_old"},
                                "snippet": {"title": "Old Track"},
                            },
                        ]
                    },
                ),
                # DELETE stale item
                FakeResponse(204, None),
                # POST missing item vid_b1
                FakeResponse(200, {"id": "ITEM_NEW"}),
            ]
        )
        client = YouTubeDataPlaylistClient(FakeToken(), session=session)  # type: ignore[arg-type]

        result = sync_playlist(
            client,
            title="6 Music Playlist - 7-13 Dec 2026",
            description="BBC Radio 6 Music Playlist",
            video_ids=["vid_a1", "vid_b1"],
        )

        self.assertFalse(result.created)
        self.assertEqual(result.playlist_id, "PL_WEEK")
        self.assertEqual(result.tracks_added, 1)
        self.assertEqual(result.tracks_removed, 1)
        self.assertEqual(session.requests[3]["method"], "DELETE")
        self.assertEqual(session.requests[3]["params"], {"id": "ITEM_STALE"})
        self.assertEqual(
            session.requests[4]["json"]["snippet"]["resourceId"]["videoId"],
            "vid_b1",
        )

    def test_youtube_data_api_error_translation(self) -> None:
        # accessNotConfigured -> YTMusicOAuthError telling user to enable YouTube Data API v3
        session_disabled = FakeSession(
            [
                FakeResponse(
                    403,
                    {
                        "error": {
                            "message": "YouTube Data API v3 has not been used in project 123.",
                            "errors": [{"reason": "accessNotConfigured"}],
                        }
                    },
                )
            ]
        )
        client_disabled = YouTubeDataPlaylistClient(FakeToken(), session=session_disabled)  # type: ignore[arg-type]
        with self.assertRaises(YTMusicOAuthError) as ctx:
            client_disabled.get_library_playlists()
        self.assertIn("YouTube Data API v3", str(ctx.exception))

        # quotaExceeded -> YTMusicSyncError
        session_quota = FakeSession(
            [
                FakeResponse(
                    403,
                    {
                        "error": {
                            "message": "The request cannot be completed because you have exceeded your quota.",
                            "errors": [{"reason": "quotaExceeded"}],
                        }
                    },
                )
            ]
        )
        client_quota = YouTubeDataPlaylistClient(FakeToken(), session=session_quota)  # type: ignore[arg-type]
        with self.assertRaises(YTMusicSyncError) as ctx_quota:
            client_quota.get_library_playlists()
        self.assertIn("quota", str(ctx_quota.exception).lower())

    def test_add_playlist_items_handles_409_transient_and_already_present(self) -> None:
        sleeps: list[float] = []
        session = FakeSession(
            [
                # vid_1 hits transient 409 right after playlist creation
                FakeResponse(
                    409,
                    {
                        "error": {
                            "message": "Requested entity already exists.",
                            "errors": [{"reason": "SERVICE_UNAVAILABLE"}],
                        }
                    },
                ),
                # Check playlistItems?videoId=vid_1 -> not present yet
                FakeResponse(200, {"items": []}),
                # Retry succeeds
                FakeResponse(200, {"id": "ITEM_1"}),
                # vid_2 hits 409 and IS already present in playlist
                FakeResponse(
                    409,
                    {
                        "error": {
                            "message": "Requested entity already exists.",
                            "errors": [{"reason": "alreadyExists"}],
                        }
                    },
                ),
                # Check playlistItems?videoId=vid_2 -> already present!
                FakeResponse(200, {"items": [{"id": "ITEM_2_EXISTING"}]}),
                # vid_3 hits transient 503 then succeeds
                FakeResponse(503, {"error": {"message": "Backend Error"}}),
                FakeResponse(200, {"id": "ITEM_3"}),
            ]
        )
        client = YouTubeDataPlaylistClient(
            FakeToken(),  # type: ignore[arg-type]
            session=session,  # type: ignore[arg-type]
            sleep_fn=sleeps.append,
        )

        result = client.add_playlist_items("PL_NEW", ["vid_1", "vid_2", "vid_3"])
        self.assertEqual(result["status"], "STATUS_SUCCEEDED")
        self.assertEqual(len(result["playlistEditResults"]), 3)
        self.assertFalse(result["playlistEditResults"][0]["alreadyPresent"])
        self.assertTrue(result["playlistEditResults"][1]["alreadyPresent"])
        self.assertFalse(result["playlistEditResults"][2]["alreadyPresent"])
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_cli_handles_oauth_error_without_traceback(self) -> None:
        with patch(
            "main.sync_sixmusic_playlist",
            side_effect=YTMusicOAuthError("HTTP 400 invalid argument from YouTube Music"),
        ):
            with patch("sys.stderr") as mock_stderr:
                exit_code = cli_main.main([])
                self.assertEqual(exit_code, 1)
                written = "".join(call.args[0] for call in mock_stderr.write.call_args_list)
                self.assertIn("YouTube Music OAuth error", written)
                self.assertNotIn("Traceback", written)


if __name__ == "__main__":
    unittest.main()
