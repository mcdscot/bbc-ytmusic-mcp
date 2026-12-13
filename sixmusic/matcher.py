"""Match BBC Radio 6 Music tracks against YouTube Music search results."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Iterable, Protocol

from sixmusic.models import MatchSummary, MatchedTrack, Track

_FEAT_PAREN_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+[^\)\]]+[\)\]]",
    re.IGNORECASE,
)
_FEAT_TRAILING_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$",
    re.IGNORECASE,
)
_BENIGN_SUFFIX_PAREN_RE = re.compile(
    r"\s*[\(\[]\s*(?:"
    r"official(?:\s+music|\s+lyric|\s+audio|\s+hd|\s+4k)?\s*(?:video|audio|visuali[sz]er)|"
    r"music\s+video|lyric\s+video|audio|visuali[sz]er|"
    r"single\s+(?:version|edit)|album\s+version|radio\s+edit|"
    r"explicit|clean|hd|4k|hq|full\s+song"
    r")\s*[\)\]]",
    re.IGNORECASE,
)
_BENIGN_SUFFIX_DASH_RE = re.compile(
    r"\s*(?:[-–—|]|//)\s*(?:"
    r"official(?:\s+music|\s+lyric|\s+audio)?\s*(?:video|audio|visuali[sz]er)|"
    r"single\s+(?:version|edit)|album\s+version|radio\s+edit|lyric\s+video|audio"
    r")\s*$",
    re.IGNORECASE,
)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:,|;|&|\+|\band\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b|\bvs\.?\b|×)\s*",
    re.IGNORECASE,
)
_VIDEO_TITLE_SPLIT_RE = re.compile(r"\s+[-–—]\s+")
_APOSTROPHE_RE = re.compile(r"['’‘`´]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_VIDEO_CHANNEL_SUFFIX_RE = re.compile(r"\s*(?:-\s*topic|official|music)\s*$", re.IGNORECASE)

_DISQUALIFYING_MODIFIERS = (
    "karaoke",
    "tribute",
    "cover",
    "instrumental",
    "sped up",
    "slowed",
    "nightcore",
    "8d audio",
    "reaction",
    "tutorial",
    "guitar lesson",
    "piano version",
    "a cappella",
    "acapella",
    "remix",
)


class SearchClient(Protocol):
    """Minimal protocol satisfied by ytmusicapi.YTMusic for searching."""

    def search(
        self,
        query: str,
        filter: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]: ...


def normalize_text(text: str) -> str:
    """Normalize text for accent-, case-, apostrophe-, and punctuation-tolerant matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = ascii_folded.casefold()
    no_apostrophes = _APOSTROPHE_RE.sub("", lowered)
    with_and = no_apostrophes.replace("&", " and ").replace("+", " and ")
    cleaned = _NON_ALNUM_RE.sub(" ", with_and)
    return " ".join(cleaned.split())


def strip_feat(text: str) -> str:
    """Remove featured-artist credits like '(feat. ...)' or 'ft. ...' from a title."""
    result = _FEAT_PAREN_RE.sub("", text)
    result = _FEAT_TRAILING_RE.sub("", result)
    return " ".join(result.split()).strip()


def strip_benign_suffixes(title: str) -> str:
    """Remove benign YouTube/release suffixes such as '(Official Video)' or '(Radio Edit)'."""
    prev = None
    current = title
    while current != prev:
        prev = current
        current = _BENIGN_SUFFIX_PAREN_RE.sub("", current)
        current = _BENIGN_SUFFIX_DASH_RE.sub("", current)
        current = " ".join(current.split()).strip()
    return current


def _strip_leading_the(normalized: str) -> str:
    if normalized.startswith("the ") and len(normalized) > 5:
        return normalized[4:]
    return normalized


def _split_artist_names(raw_artist: str) -> list[str]:
    parts = [normalize_text(p) for p in _ARTIST_SPLIT_RE.split(raw_artist)]
    return [p for p in parts if p]


def _artist_tokens_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    a_no_the = _strip_leading_the(a)
    b_no_the = _strip_leading_the(b)
    if a_no_the == b_no_the:
        return True
    a_compact = a_no_the.replace(" ", "")
    b_compact = b_no_the.replace(" ", "")
    if min(len(a_compact), len(b_compact)) >= 4 and a_compact == b_compact:
        return True
    if min(len(a_no_the), len(b_no_the)) >= 6:
        return SequenceMatcher(None, a_no_the, b_no_the).ratio() >= 0.92
    return False


