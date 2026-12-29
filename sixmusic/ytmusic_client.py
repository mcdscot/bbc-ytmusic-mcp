"""YouTube Music search client and YouTube Data API v3 OAuth playlist client."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, TypeVar

import requests
from ytmusicapi import OAuthCredentials, YTMusic
from ytmusicapi.auth.oauth.token import RefreshingToken, Token
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError

from sixmusic.models import (
    YTMusicConfigError,
    YTMusicOAuthError,
    YTMusicQuotaError,
    YTMusicSyncError,
)

DEFAULT_OAUTH_PATH = "oauth.json"
ENV_CLIENT_ID = "YTMUSIC_CLIENT_ID"
ENV_CLIENT_SECRET = "YTMUSIC_CLIENT_SECRET"
ENV_OAUTH_PATH = "YTMUSIC_OAUTH_PATH"
ENV_OAUTH_JSON = "YTMUSIC_OAUTH_JSON"

YOUTUBE_DATA_API_BASE = "https://www.googleapis.com/youtube/v3"
QUOTA_COST_READ = 1
QUOTA_COST_WRITE = 50

T = TypeVar("T")


class PlaylistClient(Protocol):
    """Minimal protocol for reading and mutating playlists."""

    def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]: ...

    def create_playlist(
        self,
        title: str,
        description: str,
        privacy_status: str = "PRIVATE",
        video_ids: list[str] | None = None,
        source_playlist: str | None = None,
    ) -> str | dict[str, Any]: ...

    def get_playlist(
        self,
        playlistId: str,
        limit: int | None = 100,
        related: bool = False,
        suggestions_limit: int = 0,
    ) -> dict[str, Any]: ...

    def add_playlist_items(
        self,
        playlistId: str,
        videoIds: list[str] | None = None,
        source_playlist: str | None = None,
        duplicates: bool = False,
    ) -> str | dict[str, Any]: ...

    def remove_playlist_items(
        self,
        playlistId: str,
        videos: list[dict[str, Any]],
    ) -> str | dict[str, Any]: ...


@dataclass(frozen=True)
class PlaylistWriteResult:
    """Outcome of creating or updating a YouTube Music playlist."""

    playlist_id: str
    created: bool
    tracks_added: int
    tracks_removed: int


def is_oauth_invalid_argument_error(exc: BaseException) -> bool:
    """Detect YouTube's server-side OAuth HTTP 400 'invalid argument' rejection."""
    message = str(exc).lower()
    if "400" in message and "invalid argument" in message:
        return True
    if "400" in message and "bad request" in message and "invalid" in message:
        return True
    return False


