"""Fetch and parse BBC Radio 6 Music and generic BBC programmes playlist pages."""

from __future__ import annotations

import re
from typing import Iterable

import requests
from bs4 import BeautifulSoup, Tag

from sixmusic.models import BBCParseError, BBCPlaylist, ListTier, Track

BBC_PLAYLIST_URL = "https://www.bbc.co.uk/6music/playlist"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_BLOCK_TAGS = (*_HEADING_TAGS, "p", "li")
_NON_CONTENT_BLOCK_TYPES = frozenset({"links", "promotion", "image", "embed"})
_IGNORED_ANCESTOR_TAGS = frozenset({"nav", "header", "footer", "aside", "script", "style"})

_LIST_HEADING_RE = re.compile(r"^\s*([ABC])\s+LIST\s*$", re.IGNORECASE)
_ALBUM_HEADING_RE = re.compile(r"\bALBUMS?\b", re.IGNORECASE)
_ARROW_PREFIX_RE = re.compile(r"^[\s\u00a0]*[↑⬆▲⇧]+[\s\u00a0]*")
_TRACK_SPLIT_RE = re.compile(r"\s+[-–—]\s+")

_BOILERPLATE_PHRASES = (
    "bbc sounds",
    "listen live",
    "listen to ",
    "new additions are in",
    "moved category",
    "all playlists",
    "selected by ",
    "subscribe",
    "cookie",
    "privacy policy",
    "terms of use",
    "bbc radio 1",
    "bbc radio 2",
    "bbc radio 6",
    "bbc 1xtra",
    "bbc asian network",
    "follow us",
    "catch up on",
)
_SENTENCE_BREAK_RE = re.compile(r"\.\s+[A-Z]")

_MONTH_ABBREV: dict[str, str] = {
    "january": "Jan",
    "jan": "Jan",
    "february": "Feb",
    "feb": "Feb",
    "march": "Mar",
    "mar": "Mar",
    "april": "Apr",
    "apr": "Apr",
    "may": "May",
    "june": "Jun",
    "jun": "Jun",
    "july": "Jul",
    "jul": "Jul",
    "august": "Aug",
    "aug": "Aug",
    "september": "Sep",
    "sept": "Sep",
    "sep": "Sep",
    "october": "Oct",
    "oct": "Oct",
    "november": "Nov",
    "nov": "Nov",
    "december": "Dec",
    "dec": "Dec",
}

_MONTH_PATTERN = "|".join(sorted(_MONTH_ABBREV.keys(), key=len, reverse=True))
_DATE_HEADING_RE = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\b.*\b(?:{_MONTH_PATTERN})\b",
    re.IGNORECASE,
)


