"""YouTube Music library, artist, album, catalog, and playlist helper operations."""

from __future__ import annotations

import time
from typing import Any, Callable

from ytmusicapi.models.content.enums import LikeStatus

from sixmusic.matcher import (
    SearchClient,
    _extract_result_artists,
    _match_artists,
    _match_titles,
    _pick_best_candidate,
    _strip_leading_the,
    match_track,
    normalize_text,
)
from sixmusic.models import Track, YTMusicSyncError
from sixmusic.ytmusic_client import VALID_PRIVACY_STATUSES, call_ytmusic

DEFAULT_SUBSCRIBE_DELAY_SECONDS = 0.35

VALID_SEARCH_FILTERS = frozenset({"songs", "videos", "albums", "artists", "playlists"})
VALID_RATINGS = frozenset({"LIKE", "DISLIKE", "INDIFFERENT"})
VALID_LIBRARY_KINDS = frozenset(
    {"playlists", "subscriptions", "liked_songs", "artists", "albums", "songs"}
)


def _strict_artist_name_match(query_name: str, candidate_name: str) -> bool:
    """Case/diacritic/apostrophe-insensitive artist match allowing 'The ' prefix variance."""
    q_norm = normalize_text(query_name)
    c_norm = normalize_text(candidate_name)
    if not q_norm or not c_norm:
        return False
    if q_norm == c_norm:
        return True
    return _strip_leading_the(q_norm) == _strip_leading_the(c_norm)


def _best_thumbnail_url(item: dict[str, Any]) -> str | None:
    thumbs = item.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        for entry in reversed(thumbs):
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                return entry["url"]
    return None


def _resolve_playlist_by_id_or_name(
    api_client: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
) -> tuple[str, str | None]:
    clean_id = playlist_id.strip() if isinstance(playlist_id, str) else ""
    clean_name = playlist_name.strip() if isinstance(playlist_name, str) else ""
    if not clean_id and not clean_name:
        raise YTMusicSyncError("Provide either 'playlist_id' or 'playlist_name'.")

    if clean_id:
        return clean_id, clean_name or None

    playlists = call_ytmusic("fetching library playlists", api_client.get_library_playlists, limit=None)
    fallback_id: str | None = None
    for item in playlists or []:
        if not isinstance(item, dict):
            continue
        if item.get("title") != clean_name:
            continue
        pid = item.get("playlistId")
        if not isinstance(pid, str) or not pid:
            continue
        if item.get("owned") is True:
            return pid, clean_name
        if item.get("owned") is not False and fallback_id is None:
            fallback_id = pid

    if fallback_id:
        return fallback_id, clean_name
    raise YTMusicSyncError(f"Playlist '{clean_name}' was not found in your YouTube Music library.")


def resolve_artist(search_client: SearchClient, artist_name: str) -> dict[str, Any]:
    """Resolve an artist name strictly via YouTube Music artist search + channel lookup.

    Returns a dict with `status` in {"matched", "unmatched", "ambiguous"}.
    Never guesses when no strict match exists or when multiple distinct artists match.
    """
    clean_name = artist_name.strip()
    if not clean_name:
        return {"query": artist_name, "status": "unmatched"}

    results = call_ytmusic(
        f"searching artist '{clean_name}'",
        search_client.search,
        clean_name,
        filter="artists",
        limit=10,
    )

    matches_by_browse: dict[str, dict[str, Any]] = {}
    for item in results or []:
        if not isinstance(item, dict):
            continue
        raw_type = item.get("resultType")
        if isinstance(raw_type, str) and raw_type.lower() != "artist":
            continue
        browse_id = item.get("browseId")
        cand_name = item.get("artist") or item.get("title")
        if not isinstance(browse_id, str) or not browse_id.strip():
            continue
        if not isinstance(cand_name, str) or not cand_name.strip():
            continue
        if not _strict_artist_name_match(clean_name, cand_name):
            continue

        bid = browse_id.strip()
        if bid not in matches_by_browse:
            matches_by_browse[bid] = {
                "name": cand_name.strip(),
                "browse_id": bid,
                "subscribers": item.get("subscribers")
                if isinstance(item.get("subscribers"), str)
                else None,
            }

    candidates = list(matches_by_browse.values())
    if not candidates:
        return {"query": clean_name, "status": "unmatched"}

    if len(candidates) > 1:
        return {
            "query": clean_name,
            "status": "ambiguous",
            "candidates": candidates,
        }

    chosen = candidates[0]
    browse_id = chosen["browse_id"]
    channel_id = browse_id
    resolved_name = chosen["name"]

    # YouTube Music artist search returns a browseId that may differ from the
    # subscribable channelId exposed by get_artist().
    get_artist_fn = getattr(search_client, "get_artist", None)
    if callable(get_artist_fn):
        try:
            details = call_ytmusic(f"fetching artist '{resolved_name}'", get_artist_fn, browse_id)
            if isinstance(details, dict):
                raw_cid = details.get("channelId")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    channel_id = raw_cid.strip()
                raw_name = details.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    resolved_name = raw_name.strip()
        except YTMusicSyncError:
            # Fall back to browse_id if get_artist fails transiently
            pass

    return {
        "query": clean_name,
        "status": "matched",
        "artist_name": resolved_name,
        "browse_id": browse_id,
        "channel_id": channel_id,
    }


