"""Offline unit tests for the MCP server wrapper."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

import mcp_server
from sixmusic.models import (
    BBCParseError,
    BBCPlaylist,
    MatchedTrack,
    SyncResult,
    Track,
    YTMusicConfigError,
    YTMusicOAuthError,
)
from tests.test_sync import InMemoryYTMusicClient


class TestMCPServerTools(unittest.TestCase):
    def _sample_playlist(self) -> BBCPlaylist:
        return BBCPlaylist(
            raw_date_range="7 - 13 December 2026",
            short_date_range="7-13 Dec 2026",
            tracks=(
                Track(artist="Shygirl", title="Eternal", list_tier="A", is_new=True),
                Track(artist="Dermot Henry", title="Pilots Licence", list_tier="A", is_moved=True),
                Track(artist="Spanish Horses", title="City I Believe", list_tier="C"),
            ),
        )

    def _sample_sync_result(self, *, dry_run: bool = False) -> SyncResult:
        playlist = self._sample_playlist()
        matched_a = MatchedTrack(
            track=playlist.tracks[0],
            video_id="vid_a1",
            ytm_title="Eternal",
            ytm_artists=("Shygirl",),
            result_type="song",
            used_fallback=False,
        )
        return SyncResult(
            bbc_playlist=playlist,
            playlist_name=playlist.playlist_name,
            playlist_id=None if dry_run else "PL_123",
            created=not dry_run,
            matched=(matched_a,),
            unmatched=(playlist.tracks[1], playlist.tracks[2]),
            tracks_added=0 if dry_run else 1,
            tracks_removed=0,
            dry_run=dry_run,
        )

    def test_lists_all_registered_mcp_tools(self) -> None:
        tools = asyncio.run(mcp_server.mcp.list_tools())
        names = {tool.name for tool in tools}
        self.assertEqual(
            names,
            {
                "get_bbc_6music_playlist",
                "match_track_on_ytmusic",
                "preview_sixmusic_sync",
                "sync_sixmusic_to_ytmusic",
                "create_playlist",
                "get_playlist",
                "save_artists",
                "get_library_subscriptions",
                "search_ytmusic",
                "rate_song",
                "save_song_to_library",
                "save_album",
                "edit_playlist",
                "get_library",
                "add_to_playlist",
                "remove_from_playlist",
                "get_artist",
                "get_album",
                "delete_playlist",
                "unsubscribe_artists",
            },
        )
        destructive = {
            t.name for t in tools if t.annotations and t.annotations.destructive_hint is True
        }
        self.assertEqual(destructive, {"delete_playlist", "unsubscribe_artists"})

    def test_get_bbc_6music_playlist_returns_structured_payload(self) -> None:
        with patch("mcp_server.fetch_bbc_playlist", return_value=self._sample_playlist()):
            data = mcp_server.get_bbc_6music_playlist()

        self.assertEqual(data["playlist_name"], "6 Music Playlist - 7-13 Dec 2026")
        self.assertEqual(data["total_tracks"], 3)
        self.assertEqual(data["counts_by_tier"], {"A": 2, "B": 0, "C": 1})
        self.assertEqual(data["new_count"], 1)
        self.assertEqual(data["moved_count"], 1)
        self.assertEqual(len(data["tracks"]), 3)
        # Ensure output is strictly JSON-serializable.
        json.dumps(data)

    def test_match_track_on_ytmusic_matched_and_unmatched(self) -> None:
        fake_match = MatchedTrack(
            track=Track(artist="Shygirl", title="Eternal", list_tier="A"),
            video_id="vid_a1",
            ytm_title="Eternal",
            ytm_artists=("Shygirl",),
            result_type="song",
            used_fallback=False,
        )
        with patch("mcp_server.create_search_client", return_value=object()):
            with patch("mcp_server.match_track", return_value=fake_match):
                found = mcp_server.match_track_on_ytmusic("Shygirl", "Eternal")
                self.assertTrue(found["matched"])
                self.assertEqual(found["match"]["video_id"], "vid_a1")

            with patch("mcp_server.match_track", return_value=None):
                missing = mcp_server.match_track_on_ytmusic("Unknown", "Song")
                self.assertFalse(missing["matched"])
                self.assertIsNone(missing["match"])

        with self.assertRaises(ToolError):
            mcp_server.match_track_on_ytmusic("   ", "Eternal")

    def test_preview_and_sync_tools_return_structured_results_and_playlist_name_override(self) -> None:
        with patch(
            "mcp_server.sync_sixmusic_playlist",
            return_value=self._sample_sync_result(dry_run=True),
        ) as mock_preview:
            preview = mcp_server.preview_sixmusic_sync(
                bbc_url="https://www.bbc.co.uk/programmes/articles/r2",
                playlist_name="Radio 2 New Music Playlist",
            )
            mock_preview.assert_called_once_with(
                bbc_url="https://www.bbc.co.uk/programmes/articles/r2",
                playlist_name="Radio 2 New Music Playlist",
                dry_run=True,
            )
            self.assertTrue(preview["dry_run"])
            self.assertIsNone(preview["playlist_id"])
            self.assertEqual(preview["matched_count"], 1)
            self.assertEqual(preview["unmatched_count"], 2)

        with patch(
            "mcp_server.sync_sixmusic_playlist",
            return_value=self._sample_sync_result(dry_run=False),
        ) as mock_sync:
            synced = mcp_server.sync_sixmusic_to_ytmusic(
                playlist_name="Radio 2 New Music Playlist",
            )
            mock_sync.assert_called_once()
            self.assertEqual(
                mock_sync.call_args.kwargs["playlist_name"],
                "Radio 2 New Music Playlist",
            )
            self.assertFalse(synced["dry_run"])
            self.assertTrue(synced["created"])
            self.assertEqual(synced["playlist_id"], "PL_123")
            self.assertEqual(synced["tracks_added"], 1)
            self.assertIn("6 Music Playlist - 7-13 Dec 2026", synced["summary"])

    def test_create_playlist_tool_creates_and_updates_in_place_without_duplicating(self) -> None:
        yt = InMemoryYTMusicClient({})
        with patch("mcp_server.create_playlist_client", return_value=yt):
            created = mcp_server.create_playlist(
                name="My Custom Mix",
                video_ids=["vid_1", "vid_2"],
                description="Hand-picked tracks",
                privacy="UNLISTED",
            )
            self.assertTrue(created["created"])
            self.assertEqual(created["status"], "created")
            self.assertEqual(created["privacy"], "UNLISTED")
            self.assertEqual(created["tracks_added"], 2)
            self.assertEqual(created["tracks_removed"], 0)
            self.assertEqual(yt.created_calls[0]["privacy_status"], "UNLISTED")

            # Re-run with same name and updated order: updates in place, no duplicate playlist.
            updated = mcp_server.create_playlist(
                name="My Custom Mix",
                video_ids=["vid_2", "vid_3"],
            )
            self.assertFalse(updated["created"])
            self.assertEqual(updated["status"], "updated")
            self.assertEqual(updated["playlist_id"], created["playlist_id"])
            self.assertEqual(len(yt.playlists), 1)
            self.assertEqual(
                [t["videoId"] for t in yt.playlists[created["playlist_id"]]["tracks"]],
                ["vid_2", "vid_3"],
            )

    def test_create_playlist_missing_oauth_raises_clear_tool_error(self) -> None:
        with patch(
            "mcp_server.create_playlist_client",
            side_effect=YTMusicConfigError("Missing required environment variable(s): YTMUSIC_CLIENT_ID."),
        ):
            with self.assertRaises(ToolError) as ctx:
                mcp_server.create_playlist(name="Test", video_ids=["vid_1"])
            self.assertIn("Missing YouTube OAuth configuration", str(ctx.exception))
            self.assertIn("YTMUSIC_CLIENT_ID", str(ctx.exception))

    def test_get_playlist_tool_reads_by_name_and_id(self) -> None:
        yt = InMemoryYTMusicClient(
            {},
            existing_playlists={
                "PL_R2": {
                    "title": "Radio 2 New Music Playlist",
                    "owned": True,
                    "tracks": [
                        {"videoId": "vid_1", "setVideoId": "S1", "title": "Cool You Down"},
                        {"videoId": "vid_2", "setVideoId": "S2", "title": "crushed"},
                    ],
                }
            },
        )
        with patch("mcp_server.create_playlist_client", return_value=yt):
            by_name = mcp_server.get_playlist(playlist_name="Radio 2 New Music Playlist")
            self.assertEqual(by_name["playlist_id"], "PL_R2")
            self.assertEqual(by_name["track_count"], 2)
            self.assertEqual(by_name["tracks"][0]["video_id"], "vid_1")

            by_id = mcp_server.get_playlist(playlist_id="PL_R2")
            self.assertEqual(by_id["track_count"], 2)

            with self.assertRaises(ToolError):
                mcp_server.get_playlist(playlist_name="Does Not Exist")

    def test_save_album_and_save_song_mcp_tools_use_data_api_never_ytmusic_oauth(self) -> None:
        from tests.test_library import FakeDataAPIClient, FakeSearchClient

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
                ("Erika de Casier Whispers", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_whispers",
                        "title": "Whispers",
                        "artists": [{"name": "Erika de Casier"}],
                    }
                ],
            },
            albums={
                "MPREb_ISLES": {
                    "title": "Isles",
                    "artists": [{"name": "Bicep"}],
                    "year": "2021",
                    "audioPlaylistId": "OLAK5uy_ISLES",
                    "tracks": [
                        {"videoId": "v_atlas", "title": "Atlas"},
                        {"videoId": "v_apricots", "title": "Apricots"},
                    ],
                }
            },
        )
        api_client = FakeDataAPIClient()

        with (
            patch("mcp_server.create_search_client", return_value=search_client),
            patch("mcp_server.create_playlist_client", return_value=api_client),
            patch(
                "mcp_server.create_ytmusic_client",
                side_effect=AssertionError("Write tools must never call create_ytmusic_client"),
            ),
        ):
            album_res = mcp_server.save_album(artist="Bicep", album="Isles")
            self.assertEqual(album_res["status"], "added_to_playlist")
            self.assertEqual(album_res["playlist_name"], "Saved Albums")
            self.assertEqual(album_res["counts"]["added"], 2)
            self.assertEqual(album_res["quota_units_spent"], 151)
            json.dumps(album_res)

            song_res = mcp_server.save_song_to_library(artist="Erika de Casier", title="Whispers")
            self.assertEqual(song_res["status"], "added_to_playlist")
            self.assertEqual(song_res["playlist_name"], "Saved Songs")
            self.assertEqual(song_res["video_id"], "vid_whispers")
            json.dumps(song_res)

            by_vid_res = mcp_server.save_song_to_library(video_id="vid_direct_1")
            self.assertEqual(by_vid_res["status"], "added_to_playlist")
            self.assertEqual(by_vid_res["video_id"], "vid_direct_1")
            self.assertEqual(api_client.rated_videos, [])
            json.dumps(by_vid_res)

    def test_oauth_errors_raise_clear_tool_error_for_mcp_host(self) -> None:
        with patch(
            "mcp_server.sync_sixmusic_playlist",
            side_effect=YTMusicOAuthError("OAuth token expired — re-run ytmusicapi oauth."),
        ):
            with self.assertRaises(ToolError) as ctx:
                mcp_server.sync_sixmusic_to_ytmusic()
            self.assertIn("YouTube OAuth error", str(ctx.exception))
            self.assertIn("OAuth token expired", str(ctx.exception))

    def test_resolve_oauth_path_respects_env_and_project_root(self) -> None:
        with patch.dict(os.environ, {"YTMUSIC_OAUTH_PATH": "/custom/oauth.json"}, clear=True):
            self.assertEqual(mcp_server.resolve_oauth_path(), Path("/custom/oauth.json"))

        with patch.dict(os.environ, {"YTMUSIC_OAUTH_JSON": '{"access_token":"x"}'}, clear=True):
            self.assertIsNone(mcp_server.resolve_oauth_path())

        with patch.dict(os.environ, {}, clear=True):
            with tempfile.TemporaryDirectory() as other_dir:
                prev_cwd = os.getcwd()
                try:
                    os.chdir(other_dir)
                    resolved = mcp_server.resolve_oauth_path()
                    self.assertEqual(resolved, mcp_server.PROJECT_ROOT / "oauth.json")
                finally:
                    os.chdir(prev_cwd)

    def test_http_mode_requires_mcp_api_key(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with patch("sys.stderr") as mock_stderr:
                code = mcp_server.main(["--transport", "streamable-http"])
                self.assertEqual(code, 1)
                written = "".join(c.args[0] for c in mock_stderr.write.call_args_list)
                self.assertIn("MCP_API_KEY", written)

    def test_http_app_healthz_bearer_auth_and_mcp_initialize(self) -> None:
        from starlette.testclient import TestClient

        app = mcp_server.build_http_app(api_key="test-secret-token", host="0.0.0.0")
        with TestClient(app) as client:
            # 1. Health check does not require authentication
            health = client.get("/healthz")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["status"], "ok")

            # 2. Missing Bearer token -> 401
            unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(unauth.headers.get("www-authenticate"), "Bearer")

            # 3. Wrong Bearer token -> 401
            wrong = client.post(
                "/mcp",
                headers={"Authorization": "Bearer wrong-token"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            self.assertEqual(wrong.status_code, 401)

            # 4. Valid Bearer token + custom Fly domain Host header -> MCP initialize succeeds
            init_resp = client.post(
                "/mcp",
                headers={
                    "Host": "ytmusic-mcp.example.com",
                    "Authorization": "Bearer test-secret-token",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                },
            )
            self.assertEqual(init_resp.status_code, 200)
            self.assertIn("sixmusic-ytmusic", init_resp.text)

            # 5. Tool failure surfaces the actual detailed reason (not bare "Error executing tool")
            with patch(
                "mcp_server.sync_sixmusic_playlist",
                side_effect=BBCParseError(
                    "No tracks could be parsed from https://www.bbc.co.uk/bad."
                ),
            ):
                err_resp = client.post(
                    "/mcp",
                    headers={
                        "Host": "ytmusic-mcp.example.com",
                        "Authorization": "Bearer test-secret-token",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "preview_sixmusic_sync",
                            "arguments": {"bbc_url": "https://www.bbc.co.uk/bad"},
                        },
                    },
                )
            self.assertEqual(err_resp.status_code, 200)
            self.assertIn("No tracks could be parsed from https://www.bbc.co.uk/bad", err_resp.text)


if __name__ == "__main__":
    unittest.main()