def fetch_bbc_playlist_html(
    url: str = BBC_PLAYLIST_URL,
    *,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> str:
    """Download the raw HTML of a BBC playlist page."""
    requester = session if session is not None else requests
    response = requester.get(
        url,
        headers={"User-Agent": DEFAULT_USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.text


def fetch_bbc_playlist(
    url: str = BBC_PLAYLIST_URL,
    *,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> BBCPlaylist:
    """Fetch and parse a BBC playlist page (6 Music A/B/C or generic BBC article)."""
    html = fetch_bbc_playlist_html(url=url, timeout=timeout, session=session)
    return parse_bbc_playlist(html, url=url)


def format_date_range(raw_date_range: str) -> str:
    """Format a BBC date range heading into a compact playlist suffix.

    Examples:
        "7 - 13 December 2026" -> "7-13 Dec 2026"
        "12th-18th Dec 2026" -> "12th-18th Dec 2026"
        "30 November - 6 December 2026" -> "30 Nov-6 Dec 2026"
        "28 December 2026 - 3 January 2027" -> "28 Dec 2026-3 Jan 2027"
    """
    cleaned = _collapse_whitespace(raw_date_range)
    cleaned = re.sub(r"\s*[–—-]\s*", "-", cleaned)

    def _replace_month(match: re.Match[str]) -> str:
        return _MONTH_ABBREV[match.group(0).lower()]

    return re.sub(
        rf"\b(?:{_MONTH_PATTERN})\b",
        _replace_month,
        cleaned,
        flags=re.IGNORECASE,
    )


def parse_bbc_playlist(html: str, *, url: str | None = None) -> BBCPlaylist:
    """Parse a BBC playlist page.

    Uses the 6 Music tiered (A/B/C LIST) parser first when A/B/C headings are
    present, falling back to the generic BBC programmes-article parser for
    tier-less playlist pages.
    """
    soup = BeautifulSoup(html, "html.parser")
    if _has_tiered_headings(soup):
        return _parse_tiered_playlist(soup, url=url)

    return _parse_generic_playlist(soup, url=url)


def parse_generic_bbc_playlist(html: str, *, url: str | None = None) -> BBCPlaylist:
    """Parse a BBC programmes-article playlist page without requiring A/B/C tiers.

    Extracts 'Artist - Track title' entries in page order with list_tier=None,
    is_new=False, is_moved=False, skipping headings, intro prose, links to BBC
    programmes/Sounds, and album sections.
    """
    soup = BeautifulSoup(html, "html.parser")
    return _parse_generic_playlist(soup, url=url)


def _has_tiered_headings(soup: BeautifulSoup) -> bool:
    return any(
        _LIST_HEADING_RE.match(_extract_clean_text(heading))
        for heading in soup.find_all(_HEADING_TAGS)
    )


def _parse_tiered_playlist(soup: BeautifulSoup, *, url: str | None = None) -> BBCPlaylist:
    """Parse a tiered BBC playlist page organised into A LIST, B LIST, and C LIST."""
    container = _find_tiered_playlist_container(soup)
    page_title = _extract_page_title(soup)

    raw_date_range: str | None = None
    current_tier: ListTier | None = None
    tracks_by_tier: dict[ListTier, list[Track]] = {"A": [], "B": [], "C": []}

    for tag in _iter_leaf_blocks(container):
        text = _extract_clean_text(tag)
        if not text:
            continue

        if tag.name in _HEADING_TAGS:
            tier_match = _LIST_HEADING_RE.match(text)
            if tier_match:
                current_tier = tier_match.group(1).upper()  # type: ignore[assignment]
            else:
                if current_tier is None and raw_date_range is None and _DATE_HEADING_RE.search(text):
                    raw_date_range = text
                # Any non-A/B/C heading (e.g. "ALBUMS OF THE YEAR - PRESENTER PICKS")
                # ends the active rotation list so album picks are ignored.
                current_tier = None
            continue

        if current_tier is None:
            continue

        track = _parse_tiered_track_element(tag, text, current_tier)
        if track is not None:
            tracks_by_tier[current_tier].append(track)

    if raw_date_range is None:
        raw_date_range = _find_fallback_date_heading(soup)

    location = f" from {url}" if url else ""
    if raw_date_range is None:
        raise BBCParseError(
            f"Could not find the weekly date range heading on the BBC playlist page{location}."
        )

    ordered_tracks = tuple(tracks_by_tier["A"] + tracks_by_tier["B"] + tracks_by_tier["C"])
    if not ordered_tracks:
        raise BBCParseError(
            f"No tracks could be parsed{location} (found A/B/C headings but no valid 'Artist - Title' entries)."
        )

    return BBCPlaylist(
        raw_date_range=raw_date_range,
        short_date_range=format_date_range(raw_date_range),
        tracks=ordered_tracks,
        page_title=page_title,
    )


def _parse_generic_playlist(soup: BeautifulSoup, *, url: str | None = None) -> BBCPlaylist:
    """Fallback parser for BBC programmes-article playlist pages without A/B/C tiers."""
    containers = _find_generic_content_containers(soup)
    page_title = _extract_page_title(soup)
    raw_date_range = _find_fallback_date_heading(soup) or ""

    tracks: list[Track] = []
    for container in containers:
        in_album_section = False
        for tag in _iter_leaf_blocks(container):
            if _is_inside_ignored_region(tag):
                continue

            text = _extract_clean_text(tag)
            if not text:
                continue

            if tag.name in _HEADING_TAGS:
                in_album_section = bool(_ALBUM_HEADING_RE.search(text))
                continue

            if in_album_section:
                continue

            track = _parse_generic_track_element(tag, text)
            if track is not None:
                tracks.append(track)

    if not tracks:
        location = f" from {url}" if url else ""
        raise BBCParseError(
            f"No tracks could be parsed{location}. Expected either A/B/C list sections "
            "or 'Artist - Track title' entries in the article body."
        )

    return BBCPlaylist(
        raw_date_range=raw_date_range,
        short_date_range=format_date_range(raw_date_range) if raw_date_range else "",
        tracks=tuple(tracks),
        page_title=page_title,
    )


def _find_tiered_playlist_container(soup: BeautifulSoup) -> Tag:
    """Locate the main prose block containing the A/B/C playlist lists."""
    candidates = soup.select('div[data-content-block-type="prose"] .text--prose')
    for candidate in candidates:
        if any(_LIST_HEADING_RE.match(_extract_clean_text(h)) for h in candidate.find_all(_HEADING_TAGS)):
            return candidate

    for candidate in soup.select(".text--prose"):
        if any(_LIST_HEADING_RE.match(_extract_clean_text(h)) for h in candidate.find_all(_HEADING_TAGS)):
            return candidate

    return soup


def _find_generic_content_containers(soup: BeautifulSoup) -> list[Tag]:
    """Locate the main article prose containers, excluding nav/links/promotion blocks."""
    prose_blocks = soup.select('div[data-content-block-type="prose"] .text--prose')
    if prose_blocks:
        return prose_blocks

    generic_prose = soup.select(".text--prose")
    if generic_prose:
        return generic_prose

    main = soup.find("main") or soup.find("article")
    if main is not None:
        return [main]

    return [soup.body or soup]


def _is_inside_ignored_region(tag: Tag) -> bool:
    for parent in tag.parents:
        if not isinstance(parent, Tag):
            continue
        if parent.name in _IGNORED_ANCESTOR_TAGS:
            return True
        block_type = parent.get("data-content-block-type")
        if isinstance(block_type, str) and block_type.lower() in _NON_CONTENT_BLOCK_TYPES:
            return True
    return False


def _iter_leaf_blocks(container: Tag) -> Iterable[Tag]:
    """Yield headings and leaf paragraph/list-item elements in document order.

    BBC's HTML sometimes omits closing </p> tags before <h2> headings (e.g.
    `<p><h2 class="beta">A LIST</h2><p>Artist - Title</p>`), which causes
    Python's html.parser to nest subsequent blocks inside the outer <p>.
    Skipping non-heading elements that wrap nested block elements recovers the
    exact flat sequence of headings and track entries.
    """
    for tag in container.find_all(_BLOCK_TAGS):
        if tag.name not in _HEADING_TAGS and tag.find(_BLOCK_TAGS) is not None:
            continue
        yield tag


def _find_fallback_date_heading(soup: BeautifulSoup) -> str | None:
    for heading in soup.find_all(_HEADING_TAGS):
        if _is_inside_ignored_region(heading):
            continue
        text = _extract_clean_text(heading)
        if _DATE_HEADING_RE.search(text):
            return text
    return None


def _extract_page_title(soup: BeautifulSoup) -> str | None:
    for h1 in soup.find_all("h1"):
        if _is_inside_ignored_region(h1):
            continue
        text = _extract_clean_text(h1)
        if text:
            return text

    if soup.title is not None:
        raw = _collapse_whitespace(soup.title.get_text(" ", strip=True))
        cleaned = re.sub(r"^BBC(?:\s+Radio\s+[^-]+)?\s*[-–—]\s*", "", raw, flags=re.IGNORECASE)
        if cleaned:
            return cleaned

    return None


def _parse_tiered_track_element(tag: Tag, text: str, tier: ListTier) -> Track | None:
    """Parse a single track paragraph/list item inside an A/B/C list."""
    is_new = _has_bold_text(tag)

    arrow_match = _ARROW_PREFIX_RE.match(text)
    is_moved = arrow_match is not None
    cleaned = _ARROW_PREFIX_RE.sub("", text, count=1).strip()

    parts = _TRACK_SPLIT_RE.split(cleaned, maxsplit=1)
    if len(parts) != 2:
        return None

    artist = _collapse_whitespace(parts[0])
    title = _collapse_whitespace(parts[1])
    if not artist or not title:
        return None

    return Track(
        artist=artist,
        title=title,
        list_tier=tier,
        is_new=is_new,
        is_moved=is_moved,
    )


def _parse_generic_track_element(tag: Tag, text: str) -> Track | None:
    """Parse a candidate 'Artist - Track title' line from a generic BBC article."""
    if _is_boilerplate_element(tag, text):
        return None

    cleaned = _ARROW_PREFIX_RE.sub("", text, count=1).strip()
    if len(cleaned) > 220:
        return None

    parts = _TRACK_SPLIT_RE.split(cleaned, maxsplit=1)
    if len(parts) != 2:
        return None

    artist = _collapse_whitespace(parts[0])
    title = _collapse_whitespace(parts[1])
    if not artist or not title:
        return None
    if len(artist) > 110 or len(title) > 140:
        return None
    if _SENTENCE_BREAK_RE.search(cleaned):
        return None
    if cleaned.endswith(".") and len(cleaned.split()) > 12:
        return None
    if _DATE_HEADING_RE.search(cleaned):
        return None

    return Track(
        artist=artist,
        title=title,
        list_tier=None,
        is_new=False,
        is_moved=False,
    )


def _is_boilerplate_element(tag: Tag, text: str) -> bool:
    lowered = text.lower()
    if any(phrase in lowered for phrase in _BOILERPLATE_PHRASES):
        return True

    # Skip elements that are primarily navigation/programme links.
    links = tag.find_all("a")
    if links:
        link_text = _collapse_whitespace(" ".join(a.get_text(" ", strip=True) for a in links))
        hrefs = " ".join(str(a.get("href") or "").lower() for a in links)
        if "bbc.co.uk/sounds" in hrefs or "bbc.co.uk/programmes" in hrefs:
            return True
        if link_text and len(link_text) >= int(len(text) * 0.8):
            return True

    return False


def _has_bold_text(tag: Tag) -> bool:
    for bold in tag.find_all(["strong", "b"]):
        if _collapse_whitespace(bold.get_text(" ", strip=True)):
            return True
    return False


def _extract_clean_text(tag: Tag) -> str:
    raw = tag.get_text(" ", strip=True)
    return _collapse_whitespace(raw)


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"[\s\u00a0]+", " ", value).strip()