def call_ytmusic(operation: str, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Invoke a ytmusicapi or playlist client method with clear error translation."""
    try:
        return func(*args, **kwargs)
    except (YTMusicConfigError, YTMusicOAuthError, YTMusicSyncError):
        raise
    except YTMusicServerError as exc:
        if is_oauth_invalid_argument_error(exc):
            raise YTMusicOAuthError(
                f"YouTube Music rejected the OAuth request during {operation} with HTTP 400 "
                "(invalid argument). YouTube occasionally breaks ytmusicapi OAuth server-side; "
                "check ytmusicapi issue tracker / updates or re-run `ytmusicapi oauth`."
            ) from exc
        message = str(exc)
        if "401" in message or "403" in message:
            raise YTMusicOAuthError(
                f"YouTube Music authentication failed during {operation}. "
                "Your OAuth token may have expired or been revoked — re-run `ytmusicapi oauth`."
            ) from exc
        raise YTMusicSyncError(f"YouTube Music API error during {operation}: {exc}") from exc
    except YTMusicError as exc:
        raise YTMusicSyncError(f"YouTube Music error during {operation}: {exc}") from exc


def _resolve_oauth_credentials(
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> tuple[str, str]:
    resolved_client_id = (
        client_id if client_id is not None else os.environ.get(ENV_CLIENT_ID, "")
    ).strip()
    resolved_client_secret = (
        client_secret if client_secret is not None else os.environ.get(ENV_CLIENT_SECRET, "")
    ).strip()

    missing_vars: list[str] = []
    if not resolved_client_id:
        missing_vars.append(ENV_CLIENT_ID)
    if not resolved_client_secret:
        missing_vars.append(ENV_CLIENT_SECRET)
    if missing_vars:
        joined = ", ".join(missing_vars)
        raise YTMusicConfigError(
            f"Missing required environment variable(s): {joined}. "
            "See .env.example and README.md for setup instructions."
        )

    return resolved_client_id, resolved_client_secret


def _resolve_oauth_config(
    *,
    oauth_path: str | Path | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> tuple[Path, str, str]:
    resolved_client_id, resolved_client_secret = _resolve_oauth_credentials(
        client_id=client_id,
        client_secret=client_secret,
    )

    resolved_oauth_path = Path(
        oauth_path
        if oauth_path is not None
        else os.environ.get(ENV_OAUTH_PATH, DEFAULT_OAUTH_PATH)
    )
    if not resolved_oauth_path.is_file():
        raise YTMusicConfigError(
            f"OAuth token file not found at '{resolved_oauth_path}'. "
            "Generate it once with: "
            'ytmusicapi oauth --client-id "$YTMUSIC_CLIENT_ID" '
            '--client-secret "$YTMUSIC_CLIENT_SECRET"'
        )

    return resolved_oauth_path, resolved_client_id, resolved_client_secret


def load_refreshing_token(
    *,
    oauth_path: str | Path | None = None,
    oauth_json: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    session: requests.Session | None = None,
) -> RefreshingToken:
    """Load OAuth token data into ytmusicapi's auto-refreshing OAuth token.

    Supports either an `oauth.json` file path (local/volume) or the
    `YTMUSIC_OAUTH_JSON` environment variable (ideal for Fly.io Secrets,
    refreshing access tokens in memory without needing a persistent volume).
    """
    resolved_client_id, resolved_client_secret = _resolve_oauth_credentials(
        client_id=client_id,
        client_secret=client_secret,
    )

    resolved_oauth_json = (
        oauth_json if oauth_json is not None else os.environ.get(ENV_OAUTH_JSON, "")
    ).strip()

    local_cache: Path | None = None
    source_label: str

    if resolved_oauth_json and oauth_path is None and not os.environ.get(ENV_OAUTH_PATH, "").strip():
        source_label = ENV_OAUTH_JSON
        try:
            raw_data = json.loads(resolved_oauth_json)
        except json.JSONDecodeError as exc:
            raise YTMusicConfigError(
                f"Environment variable {ENV_OAUTH_JSON} does not contain valid JSON: {exc}"
            ) from exc
    else:
        resolved_oauth_path = Path(
            oauth_path
            if oauth_path is not None
            else os.environ.get(ENV_OAUTH_PATH, DEFAULT_OAUTH_PATH)
        )
        if not resolved_oauth_path.is_file():
            if resolved_oauth_json:
                source_label = ENV_OAUTH_JSON
                try:
                    raw_data = json.loads(resolved_oauth_json)
                except json.JSONDecodeError as exc:
                    raise YTMusicConfigError(
                        f"Environment variable {ENV_OAUTH_JSON} does not contain valid JSON: {exc}"
                    ) from exc
            else:
                raise YTMusicConfigError(
                    f"OAuth token file not found at '{resolved_oauth_path}' and {ENV_OAUTH_JSON} is not set. "
                    "Generate oauth.json once with: "
                    'ytmusicapi oauth --client-id "$YTMUSIC_CLIENT_ID" '
                    '--client-secret "$YTMUSIC_CLIENT_SECRET"'
                )
        else:
            source_label = str(resolved_oauth_path)
            local_cache = resolved_oauth_path
            try:
                raw_data = json.loads(resolved_oauth_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise YTMusicConfigError(
                    f"Could not read OAuth token file '{resolved_oauth_path}': {exc}"
                ) from exc

    if not isinstance(raw_data, dict):
        raise YTMusicConfigError(
            f"OAuth token source '{source_label}' does not contain a valid JSON object."
        )

    # Filter unknown keys (e.g. refresh_token_expires_in) so saved oauth.json loads cleanly.
    token_kwargs = {k: raw_data[k] for k in Token.members() if k in raw_data}
    required_keys = {"access_token", "refresh_token", "scope", "token_type"}
    missing_keys = sorted(required_keys - token_kwargs.keys())
    if missing_keys:
        raise YTMusicConfigError(
            f"OAuth token source '{source_label}' is missing required key(s): "
            f"{', '.join(missing_keys)}. Re-run `ytmusicapi oauth`."
        )

    credentials = OAuthCredentials(
        client_id=resolved_client_id,
        client_secret=resolved_client_secret,
        session=session,
    )
    return RefreshingToken(
        credentials=credentials,
        _local_cache=local_cache,
        **token_kwargs,  # type: ignore[arg-type]
    )


class _YouTubeHTTPError(YTMusicSyncError):
    """Internal error preserving HTTP status and error reasons for retry/conflict handling."""

    def __init__(self, status_code: int, message: str, reasons: set[str]) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reasons = reasons


class YouTubeDataPlaylistClient:
    """Manage YouTube / YouTube Music playlists via the official YouTube Data API v3.

    Reuses the OAuth token generated by `ytmusicapi oauth` (which is scoped to
    `https://www.googleapis.com/auth/youtube` and auto-refreshed on expiry).
    Playlists created here appear natively in YouTube Music without relying on
    YouTube's unofficial `youtubei` OAuth endpoints.
    """

    def __init__(
        self,
        token: RefreshingToken,
        *,
        session: requests.Session | None = None,
        timeout: float = 30.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        self._token = token
        self._session = session if session is not None else requests.Session()
        self._timeout = timeout
        self._sleep = sleep_fn
        self._max_retries = max_retries
        self.quota_units_used: int = 0

    def _auth_header(self, operation: str) -> dict[str, str]:
        try:
            auth_value = self._token.as_auth()
        except Exception as exc:
            raise YTMusicOAuthError(
                f"Failed to refresh OAuth access token during {operation}. "
                "Check YTMUSIC_CLIENT_ID / YTMUSIC_CLIENT_SECRET or re-run `ytmusicapi oauth`."
            ) from exc
        return {"Authorization": auth_value}

    def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{YOUTUBE_DATA_API_BASE}/{path.lstrip('/')}"
        headers = self._auth_header(operation)
        cost = QUOTA_COST_READ if method.upper() == "GET" else QUOTA_COST_WRITE

        try:
            response = self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise YTMusicSyncError(
                f"Network error calling YouTube Data API during {operation}: {exc}"
            ) from exc

        if response.status_code == 204 or not response.text.strip():
            if response.status_code >= 400:
                if response.status_code != 401:
                    self.quota_units_used += cost
                raise YTMusicSyncError(
                    f"YouTube Data API returned HTTP {response.status_code} during {operation}."
                )
            self.quota_units_used += cost
            return {}

        try:
            payload: dict[str, Any] = response.json()
        except ValueError as exc:
            raise YTMusicSyncError(
                f"YouTube Data API returned non-JSON HTTP {response.status_code} during {operation}."
            ) from exc

        if response.status_code >= 400:
            try:
                self._raise_api_error(response.status_code, payload, operation)
            except (YTMusicQuotaError, YTMusicOAuthError):
                raise
            except BaseException:
                self.quota_units_used += cost
                raise

        self.quota_units_used += cost
        return payload

    def _raise_api_error(
        self,
        status_code: int,
        payload: dict[str, Any],
        operation: str,
    ) -> None:
        error = payload.get("error") if isinstance(payload, dict) else {}
        if not isinstance(error, dict):
            error = {}
        message = str(error.get("message") or f"HTTP {status_code}")
        errors = error.get("errors") if isinstance(error.get("errors"), list) else []
        reasons = {
            str(entry.get("reason", ""))
            for entry in errors
            if isinstance(entry, dict)
        }

        if status_code == 401 or "authError" in reasons or "unauthorized" in reasons:
            raise YTMusicOAuthError(
                f"YouTube Data API authentication failed during {operation} (HTTP {status_code}): "
                f"{message}. Your OAuth token may have expired or been revoked — re-run `ytmusicapi oauth`."
            )
        if "accessNotConfigured" in reasons:
            raise YTMusicOAuthError(
                f"YouTube Data API v3 is not enabled on your Google Cloud project ({message}). "
                "Enable 'YouTube Data API v3' in Google Cloud Console and retry."
            )
        if "quotaExceeded" in reasons or "dailyLimitExceeded" in reasons:
            raise YTMusicQuotaError(
                f"YouTube Data API daily quota exceeded during {operation}: {message}."
            )
        if "insufficientPermissions" in reasons or "forbidden" in reasons:
            raise YTMusicOAuthError(
                f"OAuth token lacks permission for {operation} (HTTP {status_code}): {message}. "
                "Ensure the YouTube scope is granted and re-run `ytmusicapi oauth`."
            )
        if status_code == 400 and "invalid argument" in message.lower():
            raise YTMusicOAuthError(
                f"YouTube rejected the OAuth request during {operation} with HTTP 400 "
                f"(invalid argument): {message}."
            )
        raise _YouTubeHTTPError(
            status_code=status_code,
            message=f"YouTube Data API error during {operation} (HTTP {status_code}): {message}",
            reasons=reasons,
        )

    def get_library_playlists(self, limit: int | None = 25) -> list[dict[str, Any]]:
        playlists: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            page_size = 50
            if limit is not None:
                remaining = limit - len(playlists)
                if remaining <= 0:
                    break
                page_size = min(50, remaining)

            params: dict[str, Any] = {
                "part": "snippet,status,contentDetails",
                "mine": "true",
                "maxResults": page_size,
            }
            if page_token:
                params["pageToken"] = page_token

            data = self._request(
                "GET",
                "playlists",
                operation="fetching library playlists",
                params=params,
            )
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                playlist_id = item.get("id")
                snippet = item.get("snippet") or {}
                status_info = item.get("status") if isinstance(item.get("status"), dict) else {}
                content_info = (
                    item.get("contentDetails")
                    if isinstance(item.get("contentDetails"), dict)
                    else {}
                )
                title = snippet.get("title") if isinstance(snippet, dict) else None
                if isinstance(playlist_id, str) and isinstance(title, str):
                    entry: dict[str, Any] = {
                        "playlistId": playlist_id,
                        "title": title,
                        "owned": True,
                    }
                    if isinstance(snippet, dict) and isinstance(snippet.get("description"), str):
                        entry["description"] = snippet["description"]
                    if isinstance(status_info.get("privacyStatus"), str):
                        entry["privacy"] = status_info["privacyStatus"].upper()
                    if isinstance(content_info.get("itemCount"), int):
                        entry["count"] = content_info["itemCount"]
                    playlists.append(entry)

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return playlists

    def create_playlist(
        self,
        title: str,
        description: str,
        privacy_status: str = "PRIVATE",
        video_ids: list[str] | None = None,
        source_playlist: str | None = None,
    ) -> str:
        data = self._request(
            "POST",
            "playlists",
            operation=f"creating playlist '{title}'",
            params={"part": "snippet,status"},
            json_body={
                "snippet": {
                    "title": title,
                    "description": description,
                },
                "status": {
                    "privacyStatus": privacy_status.lower(),
                },
            },
        )
        playlist_id = data.get("id")
        if not isinstance(playlist_id, str) or not playlist_id:
            raise YTMusicSyncError(
                f"YouTube Data API did not return a playlist ID when creating '{title}'."
            )

        if video_ids:
            self.add_playlist_items(playlist_id, video_ids, duplicates=False)

        return playlist_id

    def get_playlist(
        self,
        playlistId: str,
        limit: int | None = 100,
        related: bool = False,
        suggestions_limit: int = 0,
    ) -> dict[str, Any]:
        tracks: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            page_size = 50
            if limit is not None:
                remaining = limit - len(tracks)
                if remaining <= 0:
                    break
                page_size = min(50, remaining)

            params: dict[str, Any] = {
                "part": "snippet,contentDetails",
                "playlistId": playlistId,
                "maxResults": page_size,
            }
            if page_token:
                params["pageToken"] = page_token

            data = self._request(
                "GET",
                "playlistItems",
                operation=f"fetching playlist '{playlistId}'",
                params=params,
            )
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
                content = (
                    item.get("contentDetails")
                    if isinstance(item.get("contentDetails"), dict)
                    else {}
                )
                resource_id = (
                    snippet.get("resourceId")
                    if isinstance(snippet.get("resourceId"), dict)
                    else {}
                )
                video_id = content.get("videoId") or resource_id.get("videoId")
                if isinstance(video_id, str) and video_id:
                    tracks.append(
                        {
                            "videoId": video_id,
                            "setVideoId": item_id if isinstance(item_id, str) else "",
                            "title": snippet.get("title", ""),
                        }
                    )

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return {"id": playlistId, "tracks": tracks}

    def _playlist_has_video(self, playlist_id: str, video_id: str) -> bool:
        """Check whether a video is already present in a playlist (1 API quota unit)."""
        try:
            data = self._request(
                "GET",
                "playlistItems",
                operation=f"checking track '{video_id}' in playlist '{playlist_id}'",
                params={
                    "part": "id",
                    "playlistId": playlist_id,
                    "videoId": video_id,
                    "maxResults": 1,
                },
            )
        except YTMusicSyncError:
            return False
        return bool(data.get("items"))

    def _insert_playlist_item(self, playlist_id: str, video_id: str) -> dict[str, Any]:
        """Insert a single track, handling HTTP 409 conflicts and transient 5xx errors."""
        for attempt in range(self._max_retries + 1):
            try:
                data = self._request(
                    "POST",
                    "playlistItems",
                    operation=f"adding track '{video_id}' to playlist '{playlist_id}'",
                    params={"part": "snippet"},
                    json_body={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {
                                "kind": "youtube#video",
                                "videoId": video_id,
                            },
                        }
                    },
                )
                return {
                    "videoId": video_id,
                    "setVideoId": data.get("id", ""),
                    "alreadyPresent": False,
                }
            except _YouTubeHTTPError as exc:
                if exc.status_code == 409:
                    # 409 on playlistItems.insert can mean either the video is already
                    # present OR a transient YouTube backend conflict right after
                    # creating a playlist / inserting adjacent items.
                    if self._playlist_has_video(playlist_id, video_id):
                        return {
                            "videoId": video_id,
                            "setVideoId": "",
                            "alreadyPresent": True,
                        }
                    if attempt < self._max_retries:
                        self._sleep(0.5 * (2**attempt))
                        continue
                    # Final check before treating persistent already-exists 409 as present.
                    if "already exists" in str(exc).lower() or any(
                        r in {"alreadyExists", "duplicate", "videoAlreadyInPlaylist"}
                        for r in exc.reasons
                    ):
                        return {
                            "videoId": video_id,
                            "setVideoId": "",
                            "alreadyPresent": True,
                        }
                    raise
                if exc.status_code in {500, 502, 503, 504} and attempt < self._max_retries:
                    self._sleep(0.5 * (2**attempt))
                    continue
                raise

        return {"videoId": video_id, "setVideoId": "", "alreadyPresent": False}

    def add_playlist_items(
        self,
        playlistId: str,
        videoIds: list[str] | None = None,
        source_playlist: str | None = None,
        duplicates: bool = False,
    ) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for video_id in videoIds or []:
            results.append(self._insert_playlist_item(playlistId, video_id))
        return {"status": "STATUS_SUCCEEDED", "playlistEditResults": results}

    def remove_playlist_items(
        self,
        playlistId: str,
        videos: list[dict[str, Any]],
    ) -> str:
        for video in videos:
            item_id = video.get("setVideoId")
            if not isinstance(item_id, str) or not item_id:
                continue
            self._request(
                "DELETE",
                "playlistItems",
                operation=f"removing track from playlist '{playlistId}'",
                params={"id": item_id},
            )
        return "STATUS_SUCCEEDED"

    def edit_playlist(
        self,
        playlistId: str,
        *,
        title: str | None = None,
        description: str | None = None,
        privacy_status: str | None = None,
    ) -> dict[str, Any]:
        """Update playlist title, description, and/or privacy status in place."""
        existing = self._request(
            "GET",
            "playlists",
            operation=f"reading playlist metadata for '{playlistId}'",
            params={"part": "snippet,status", "id": playlistId},
        )
        items = existing.get("items") or []
        if not items or not isinstance(items[0], dict):
            raise YTMusicSyncError(f"Playlist '{playlistId}' was not found.")

        current = items[0]
        cur_snippet = current.get("snippet") if isinstance(current.get("snippet"), dict) else {}
        cur_status = current.get("status") if isinstance(current.get("status"), dict) else {}

        new_title = title if title is not None else str(cur_snippet.get("title") or "")
        new_description = (
            description if description is not None else str(cur_snippet.get("description") or "")
        )
        new_privacy = (
            privacy_status.lower()
            if privacy_status is not None
            else str(cur_status.get("privacyStatus") or "private").lower()
        )

        updated = self._request(
            "PUT",
            "playlists",
            operation=f"updating playlist '{playlistId}'",
            params={"part": "snippet,status"},
            json_body={
                "id": playlistId,
                "snippet": {
                    "title": new_title,
                    "description": new_description,
                },
                "status": {
                    "privacyStatus": new_privacy,
                },
            },
        )
        upd_snippet = updated.get("snippet") if isinstance(updated.get("snippet"), dict) else {}
        upd_status = updated.get("status") if isinstance(updated.get("status"), dict) else {}
        return {
            "playlistId": updated.get("id", playlistId),
            "title": upd_snippet.get("title", new_title),
            "description": upd_snippet.get("description", new_description),
            "privacy": str(upd_status.get("privacyStatus", new_privacy)).upper(),
        }

    def delete_playlist(self, playlistId: str) -> str:
        """Permanently delete an owned playlist via YouTube Data API v3."""
        self._request(
            "DELETE",
            "playlists",
            operation=f"deleting playlist '{playlistId}'",
            params={"id": playlistId},
        )
        return "STATUS_SUCCEEDED"

    def get_library_subscriptions(
        self,
        limit: int | None = 50,
        order: str | None = None,
    ) -> list[dict[str, Any]]:
        """List subscribed channels/artists via YouTube Data API v3."""
        order_map = {
            "alphabetical": "alphabetical",
            "a_to_z": "alphabetical",
            "z_to_a": "alphabetical",
            "relevance": "relevance",
            "recently_added": "relevance",
            "unread": "unread",
        }
        api_order = order_map.get(order.strip().lower()) if isinstance(order, str) and order.strip() else None

        subscriptions: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            page_size = 50
            if limit is not None:
                remaining = limit - len(subscriptions)
                if remaining <= 0:
                    break
                page_size = min(50, remaining)

            params: dict[str, Any] = {
                "part": "snippet",
                "mine": "true",
                "maxResults": page_size,
            }
            if api_order:
                params["order"] = api_order
            if page_token:
                params["pageToken"] = page_token

            data = self._request(
                "GET",
                "subscriptions",
                operation="fetching library subscriptions",
                params=params,
            )
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                sub_id = item.get("id")
                snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
                resource = (
                    snippet.get("resourceId")
                    if isinstance(snippet.get("resourceId"), dict)
                    else {}
                )
                channel_id = resource.get("channelId")
                title = snippet.get("title")
                thumbnails = (
                    snippet.get("thumbnails") if isinstance(snippet.get("thumbnails"), dict) else {}
                )
                thumb_url = None
                for key in ("high", "medium", "default"):
                    t = thumbnails.get(key)
                    if isinstance(t, dict) and isinstance(t.get("url"), str):
                        thumb_url = t["url"]
                        break

                if isinstance(channel_id, str) and channel_id:
                    subscriptions.append(
                        {
                            "subscriptionId": sub_id if isinstance(sub_id, str) else "",
                            "channelId": channel_id,
                            "artist": title if isinstance(title, str) else "",
                            "description": snippet.get("description", "")
                            if isinstance(snippet.get("description"), str)
                            else "",
                            "subscribedAt": snippet.get("publishedAt")
                            if isinstance(snippet.get("publishedAt"), str)
                            else None,
                            "thumbnailUrl": thumb_url,
                        }
                    )

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        if isinstance(order, str) and order.strip().lower() == "z_to_a":
            subscriptions.reverse()

        return subscriptions

    def subscribe_artist(self, channel_id: str) -> dict[str, Any]:
        """Subscribe to a single artist/channel via YouTube Data API v3."""
        try:
            data = self._request(
                "POST",
                "subscriptions",
                operation=f"subscribing to channel '{channel_id}'",
                params={"part": "snippet"},
                json_body={
                    "snippet": {
                        "resourceId": {
                            "kind": "youtube#channel",
                            "channelId": channel_id,
                        }
                    }
                },
            )
            return {
                "subscriptionId": data.get("id", ""),
                "channelId": channel_id,
                "alreadySubscribed": False,
            }
        except _YouTubeHTTPError as exc:
            if exc.status_code in {400, 409} and (
                "subscriptionDuplicate" in exc.reasons
                or "already subscribed" in str(exc).lower()
            ):
                return {
                    "subscriptionId": "",
                    "channelId": channel_id,
                    "alreadySubscribed": True,
                }
            raise

    def unsubscribe_subscription(self, subscription_id: str) -> str:
        """Delete a subscription by subscription resource ID."""
        self._request(
            "DELETE",
            "subscriptions",
            operation=f"unsubscribing '{subscription_id}'",
            params={"id": subscription_id},
        )
        return "STATUS_SUCCEEDED"

    def rate_video(self, video_id: str, rating: str) -> str:
        """Rate a track/video (`like`, `dislike`, or `none`) via YouTube Data API v3."""
        rating_map = {
            "LIKE": "like",
            "DISLIKE": "dislike",
            "INDIFFERENT": "none",
            "NONE": "none",
        }
        api_rating = rating_map.get(rating.strip().upper())
        if not api_rating:
            raise YTMusicSyncError(
                f"Invalid rating '{rating}'. Must be LIKE, DISLIKE, or INDIFFERENT."
            )
        self._request(
            "POST",
            "videos/rate",
            operation=f"rating video '{video_id}' as '{api_rating}'",
            params={"id": video_id, "rating": api_rating},
        )
        return "STATUS_SUCCEEDED"

    def get_liked_songs(self, limit: int | None = 50) -> list[dict[str, Any]]:
        """List liked tracks/videos via YouTube Data API v3 (`myRating=like`)."""
        tracks: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            page_size = 50
            if limit is not None:
                remaining = limit - len(tracks)
                if remaining <= 0:
                    break
                page_size = min(50, remaining)

            params: dict[str, Any] = {
                "part": "snippet,contentDetails",
                "myRating": "like",
                "maxResults": page_size,
            }
            if page_token:
                params["pageToken"] = page_token

            data = self._request(
                "GET",
                "videos",
                operation="fetching liked songs",
                params=params,
            )
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                vid = item.get("id")
                snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
                content = (
                    item.get("contentDetails")
                    if isinstance(item.get("contentDetails"), dict)
                    else {}
                )
                if isinstance(vid, str) and vid:
                    tracks.append(
                        {
                            "videoId": vid,
                            "title": snippet.get("title", "")
                            if isinstance(snippet.get("title"), str)
                            else "",
                            "channelTitle": snippet.get("channelTitle", "")
                            if isinstance(snippet.get("channelTitle"), str)
                            else "",
                            "duration": content.get("duration")
                            if isinstance(content.get("duration"), str)
                            else None,
                        }
                    )

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return tracks


def create_search_client() -> YTMusic:
    """Instantiate an unauthenticated YTMusic client for track search.

    Unauthenticated search avoids YouTube's server-side OAuth HTTP 400
    ('invalid argument') rejections on `youtubei/v1/search`.
    """
    return call_ytmusic("search client initialization", YTMusic)


def create_playlist_client(
    *,
    oauth_path: str | Path | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    session: requests.Session | None = None,
) -> YouTubeDataPlaylistClient:
    """Instantiate an OAuth-authenticated YouTube Data API v3 playlist client."""
    token = load_refreshing_token(
        oauth_path=oauth_path,
        client_id=client_id,
        client_secret=client_secret,
        session=session,
    )
    return YouTubeDataPlaylistClient(token, session=session)


def create_ytmusic_client(
    *,
    oauth_path: str | Path | None = None,
    oauth_json: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> YTMusic:
    """Instantiate an authenticated YTMusic client using oauth.json or YTMUSIC_OAUTH_JSON."""
    resolved_client_id, resolved_client_secret = _resolve_oauth_credentials(
        client_id=client_id,
        client_secret=client_secret,
    )
    token = load_refreshing_token(
        oauth_path=oauth_path,
        oauth_json=oauth_json,
        client_id=resolved_client_id,
        client_secret=resolved_client_secret,
    )
    credentials = OAuthCredentials(
        client_id=resolved_client_id,
        client_secret=resolved_client_secret,
    )
    auth_arg: str | dict[str, Any] = (
        str(token._local_cache) if token._local_cache is not None else token.as_dict()
    )
    return call_ytmusic(
        "client initialization",
        YTMusic,
        auth_arg,
        oauth_credentials=credentials,
    )


def _deduplicate_preserving_order(video_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for vid in video_ids:
        if vid and vid not in seen:
            seen.add(vid)
            unique.append(vid)
    return unique


def _find_existing_playlist_id(
    yt: PlaylistClient,
    playlist_title: str,
) -> str | None:
    playlists = call_ytmusic("fetching library playlists", yt.get_library_playlists, limit=None)
    fallback_id: str | None = None
    for item in playlists or []:
        if not isinstance(item, dict):
            continue
        if item.get("title") != playlist_title:
            continue
        playlist_id = item.get("playlistId")
        if not isinstance(playlist_id, str) or not playlist_id:
            continue
        if item.get("owned") is True:
            return playlist_id
        if item.get("owned") is not False and fallback_id is None:
            fallback_id = playlist_id
    return fallback_id


VALID_PRIVACY_STATUSES = frozenset({"PRIVATE", "PUBLIC", "UNLISTED"})


def sync_playlist(
    yt: PlaylistClient,
    *,
    title: str,
    description: str,
    video_ids: list[str],
    privacy_status: str = "PRIVATE",
) -> PlaylistWriteResult:
    """Create or idempotently update a YouTube Music playlist in place in exact order."""
    normalized_privacy = privacy_status.strip().upper()
    if normalized_privacy not in VALID_PRIVACY_STATUSES:
        raise YTMusicSyncError(
            f"Invalid privacy status '{privacy_status}'. Must be one of: PRIVATE, PUBLIC, UNLISTED."
        )

    desired_ids = _deduplicate_preserving_order(video_ids)
    existing_id = _find_existing_playlist_id(yt, title)

    if existing_id is None:
        response = call_ytmusic(
            f"creating playlist '{title}'",
            yt.create_playlist,
            title=title,
            description=description,
            privacy_status=normalized_privacy,
            video_ids=desired_ids or None,
        )
        if not isinstance(response, str) or not response:
            raise YTMusicSyncError(
                f"Unexpected response while creating playlist '{title}': {response!r}"
            )
        return PlaylistWriteResult(
            playlist_id=response,
            created=True,
            tracks_added=len(desired_ids),
            tracks_removed=0,
        )

    playlist_data = call_ytmusic(
        f"fetching playlist '{title}'",
        yt.get_playlist,
        existing_id,
        limit=None,
    )
    existing_tracks = playlist_data.get("tracks") or []

    desired_set = set(desired_ids)
    seen_kept: set[str] = set()
    kept_items: list[tuple[str, str]] = []
    to_remove: list[dict[str, Any]] = []

    for item in existing_tracks:
        if not isinstance(item, dict):
            continue
        vid = item.get("videoId")
        set_vid = item.get("setVideoId")
        if not isinstance(vid, str) or not vid:
            continue

        # Remove tracks no longer listed, as well as any duplicate occurrences.
        if vid not in desired_set or vid in seen_kept:
            if isinstance(set_vid, str) and set_vid:
                to_remove.append({"videoId": vid, "setVideoId": set_vid})
        else:
            seen_kept.add(vid)
            kept_items.append((vid, set_vid if isinstance(set_vid, str) else ""))

    # Keep the longest already-ordered prefix matching desired_ids; replace any
    # out-of-order suffix so the resulting playlist matches desired_ids in order.
    prefix_len = 0
    while (
        prefix_len < len(kept_items)
        and prefix_len < len(desired_ids)
        and kept_items[prefix_len][0] == desired_ids[prefix_len]
    ):
        prefix_len += 1

    for vid, set_vid in kept_items[prefix_len:]:
        if set_vid:
            to_remove.append({"videoId": vid, "setVideoId": set_vid})

    to_add = desired_ids[prefix_len:]

    if to_remove:
        call_ytmusic(
            f"removing tracks from playlist '{title}'",
            yt.remove_playlist_items,
            existing_id,
            to_remove,
        )

    if to_add:
        add_response = call_ytmusic(
            f"adding tracks to playlist '{title}'",
            yt.add_playlist_items,
            existing_id,
            to_add,
            duplicates=False,
        )
        if isinstance(add_response, dict):
            status = str(add_response.get("status", ""))
            if status and "SUCCEEDED" not in status:
                raise YTMusicSyncError(
                    f"YouTube Music reported failure adding tracks to '{title}': {status}"
                )

    return PlaylistWriteResult(
        playlist_id=existing_id,
        created=False,
        tracks_added=len(to_add),
        tracks_removed=len(to_remove),
    )