def save_artists(
    search_client: SearchClient,
    api_client: Any,
    artists: list[str],
    *,
    dry_run: bool = False,
    delay_seconds: float = DEFAULT_SUBSCRIBE_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Subscribe to artists one-by-one with strict name matching and subscription dedupe."""
    unique_names: list[str] = []
    seen_queries: set[str] = set()
    for raw in artists:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = normalize_text(cleaned)
        if key and key not in seen_queries:
            seen_queries.add(key)
            unique_names.append(cleaned)

    existing_channel_ids: set[str] = set()
    if api_client is not None:
        existing_subs = call_ytmusic(
            "fetching library subscriptions",
            api_client.get_library_subscriptions,
            limit=None,
        )
        for sub in existing_subs or []:
            if not isinstance(sub, dict):
                continue
            cid = sub.get("channelId") or sub.get("browseId")
            if isinstance(cid, str) and cid.strip():
                existing_channel_ids.add(cid.strip())

    results: list[dict[str, Any]] = []
    counts: dict[str, int] = {
        "subscribed": 0,
        "already_subscribed": 0,
        "would_subscribe": 0,
        "unmatched": 0,
        "ambiguous": 0,
        "error": 0,
    }
    performed_writes = 0

    for name in unique_names:
        try:
            resolved = resolve_artist(search_client, name)
        except Exception as exc:
            counts["error"] += 1
            results.append({"query": name, "status": "error", "error": str(exc)})
            continue

        status = resolved["status"]
        if status == "unmatched":
            counts["unmatched"] += 1
            results.append({"query": name, "status": "unmatched"})
            continue

        if status == "ambiguous":
            counts["ambiguous"] += 1
            results.append(
                {
                    "query": name,
                    "status": "ambiguous",
                    "candidates": resolved["candidates"],
                }
            )
            continue

        channel_id = resolved["channel_id"]
        browse_id = resolved["browse_id"]
        artist_display = resolved["artist_name"]

        if channel_id in existing_channel_ids or browse_id in existing_channel_ids:
            counts["already_subscribed"] += 1
            results.append(
                {
                    "query": name,
                    "status": "already_subscribed",
                    "artist_name": artist_display,
                    "channel_id": channel_id,
                    "browse_id": browse_id,
                }
            )
            continue

        if dry_run:
            counts["would_subscribe"] += 1
            results.append(
                {
                    "query": name,
                    "status": "would_subscribe",
                    "artist_name": artist_display,
                    "channel_id": channel_id,
                    "browse_id": browse_id,
                }
            )
            continue

        if performed_writes > 0 and delay_seconds > 0:
            sleep_fn(delay_seconds)

        try:
            sub_result = call_ytmusic(
                f"subscribing to '{artist_display}'",
                api_client.subscribe_artist,
                channel_id,
            )
            performed_writes += 1
            existing_channel_ids.add(channel_id)
            existing_channel_ids.add(browse_id)

            already = bool(isinstance(sub_result, dict) and sub_result.get("alreadySubscribed"))
            if already:
                counts["already_subscribed"] += 1
                outcome = "already_subscribed"
            else:
                counts["subscribed"] += 1
                outcome = "subscribed"

            entry: dict[str, Any] = {
                "query": name,
                "status": outcome,
                "artist_name": artist_display,
                "channel_id": channel_id,
                "browse_id": browse_id,
            }
            if isinstance(sub_result, dict) and sub_result.get("subscriptionId"):
                entry["subscription_id"] = sub_result["subscriptionId"]
            results.append(entry)
        except Exception as exc:
            counts["error"] += 1
            results.append(
                {
                    "query": name,
                    "status": "error",
                    "artist_name": artist_display,
                    "channel_id": channel_id,
                    "browse_id": browse_id,
                    "error": str(exc),
                }
            )

    return {
        "dry_run": dry_run,
        "total": len(unique_names),
        "counts": counts,
        "results": results,
    }


def search_ytmusic(
    search_client: SearchClient,
    query: str,
    *,
    filter: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """General YouTube Music search with clean normalized result objects."""
    clean_query = query.strip()
    if not clean_query:
        raise YTMusicSyncError("Search 'query' must be a non-empty string.")

    clean_filter: str | None = None
    if filter is not None and filter.strip():
        candidate_filter = filter.strip().lower()
        if candidate_filter not in VALID_SEARCH_FILTERS:
            raise YTMusicSyncError(
                f"Invalid filter '{filter}'. Must be one of: {', '.join(sorted(VALID_SEARCH_FILTERS))}."
            )
        clean_filter = candidate_filter

    bounded_limit = max(1, min(int(limit), 50))
    raw_results = call_ytmusic(
        f"searching YouTube Music for '{clean_query}'",
        search_client.search,
        clean_query,
        filter=clean_filter,
        limit=bounded_limit,
    )

    items: list[dict[str, Any]] = []
    for raw in (raw_results or [])[:bounded_limit]:
        if not isinstance(raw, dict):
            continue
        artists = _extract_result_artists(raw)
        album_obj = raw.get("album")
        album_name = (
            album_obj.get("name")
            if isinstance(album_obj, dict) and isinstance(album_obj.get("name"), str)
            else None
        )
        entry: dict[str, Any] = {
            "result_type": raw.get("resultType"),
            "title": raw.get("title") or raw.get("artist"),
            "artist": raw.get("artist") if isinstance(raw.get("artist"), str) else None,
            "artists": artists,
            "video_id": raw.get("videoId"),
            "browse_id": raw.get("browseId"),
            "playlist_id": raw.get("playlistId"),
            "album": album_name,
            "year": raw.get("year"),
            "duration": raw.get("duration"),
            "thumbnail_url": _best_thumbnail_url(raw),
        }
        items.append({k: v for k, v in entry.items() if v is not None and v != []})

    return {
        "query": clean_query,
        "filter": clean_filter,
        "count": len(items),
        "results": items,
    }


def rate_song(
    search_client: SearchClient,
    api_client: Any,
    *,
    rating: str = "LIKE",
    artist: str | None = None,
    title: str | None = None,
    video_id: str | None = None,
) -> dict[str, Any]:
    """Rate a track (`LIKE`, `DISLIKE`, `INDIFFERENT`) by video_id or strict artist+title match."""
    norm_rating = rating.strip().upper()
    if norm_rating not in VALID_RATINGS:
        raise YTMusicSyncError(
            f"Invalid rating '{rating}'. Must be one of: LIKE, DISLIKE, INDIFFERENT."
        )

    clean_vid = video_id.strip() if isinstance(video_id, str) else ""
    matched_info: dict[str, Any] | None = None

    if not clean_vid:
        clean_artist = artist.strip() if isinstance(artist, str) else ""
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_artist or not clean_title:
            raise YTMusicSyncError("Provide either 'video_id' or both 'artist' and 'title'.")

        track = Track(artist=clean_artist, title=clean_title, list_tier="A")
        matched = match_track(search_client, track)
        if matched is None:
            return {
                "status": "unmatched",
                "rating": norm_rating,
                "artist": clean_artist,
                "title": clean_title,
                "video_id": None,
            }
        clean_vid = matched.video_id
        matched_info = {
            "ytm_title": matched.ytm_title,
            "ytm_artists": list(matched.ytm_artists),
            "result_type": matched.result_type,
        }

    call_ytmusic(
        f"rating video '{clean_vid}' as {norm_rating}",
        api_client.rate_video,
        clean_vid,
        norm_rating,
    )
    payload: dict[str, Any] = {
        "status": "rated",
        "rating": norm_rating,
        "video_id": clean_vid,
    }
    if matched_info:
        payload.update(matched_info)
    return payload


def save_song_to_library(
    ytm_auth_client: Any,
    *,
    artist: str,
    title: str,
    remove: bool = False,
) -> dict[str, Any]:
    """Add or remove a track from the YouTube Music library using feedback tokens."""
    clean_artist = artist.strip()
    clean_title = title.strip()
    if not clean_artist or not clean_title:
        raise YTMusicSyncError("Both 'artist' and 'title' must be non-empty.")

    query = f"{clean_artist} {clean_title}"
    raw_results = call_ytmusic(
        f"searching library tokens for '{query}'",
        ytm_auth_client.search,
        query,
        filter="songs",
    )

    track = Track(artist=clean_artist, title=clean_title, list_tier="A")
    matched = _pick_best_candidate(
        track,
        raw_results or [],
        allowed_types={"song"},
        used_fallback=False,
    )
    if matched is None:
        return {
            "status": "unmatched",
            "artist": clean_artist,
            "title": clean_title,
            "video_id": None,
        }

    chosen_raw = next(
        (
            item
            for item in (raw_results or [])
            if isinstance(item, dict) and item.get("videoId") == matched.video_id
        ),
        None,
    )
    in_library = bool(chosen_raw.get("inLibrary")) if isinstance(chosen_raw, dict) else False
    tokens = chosen_raw.get("feedbackTokens") if isinstance(chosen_raw, dict) else None

    if not remove and in_library:
        return {
            "status": "already_in_library",
            "artist": clean_artist,
            "title": clean_title,
            "video_id": matched.video_id,
            "ytm_title": matched.ytm_title,
            "ytm_artists": list(matched.ytm_artists),
        }
    if remove and not in_library:
        return {
            "status": "not_in_library",
            "artist": clean_artist,
            "title": clean_title,
            "video_id": matched.video_id,
            "ytm_title": matched.ytm_title,
            "ytm_artists": list(matched.ytm_artists),
        }

    token_key = "remove" if remove else "add"
    token = tokens.get(token_key) if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise YTMusicSyncError(
            f"YouTube Music did not return a '{token_key}' library feedback token for "
            f"'{matched.ytm_title}' ({matched.video_id})."
        )

    call_ytmusic(
        f"{'removing' if remove else 'saving'} track '{matched.ytm_title}' in library",
        ytm_auth_client.edit_song_library_status,
        [token.strip()],
    )
    return {
        "status": "removed" if remove else "saved",
        "artist": clean_artist,
        "title": clean_title,
        "video_id": matched.video_id,
        "ytm_title": matched.ytm_title,
        "ytm_artists": list(matched.ytm_artists),
    }


def resolve_album(search_client: SearchClient, artist: str, album: str) -> dict[str, Any]:
    """Strictly resolve an album by artist + album title on YouTube Music."""
    clean_artist = artist.strip()
    clean_album = album.strip()
    if not clean_artist or not clean_album:
        return {"status": "unmatched", "artist": clean_artist, "album": clean_album}

    query = f"{clean_artist} {clean_album}"
    results = call_ytmusic(
        f"searching album '{query}'",
        search_client.search,
        query,
        filter="albums",
        limit=10,
    )

    scored: list[tuple[float, dict[str, Any]]] = []
    seen_browse: set[str] = set()
    for item in results or []:
        if not isinstance(item, dict):
            continue
        browse_id = item.get("browseId")
        cand_title = item.get("title")
        if not isinstance(browse_id, str) or not browse_id.strip():
            continue
        if not isinstance(cand_title, str) or not cand_title.strip():
            continue
        bid = browse_id.strip()
        if bid in seen_browse:
            continue

        cand_artists = _extract_result_artists(item)
        artist_ok, artist_score, _ = _match_artists(
            clean_artist, cand_artists, cand_title, result_type="song"
        )
        if not artist_ok:
            continue

        title_ok, title_score = _match_titles(clean_album, cand_title)
        if not title_ok:
            continue

        seen_browse.add(bid)
        scored.append(
            (
                round(artist_score + title_score, 4),
                {
                    "title": cand_title.strip(),
                    "artists": cand_artists,
                    "browse_id": bid,
                    "playlist_id": item.get("playlistId")
                    if isinstance(item.get("playlistId"), str)
                    else None,
                    "year": item.get("year"),
                    "type": item.get("type"),
                },
            )
        )

    if not scored:
        return {"status": "unmatched", "artist": clean_artist, "album": clean_album}

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score = scored[0][0]
    tied = [cand for score, cand in scored if abs(score - best_score) < 0.01]
    if len(tied) > 1 and best_score < 1.98:
        return {
            "status": "ambiguous",
            "artist": clean_artist,
            "album": clean_album,
            "candidates": tied,
        }

    chosen = scored[0][1]
    details = call_ytmusic(
        f"fetching album '{chosen['title']}'",
        search_client.get_album,
        chosen["browse_id"],
    )
    audio_playlist_id = (
        details.get("audioPlaylistId")
        if isinstance(details, dict) and isinstance(details.get("audioPlaylistId"), str)
        else chosen.get("playlist_id")
    )

    return {
        "status": "matched",
        "artist": clean_artist,
        "album": clean_album,
        "browse_id": chosen["browse_id"],
        "audio_playlist_id": audio_playlist_id,
        "ytm_title": details.get("title", chosen["title"]) if isinstance(details, dict) else chosen["title"],
        "ytm_artists": _extract_result_artists(details) if isinstance(details, dict) else chosen["artists"],
        "year": details.get("year", chosen.get("year")) if isinstance(details, dict) else chosen.get("year"),
        "details": details if isinstance(details, dict) else {},
    }


def save_album(
    search_client: SearchClient,
    ytm_auth_client: Any,
    *,
    artist: str,
    album: str,
    remove: bool = False,
) -> dict[str, Any]:
    """Save or remove an album from the YouTube Music library via `rate_playlist`."""
    resolved = resolve_album(search_client, artist, album)
    if resolved["status"] != "matched":
        return resolved

    playlist_id = resolved.get("audio_playlist_id")
    if not isinstance(playlist_id, str) or not playlist_id.strip():
        raise YTMusicSyncError(
            f"Album '{resolved['ytm_title']}' ({resolved['browse_id']}) did not expose an audioPlaylistId."
        )

    rating = LikeStatus.INDIFFERENT if remove else LikeStatus.LIKE
    call_ytmusic(
        f"{'removing' if remove else 'saving'} album '{resolved['ytm_title']}'",
        ytm_auth_client.rate_playlist,
        playlist_id.strip(),
        rating,
    )
    return {
        "status": "removed" if remove else "saved",
        "artist": artist.strip(),
        "album": album.strip(),
        "ytm_title": resolved["ytm_title"],
        "ytm_artists": resolved["ytm_artists"],
        "year": resolved.get("year"),
        "browse_id": resolved["browse_id"],
        "audio_playlist_id": playlist_id.strip(),
    }


def edit_playlist_metadata(
    api_client: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    privacy: str | None = None,
) -> dict[str, Any]:
    """Rename or update metadata on an existing YouTube Music playlist."""
    if title is None and description is None and privacy is None:
        raise YTMusicSyncError("Specify at least one field to update: 'title', 'description', or 'privacy'.")

    clean_title = title.strip() if isinstance(title, str) else None
    if title is not None and not clean_title:
        raise YTMusicSyncError("New 'title' must be a non-empty string.")

    norm_privacy: str | None = None
    if privacy is not None:
        norm_privacy = privacy.strip().upper()
        if norm_privacy not in VALID_PRIVACY_STATUSES:
            raise YTMusicSyncError(
                f"Invalid privacy '{privacy}'. Must be one of: PRIVATE, PUBLIC, UNLISTED."
            )

    resolved_id, _ = _resolve_playlist_by_id_or_name(
        api_client,
        playlist_id=playlist_id,
        playlist_name=playlist_name,
    )
    updated = call_ytmusic(
        f"editing playlist '{resolved_id}'",
        api_client.edit_playlist,
        resolved_id,
        title=clean_title,
        description=description,
        privacy_status=norm_privacy,
    )
    return {
        "status": "updated",
        "playlist_id": updated.get("playlistId", resolved_id),
        "title": updated.get("title"),
        "description": updated.get("description"),
        "privacy": updated.get("privacy"),
    }


def get_library(
    api_client: Any,
    ytm_auth_factory: Callable[[], Any],
    *,
    kind: str,
    limit: int | None = 50,
    order: str | None = None,
) -> dict[str, Any]:
    """Read a YouTube Music library collection (`playlists`, `subscriptions`, `liked_songs`, `artists`, `albums`, `songs`)."""
    clean_kind = kind.strip().lower()
    if clean_kind not in VALID_LIBRARY_KINDS:
        raise YTMusicSyncError(
            f"Invalid library kind '{kind}'. Must be one of: {', '.join(sorted(VALID_LIBRARY_KINDS))}."
        )

    if clean_kind == "playlists":
        items = call_ytmusic(
            "fetching library playlists",
            api_client.get_library_playlists,
            limit=limit,
        )
        normalized = [
            {
                "playlist_id": p.get("playlistId"),
                "title": p.get("title"),
                "description": p.get("description", ""),
                "privacy": p.get("privacy"),
                "track_count": p.get("count"),
            }
            for p in (items or [])
            if isinstance(p, dict)
        ]
        return {"kind": clean_kind, "count": len(normalized), "items": normalized}

    if clean_kind == "subscriptions":
        subs = call_ytmusic(
            "fetching library subscriptions",
            api_client.get_library_subscriptions,
            limit=limit,
            order=order,
        )
        normalized = [
            {
                "subscription_id": s.get("subscriptionId"),
                "channel_id": s.get("channelId"),
                "name": s.get("artist"),
                "subscribed_at": s.get("subscribedAt"),
                "thumbnail_url": s.get("thumbnailUrl"),
            }
            for s in (subs or [])
            if isinstance(s, dict)
        ]
        return {"kind": clean_kind, "count": len(normalized), "items": normalized}

    if clean_kind == "liked_songs":
        liked = call_ytmusic(
            "fetching liked songs",
            api_client.get_liked_songs,
            limit=limit,
        )
        normalized = [
            {
                "video_id": t.get("videoId"),
                "title": t.get("title"),
                "artist": t.get("channelTitle"),
                "duration": t.get("duration"),
            }
            for t in (liked or [])
            if isinstance(t, dict)
        ]
        return {"kind": clean_kind, "count": len(normalized), "items": normalized}

    # YTM-specific library shelves (artists, albums, songs) require ytmusicapi OAuth
    ytm_client = ytm_auth_factory()
    ytm_order = order if order in {"a_to_z", "z_to_a", "recently_added"} else None
    effective_limit = 50 if limit is None else max(1, int(limit))

    if clean_kind == "artists":
        raw = call_ytmusic(
            "fetching library artists",
            ytm_client.get_library_artists,
            limit=effective_limit,
            order=ytm_order,
        )
        normalized = [
            {
                "browse_id": a.get("browseId"),
                "name": a.get("artist"),
                "subscribers": a.get("subscribers"),
                "thumbnail_url": _best_thumbnail_url(a),
            }
            for a in (raw or [])
            if isinstance(a, dict)
        ]
        return {"kind": clean_kind, "count": len(normalized), "items": normalized}

    if clean_kind == "albums":
        raw = call_ytmusic(
            "fetching library albums",
            ytm_client.get_library_albums,
            limit=effective_limit,
            order=ytm_order,
        )
        normalized = [
            {
                "browse_id": a.get("browseId"),
                "playlist_id": a.get("playlistId"),
                "title": a.get("title"),
                "artists": _extract_result_artists(a),
                "year": a.get("year"),
                "thumbnail_url": _best_thumbnail_url(a),
            }
            for a in (raw or [])
            if isinstance(a, dict)
        ]
        return {"kind": clean_kind, "count": len(normalized), "items": normalized}

    raw = call_ytmusic(
        "fetching library songs",
        ytm_client.get_library_songs,
        limit=effective_limit,
        order=ytm_order,
    )
    normalized = [
        {
            "video_id": s.get("videoId"),
            "title": s.get("title"),
            "artists": _extract_result_artists(s),
            "album": (
                s.get("album", {}).get("name")
                if isinstance(s.get("album"), dict)
                else None
            ),
            "duration": s.get("duration"),
        }
        for s in (raw or [])
        if isinstance(s, dict)
    ]
    return {"kind": clean_kind, "count": len(normalized), "items": normalized}


def _resolve_track_inputs(
    search_client: SearchClient,
    *,
    video_ids: list[str] | None = None,
    tracks: list[dict[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Resolve video_ids and/or {artist, title} dicts into matched video entries + unmatched list."""
    resolved: list[dict[str, Any]] = []
    unmatched: list[dict[str, str]] = []
    seen_vids: set[str] = set()

    for raw_vid in video_ids or []:
        if not isinstance(raw_vid, str) or not raw_vid.strip():
            continue
        vid = raw_vid.strip()
        if vid not in seen_vids:
            seen_vids.add(vid)
            resolved.append({"video_id": vid})

    for item in tracks or []:
        if not isinstance(item, dict):
            continue
        artist = str(item.get("artist") or "").strip()
        title = str(item.get("title") or "").strip()
        if not artist or not title:
            unmatched.append({"artist": artist, "title": title})
            continue
        matched = match_track(search_client, Track(artist=artist, title=title, list_tier="A"))
        if matched is None:
            unmatched.append({"artist": artist, "title": title})
            continue
        if matched.video_id not in seen_vids:
            seen_vids.add(matched.video_id)
            resolved.append(
                {
                    "video_id": matched.video_id,
                    "artist": artist,
                    "title": title,
                    "ytm_title": matched.ytm_title,
                    "ytm_artists": list(matched.ytm_artists),
                }
            )

    return resolved, unmatched


def add_to_playlist(
    search_client: SearchClient,
    api_client: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    video_ids: list[str] | None = None,
    tracks: list[dict[str, str]] | None = None,
    allow_duplicates: bool = False,
) -> dict[str, Any]:
    """Append tracks to an existing YouTube Music playlist without replacing existing items."""
    if not video_ids and not tracks:
        raise YTMusicSyncError("Provide at least one item in 'video_ids' or 'tracks'.")

    resolved_id, resolved_name = _resolve_playlist_by_id_or_name(
        api_client,
        playlist_id=playlist_id,
        playlist_name=playlist_name,
    )
    candidates, unmatched = _resolve_track_inputs(
        search_client,
        video_ids=video_ids,
        tracks=tracks,
    )

    existing_ids: set[str] = set()
    if not allow_duplicates:
        playlist_data = call_ytmusic(
            f"fetching playlist '{resolved_id}'",
            api_client.get_playlist,
            resolved_id,
            limit=None,
        )
        for item in playlist_data.get("tracks") or []:
            if isinstance(item, dict) and isinstance(item.get("videoId"), str):
                existing_ids.add(item["videoId"])

    to_add: list[dict[str, Any]] = []
    already_present: list[dict[str, Any]] = []
    for cand in candidates:
        if not allow_duplicates and cand["video_id"] in existing_ids:
            already_present.append(cand)
        else:
            to_add.append(cand)

    if to_add:
        call_ytmusic(
            f"adding {len(to_add)} item(s) to playlist '{resolved_id}'",
            api_client.add_playlist_items,
            resolved_id,
            [c["video_id"] for c in to_add],
            duplicates=allow_duplicates,
        )

    return {
        "playlist_id": resolved_id,
        "playlist_name": resolved_name,
        "added_count": len(to_add),
        "already_present_count": len(already_present),
        "unmatched_count": len(unmatched),
        "added": to_add,
        "already_present": already_present,
        "unmatched": unmatched,
    }


def remove_from_playlist(
    search_client: SearchClient,
    api_client: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    video_ids: list[str] | None = None,
    tracks: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Remove matching tracks from an existing YouTube Music playlist."""
    if not video_ids and not tracks:
        raise YTMusicSyncError("Provide at least one item in 'video_ids' or 'tracks'.")

    resolved_id, resolved_name = _resolve_playlist_by_id_or_name(
        api_client,
        playlist_id=playlist_id,
        playlist_name=playlist_name,
    )
    candidates, unmatched = _resolve_track_inputs(
        search_client,
        video_ids=video_ids,
        tracks=tracks,
    )
    target_ids = {c["video_id"] for c in candidates}

    playlist_data = call_ytmusic(
        f"fetching playlist '{resolved_id}'",
        api_client.get_playlist,
        resolved_id,
        limit=None,
    )
    items_to_remove: list[dict[str, Any]] = []
    found_vids: set[str] = set()
    for item in playlist_data.get("tracks") or []:
        if not isinstance(item, dict):
            continue
        vid = item.get("videoId")
        set_vid = item.get("setVideoId")
        if isinstance(vid, str) and vid in target_ids and isinstance(set_vid, str) and set_vid:
            items_to_remove.append({"videoId": vid, "setVideoId": set_vid})
            found_vids.add(vid)

    if items_to_remove:
        call_ytmusic(
            f"removing {len(items_to_remove)} item(s) from playlist '{resolved_id}'",
            api_client.remove_playlist_items,
            resolved_id,
            items_to_remove,
        )

    removed = [c for c in candidates if c["video_id"] in found_vids]
    not_in_playlist = [c for c in candidates if c["video_id"] not in found_vids]

    return {
        "playlist_id": resolved_id,
        "playlist_name": resolved_name,
        "removed_count": len(items_to_remove),
        "not_in_playlist_count": len(not_in_playlist),
        "unmatched_count": len(unmatched),
        "removed": removed,
        "not_in_playlist": not_in_playlist,
        "unmatched": unmatched,
    }


def get_artist_details(
    search_client: SearchClient,
    *,
    artist_name: str | None = None,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Fetch an artist's top songs, albums, singles, and related artists (no OAuth required)."""
    clean_id = channel_id.strip() if isinstance(channel_id, str) else ""
    clean_name = artist_name.strip() if isinstance(artist_name, str) else ""
    if not clean_id and not clean_name:
        raise YTMusicSyncError("Provide either 'artist_name' or 'channel_id'.")

    browse_id = clean_id
    if not browse_id:
        resolved = resolve_artist(search_client, clean_name)
        if resolved["status"] != "matched":
            return resolved
        browse_id = resolved["browse_id"]

    raw = call_ytmusic(f"fetching artist '{browse_id}'", search_client.get_artist, browse_id)
    if not isinstance(raw, dict):
        raise YTMusicSyncError(f"Unexpected response while fetching artist '{browse_id}'.")

    songs_section = raw.get("songs") if isinstance(raw.get("songs"), dict) else {}
    albums_section = raw.get("albums") if isinstance(raw.get("albums"), dict) else {}
    singles_section = raw.get("singles") if isinstance(raw.get("singles"), dict) else {}
    related_section = raw.get("related") if isinstance(raw.get("related"), dict) else {}

    top_songs = [
        {
            "video_id": s.get("videoId"),
            "title": s.get("title"),
            "album": s.get("album", {}).get("name") if isinstance(s.get("album"), dict) else None,
            "duration": s.get("duration"),
        }
        for s in (songs_section.get("results") or [])
        if isinstance(s, dict) and s.get("videoId")
    ]
    albums = [
        {
            "browse_id": a.get("browseId"),
            "title": a.get("title"),
            "year": a.get("year"),
        }
        for a in (albums_section.get("results") or [])
        if isinstance(a, dict)
    ]
    singles = [
        {
            "browse_id": s.get("browseId"),
            "title": s.get("title"),
            "year": s.get("year"),
        }
        for s in (singles_section.get("results") or [])
        if isinstance(s, dict)
    ]
    related = [
        {
            "browse_id": r.get("browseId"),
            "name": r.get("title"),
            "subscribers": r.get("subscribers"),
        }
        for r in (related_section.get("results") or [])
        if isinstance(r, dict)
    ]

    return {
        "status": "matched",
        "name": raw.get("name"),
        "browse_id": browse_id,
        "channel_id": raw.get("channelId") or browse_id,
        "subscribers": raw.get("subscribers"),
        "monthly_listeners": raw.get("monthlyListeners"),
        "description": raw.get("description"),
        "top_songs": top_songs,
        "albums": albums,
        "singles": singles,
        "related_artists": related,
    }


def get_album_details(
    search_client: SearchClient,
    *,
    artist: str | None = None,
    album: str | None = None,
    browse_id: str | None = None,
) -> dict[str, Any]:
    """Fetch an album's metadata and tracklist by browse_id or artist+album (no OAuth required)."""
    clean_bid = browse_id.strip() if isinstance(browse_id, str) else ""
    if clean_bid:
        raw = call_ytmusic(f"fetching album '{clean_bid}'", search_client.get_album, clean_bid)
        if not isinstance(raw, dict):
            raise YTMusicSyncError(f"Unexpected response while fetching album '{clean_bid}'.")
        details = raw
        bid = clean_bid
    else:
        clean_artist = artist.strip() if isinstance(artist, str) else ""
        clean_album = album.strip() if isinstance(album, str) else ""
        if not clean_artist or not clean_album:
            raise YTMusicSyncError("Provide either 'browse_id' or both 'artist' and 'album'.")
        resolved = resolve_album(search_client, clean_artist, clean_album)
        if resolved["status"] != "matched":
            return resolved
        details = resolved["details"]
        bid = resolved["browse_id"]

    tracks = [
        {
            "track_number": t.get("trackNumber") or idx + 1,
            "video_id": t.get("videoId"),
            "title": t.get("title"),
            "artists": _extract_result_artists(t),
            "duration": t.get("duration"),
        }
        for idx, t in enumerate(details.get("tracks") or [])
        if isinstance(t, dict)
    ]

    return {
        "status": "matched",
        "browse_id": bid,
        "audio_playlist_id": details.get("audioPlaylistId"),
        "title": details.get("title"),
        "artists": _extract_result_artists(details),
        "year": details.get("year"),
        "track_count": details.get("trackCount") or len(tracks),
        "duration": details.get("duration"),
        "tracks": tracks,
    }


def delete_playlist_safe(
    api_client: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Delete an owned playlist (requires `confirm=True`; otherwise previews without deleting)."""
    resolved_id, resolved_name = _resolve_playlist_by_id_or_name(
        api_client,
        playlist_id=playlist_id,
        playlist_name=playlist_name,
    )
    if not confirm:
        return {
            "status": "confirmation_required",
            "confirmed": False,
            "playlist_id": resolved_id,
            "playlist_name": resolved_name,
            "message": (
                "Re-run delete_playlist with confirm=True to permanently delete this playlist."
            ),
        }

    call_ytmusic(
        f"deleting playlist '{resolved_id}'",
        api_client.delete_playlist,
        resolved_id,
    )
    return {
        "status": "deleted",
        "confirmed": True,
        "playlist_id": resolved_id,
        "playlist_name": resolved_name,
    }


def unsubscribe_artists(
    search_client: SearchClient,
    api_client: Any,
    *,
    artists: list[str] | None = None,
    channel_ids: list[str] | None = None,
    confirm: bool = False,
    delay_seconds: float = DEFAULT_SUBSCRIBE_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Unsubscribe from artists/channels (requires `confirm=True`; otherwise previews safely)."""
    if not artists and not channel_ids:
        raise YTMusicSyncError("Provide at least one entry in 'artists' or 'channel_ids'.")

    subs = call_ytmusic(
        "fetching library subscriptions",
        api_client.get_library_subscriptions,
        limit=None,
    )
    subs_by_channel: dict[str, dict[str, Any]] = {}
    subs_by_norm_name: dict[str, list[dict[str, Any]]] = {}
    for sub in subs or []:
        if not isinstance(sub, dict):
            continue
        cid = sub.get("channelId")
        if isinstance(cid, str) and cid.strip():
            subs_by_channel[cid.strip()] = sub
        title = sub.get("artist")
        if isinstance(title, str) and title.strip():
            key = _strip_leading_the(normalize_text(title))
            if key:
                subs_by_norm_name.setdefault(key, []).append(sub)

    results: list[dict[str, Any]] = []
    counts = {
        "unsubscribed": 0,
        "would_unsubscribe": 0,
        "not_subscribed": 0,
        "ambiguous": 0,
        "error": 0,
    }
    performed_writes = 0

    def _process_match(query: str, sub: dict[str, Any]) -> None:
        nonlocal performed_writes
        sub_id = sub.get("subscriptionId")
        cid = sub.get("channelId")
        name = sub.get("artist")
        if not isinstance(sub_id, str) or not sub_id:
            counts["error"] += 1
            results.append(
                {
                    "query": query,
                    "status": "error",
                    "artist_name": name,
                    "channel_id": cid,
                    "error": "Missing subscription ID for unsubscribe operation.",
                }
            )
            return

        if not confirm:
            counts["would_unsubscribe"] += 1
            results.append(
                {
                    "query": query,
                    "status": "would_unsubscribe",
                    "artist_name": name,
                    "channel_id": cid,
                    "subscription_id": sub_id,
                }
            )
            return

        if performed_writes > 0 and delay_seconds > 0:
            sleep_fn(delay_seconds)

        try:
            call_ytmusic(
                f"unsubscribing from '{name or cid}'",
                api_client.unsubscribe_subscription,
                sub_id,
            )
            performed_writes += 1
            counts["unsubscribed"] += 1
            results.append(
                {
                    "query": query,
                    "status": "unsubscribed",
                    "artist_name": name,
                    "channel_id": cid,
                    "subscription_id": sub_id,
                }
            )
        except Exception as exc:
            counts["error"] += 1
            results.append(
                {
                    "query": query,
                    "status": "error",
                    "artist_name": name,
                    "channel_id": cid,
                    "error": str(exc),
                }
            )

    seen_sub_ids: set[str] = set()

    for raw_cid in channel_ids or []:
        cid = raw_cid.strip() if isinstance(raw_cid, str) else ""
        if not cid:
            continue
        sub = subs_by_channel.get(cid)
        if not sub:
            counts["not_subscribed"] += 1
            results.append({"query": cid, "status": "not_subscribed", "channel_id": cid})
            continue
        sub_id = str(sub.get("subscriptionId") or cid)
        if sub_id in seen_sub_ids:
            continue
        seen_sub_ids.add(sub_id)
        _process_match(cid, sub)

    for raw_name in artists or []:
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name:
            continue
        # Match against current subscriptions directly first (zero extra search calls)
        key = _strip_leading_the(normalize_text(name))
        direct = subs_by_norm_name.get(key, [])
        if len(direct) == 1:
            sub = direct[0]
            sub_id = str(sub.get("subscriptionId") or sub.get("channelId") or name)
            if sub_id not in seen_sub_ids:
                seen_sub_ids.add(sub_id)
                _process_match(name, sub)
            continue
        if len(direct) > 1:
            counts["ambiguous"] += 1
            results.append(
                {
                    "query": name,
                    "status": "ambiguous",
                    "candidates": [
                        {"name": s.get("artist"), "channel_id": s.get("channelId")}
                        for s in direct
                    ],
                }
            )
            continue

        # Fall back to artist search to resolve channelId (e.g. if YouTube channel title differs slightly)
        resolved = resolve_artist(search_client, name)
        if resolved["status"] == "matched":
            sub = subs_by_channel.get(resolved["channel_id"]) or subs_by_channel.get(
                resolved["browse_id"]
            )
            if sub:
                sub_id = str(sub.get("subscriptionId") or sub.get("channelId") or name)
                if sub_id not in seen_sub_ids:
                    seen_sub_ids.add(sub_id)
                    _process_match(name, sub)
                continue
        elif resolved["status"] == "ambiguous":
            counts["ambiguous"] += 1
            results.append(
                {
                    "query": name,
                    "status": "ambiguous",
                    "candidates": resolved["candidates"],
                }
            )
            continue

        counts["not_subscribed"] += 1
        results.append({"query": name, "status": "not_subscribed"})

    return {
        "confirmed": confirm,
        "status": "completed" if confirm else "confirmation_required",
        "counts": counts,
        "results": results,
    }