def _clean_video_channel_name(name: str) -> str:
    cleaned = _VIDEO_CHANNEL_SUFFIX_RE.sub("", name).strip()
    normalized = normalize_text(cleaned)
    if normalized.endswith("vevo") and len(normalized) > 6:
        normalized = normalized[:-4].strip()
    return normalized


def _extract_result_artists(result: dict[str, Any]) -> list[str]:
    artists = result.get("artists") or []
    names: list[str] = []
    for entry in artists:
        if isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        elif isinstance(entry, str) and entry.strip():
            names.append(entry.strip())
    return names


def _match_artists(
    bbc_artist: str,
    ytm_artists: list[str],
    ytm_title: str,
    result_type: str,
) -> tuple[bool, float, str | None]:
    """Verify whether a YouTube Music candidate matches the BBC track's artist.

    Returns (matched, score, extracted_video_title_override).
    """
    bbc_full = normalize_text(bbc_artist)
    bbc_parts = _split_artist_names(bbc_artist)
    if not bbc_full:
        return False, 0.0, None

    ytm_normalized: list[str] = []
    ytm_split: list[str] = []
    for name in ytm_artists:
        norm = normalize_text(name)
        if norm:
            ytm_normalized.append(norm)
            ytm_split.extend(_split_artist_names(name))
        if result_type == "video":
            channel_clean = _clean_video_channel_name(name)
            if channel_clean and channel_clean not in ytm_normalized:
                ytm_normalized.append(channel_clean)
                ytm_split.extend(_split_artist_names(channel_clean))

    ytm_joined = normalize_text(" & ".join(ytm_artists))
    ytm_title_norm = normalize_text(ytm_title)

    # 1. Full artist string match (handles single artists and bands with '&' like 'Seun Kuti & Egypt 80').
    if ytm_joined and _artist_tokens_match(bbc_full, ytm_joined):
        return True, 1.0, None
    for idx, ytm_name in enumerate(ytm_normalized):
        if _artist_tokens_match(bbc_full, ytm_name):
            return True, (1.0 if idx == 0 else 0.94), None

    # 2. Multi-artist BBC credit (e.g. 'Capo Lee & Pa Salieu' or 'Artist feat. Guest').
    if len(bbc_parts) > 1:
        primary = bbc_parts[0]
        primary_matches = any(_artist_tokens_match(primary, yp) for yp in ytm_normalized + ytm_split)
        if primary_matches:
            all_present = all(
                any(_artist_tokens_match(part, yp) for yp in ytm_normalized + ytm_split)
                or part in ytm_title_norm
                for part in bbc_parts
            )
            if all_present:
                return True, 0.98, None
            # Handle bands where YouTube Music credits only the lead artist (e.g. 'Seun Kuti' for 'Seun Kuti & Egypt 80').
            if len(primary) >= 3:
                return True, 0.90, None

    # 3. Single BBC artist appearing among multiple YTM artists (e.g. YTM splits featured artists into artists[]).
    if len(bbc_parts) == 1:
        single = bbc_parts[0]
        for idx, yp in enumerate(ytm_normalized):
            if _artist_tokens_match(single, yp):
                return True, (1.0 if idx == 0 else 0.92), None
        for yp in ytm_split:
            if _artist_tokens_match(single, yp):
                return True, 0.92, None

    # 4. Unfiltered video fallback: label/official uploads titled "Artist - Track (Official Video)".
    if result_type == "video":
        parts = _VIDEO_TITLE_SPLIT_RE.split(ytm_title.strip(), maxsplit=1)
        if len(parts) == 2:
            vid_artist, vid_title = parts[0].strip(), parts[1].strip()
            matched, _, _ = _match_artists(bbc_artist, [vid_artist], vid_title, result_type="song")
            if matched:
                return True, 0.88, vid_title

    return False, 0.0, None


def _has_disqualifying_modifier(bbc_title: str, ytm_title: str) -> bool:
    bbc_norm = f" {normalize_text(bbc_title)} "
    ytm_norm = f" {normalize_text(ytm_title)} "
    for modifier in _DISQUALIFYING_MODIFIERS:
        token = f" {modifier} "
        if token in ytm_norm and token not in bbc_norm:
            return True
    return False


def _match_titles(bbc_title: str, ytm_title: str) -> tuple[bool, float]:
    """Compare BBC track title against YouTube Music candidate title."""
    if _has_disqualifying_modifier(bbc_title, ytm_title):
        return False, 0.0

    bbc_full = normalize_text(bbc_title)
    ytm_full = normalize_text(strip_benign_suffixes(ytm_title))
    if bbc_full and bbc_full == ytm_full:
        return True, 1.0

    bbc_core = normalize_text(strip_feat(bbc_title))
    ytm_core = normalize_text(strip_benign_suffixes(strip_feat(ytm_title)))
    if not bbc_core or not ytm_core:
        return False, 0.0

    if bbc_core == ytm_core:
        return True, 0.99

    bbc_compact = bbc_core.replace(" ", "")
    ytm_compact = ytm_core.replace(" ", "")
    if min(len(bbc_compact), len(ytm_compact)) >= 5 and bbc_compact == ytm_compact:
        return True, 0.96

    # Allow minor spelling differences (e.g. UK "Licence" vs US "License") for non-tiny titles.
    if min(len(bbc_core), len(ytm_core)) >= 6:
        ratio = SequenceMatcher(None, bbc_core, ytm_core).ratio()
        if ratio >= 0.86:
            return True, ratio

    return False, 0.0


def _pick_best_candidate(
    track: Track,
    results: list[dict[str, Any]],
    *,
    allowed_types: set[str],
    used_fallback: bool,
) -> MatchedTrack | None:
    scored: list[tuple[tuple[int, int, int, float], MatchedTrack]] = []

    for index, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        video_id = item.get("videoId")
        ytm_title = item.get("title")
        if not isinstance(video_id, str) or not video_id.strip():
            continue
        if not isinstance(ytm_title, str) or not ytm_title.strip():
            continue

        raw_type = item.get("resultType")
        result_type = raw_type.lower() if isinstance(raw_type, str) else "song"
        if result_type not in allowed_types:
            continue

        ytm_artists = _extract_result_artists(item)
        artist_ok, artist_score, title_override = _match_artists(
            track.artist,
            ytm_artists,
            ytm_title,
            result_type,
        )
        if not artist_ok:
            continue

        effective_title = title_override if title_override is not None else ytm_title
        title_ok, title_score = _match_titles(track.title, effective_title)
        if not title_ok:
            continue

        is_song = 1 if result_type == "song" else 0
        is_clean = 1 if (title_score >= 0.95 and artist_score >= 0.90) else 0
        # Prefer songs over videos, clean matches over fuzzy matches, and earlier
        # YouTube Music search results (top song result wins when artist matches).
        sort_key = (is_song, is_clean, -index, round(artist_score + title_score, 4))

        candidate = MatchedTrack(
            track=track,
            video_id=video_id.strip(),
            ytm_title=ytm_title.strip(),
            ytm_artists=tuple(ytm_artists),
            result_type=result_type,
            used_fallback=used_fallback,
        )
        scored.append((sort_key, candidate))

    if not scored:
        return None

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def match_track(yt: SearchClient, track: Track) -> MatchedTrack | None:
    """Match a single BBC track on YouTube Music.

    Searches with filter="songs" first, falling back to an unfiltered search if
    no confident song match is found. Returns None when no confident match exists.
    """
    query = f"{track.artist} {track.title}"

    song_results = yt.search(query, filter="songs")
    song_match = _pick_best_candidate(
        track,
        song_results or [],
        allowed_types={"song"},
        used_fallback=False,
    )
    if song_match is not None:
        return song_match

    fallback_results = yt.search(query)
    return _pick_best_candidate(
        track,
        fallback_results or [],
        allowed_types={"song", "video"},
        used_fallback=True,
    )


def match_tracks(yt: SearchClient, tracks: Iterable[Track]) -> MatchSummary:
    """Match an ordered sequence of BBC tracks against YouTube Music."""
    matched: list[MatchedTrack] = []
    unmatched: list[Track] = []

    for track in tracks:
        result = match_track(yt, track)
        if result is not None:
            matched.append(result)
        else:
            unmatched.append(track)

    return MatchSummary(matched=tuple(matched), unmatched=tuple(unmatched))
