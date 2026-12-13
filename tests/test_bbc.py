"""Unit tests for the BBC Radio 6 Music HTML parser."""

from __future__ import annotations

import unittest
from pathlib import Path

from sixmusic.bbc import format_date_range, parse_bbc_playlist, parse_generic_bbc_playlist
from sixmusic.models import BBCParseError

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "bbc_6music_playlist.html"
RADIO2_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "bbc_radio2_playlist.html"


class TestBBCPlaylistParser(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture_html = FIXTURE_PATH.read_text(encoding="utf-8")

    def test_parses_date_range_and_playlist_name(self) -> None:
        playlist = parse_bbc_playlist(self.fixture_html)
        self.assertEqual(playlist.raw_date_range, "7 - 13 December 2026")
        self.assertEqual(playlist.short_date_range, "7-13 Dec 2026")
        self.assertEqual(playlist.playlist_name, "6 Music Playlist - 7-13 Dec 2026")

    def test_extracts_abc_lists_in_order_and_ignores_albums_of_the_year(self) -> None:
        playlist = parse_bbc_playlist(self.fixture_html)

        self.assertEqual(playlist.counts_by_tier, {"A": 12, "B": 14, "C": 3})
        self.assertEqual(len(playlist.tracks), 29)

        tiers = [t.list_tier for t in playlist.tracks]
        self.assertEqual(tiers, ["A"] * 12 + ["B"] * 14 + ["C"] * 3)

        # Verify Albums of the Year presenter picks were completely ignored.
        artists = {t.artist for t in playlist.tracks}
        self.assertNotIn("Jill Scott", artists)
        self.assertNotIn("The Leaf Library", artists)
        self.assertNotIn("Moses Boyd", artists)
        self.assertNotIn("Westside Cowboy", artists)

        # Spot-check first and last entries across lists, including entities and diacritics.
        self.assertEqual(playlist.tracks[0].artist, "BICEP")
        self.assertEqual(playlist.tracks[0].title, "Gas (feat. Lauren Duffus & SOARR)")
        self.assertEqual(playlist.tracks[-1].artist, "Spanish Horses")
        self.assertEqual(playlist.tracks[-1].title, "City I Believe")

        by_artist = {t.artist: t for t in playlist.tracks}
        self.assertIn("RÓIS", by_artist)
        self.assertEqual(by_artist["RÓIS"].title, "CITÍ")
        self.assertEqual(by_artist["Phoebe Bridgers"].title, "The Governor’s Waltz")

    def test_captures_new_bold_and_moved_arrow_flags(self) -> None:
        playlist = parse_bbc_playlist(self.fixture_html)
        by_artist = {t.artist: t for t in playlist.tracks}

        # Regular entry
        self.assertFalse(by_artist["BICEP"].is_new)
        self.assertFalse(by_artist["BICEP"].is_moved)

        # Bold = new addition
        self.assertTrue(by_artist["Phoebe Bridgers"].is_new)
        self.assertFalse(by_artist["Phoebe Bridgers"].is_moved)
        self.assertTrue(by_artist["Shygirl"].is_new)
        self.assertTrue(by_artist["Blondie"].is_new)
        self.assertTrue(by_artist["Ife Ogunjobi"].is_new)
        self.assertTrue(by_artist["Spanish Horses"].is_new)

        # Up arrow = moved category (and arrow is stripped from artist name)
        self.assertTrue(by_artist["Dermot Henry"].is_moved)
        self.assertFalse(by_artist["Dermot Henry"].is_new)
        self.assertEqual(by_artist["Dermot Henry"].title, "Pilots Licence")

        self.assertTrue(by_artist["Seun Kuti & Egypt 80"].is_moved)
        self.assertTrue(by_artist["Bricknasty"].is_moved)
        self.assertTrue(by_artist["UNIIQU3"].is_moved)

        new_tracks = [t for t in playlist.tracks if t.is_new]
        moved_tracks = [t for t in playlist.tracks if t.is_moved]
        self.assertEqual(len(new_tracks), 8)
        self.assertEqual(len(moved_tracks), 4)

    def test_handles_entry_that_is_both_new_and_moved(self) -> None:
        html = """
        <div data-content-block-type="prose">
          <div class="text--prose">
            <h2>14 - 20 September 2026</h2>
            <h2>A LIST</h2>
            <p><strong>&uarr; Self-Esteem - Prioritise Pleasure</strong></p>
            <p>&uarr; <strong>Alt-J - Breezeblocks - Radio Edit</strong></p>
          </div>
        </div>
        """
        playlist = parse_bbc_playlist(html)
        self.assertEqual(playlist.short_date_range, "14-20 Sep 2026")
        self.assertEqual(len(playlist.tracks), 2)

        first, second = playlist.tracks
        self.assertEqual(first.artist, "Self-Esteem")
        self.assertEqual(first.title, "Prioritise Pleasure")
        self.assertTrue(first.is_new)
        self.assertTrue(first.is_moved)

        self.assertEqual(second.artist, "Alt-J")
        self.assertEqual(second.title, "Breezeblocks - Radio Edit")
        self.assertTrue(second.is_new)
        self.assertTrue(second.is_moved)

    def test_format_date_range_variants(self) -> None:
        self.assertEqual(format_date_range("7 - 13 December 2026"), "7-13 Dec 2026")
        self.assertEqual(format_date_range("7 – 13 December 2026"), "7-13 Dec 2026")
        self.assertEqual(format_date_range("30 November - 6 December 2026"), "30 Nov-6 Dec 2026")
        self.assertEqual(
            format_date_range("28 December 2026 - 3 January 2027"),
            "28 Dec 2026-3 Jan 2027",
        )
        self.assertEqual(format_date_range("1 - 7 May 2026"), "1-7 May 2026")

    def test_raises_parse_error_when_missing_date_or_tracks(self) -> None:
        with self.assertRaises(BBCParseError):
            parse_bbc_playlist("<html><body><h2>A LIST</h2><p>A - B</p></body></html>")
        with self.assertRaises(BBCParseError) as ctx:
            parse_bbc_playlist(
                "<html><body><h2>7 - 13 December 2026</h2><p>Just intro text.</p></body></html>",
                url="https://www.bbc.co.uk/programmes/articles/empty",
            )
        self.assertIn("https://www.bbc.co.uk/programmes/articles/empty", str(ctx.exception))
        self.assertIn("No tracks could be parsed", str(ctx.exception))

    def test_radio2_fixture_parses_ordinal_date_and_skips_boilerplate(self) -> None:
        radio2_html = RADIO2_FIXTURE_PATH.read_text(encoding="utf-8")
        playlist = parse_bbc_playlist(radio2_html)

        self.assertEqual(playlist.raw_date_range, "12th-18th Dec 2026")
        self.assertEqual(playlist.short_date_range, "12th-18th Dec 2026")
        self.assertEqual(playlist.counts_by_tier, {"A": 11, "B": 9, "C": 5})
        self.assertEqual(len(playlist.tracks), 25)
        self.assertEqual(playlist.tracks[0].display_name, "Chaka Khan featuring Sia - Cool You Down")
        self.assertEqual(
            playlist.tracks[-1].display_name,
            "The Shapeshifters featuring Sharlene Hector - Everything's Changing",
        )
        artists = {t.artist for t in playlist.tracks}
        self.assertNotIn("Cliff Richard", artists)
        self.assertNotIn("BBC Sounds", artists)
        self.assertNotIn("BBC Radio 1", artists)

    def test_generic_fallback_parser_on_radio2_fixture(self) -> None:
        radio2_html = RADIO2_FIXTURE_PATH.read_text(encoding="utf-8")
        playlist = parse_generic_bbc_playlist(radio2_html)

        # Page order preserved, untiered metadata, boilerplate and Album of the Week skipped.
        self.assertGreaterEqual(len(playlist.tracks), 25)
        self.assertEqual(playlist.tracks[0].display_name, "Chaka Khan featuring Sia - Cool You Down")
        self.assertEqual(playlist.tracks[-1].display_name, "Olivia Rodrigo - take me home (4 christmas)")
        for track in playlist.tracks:
            self.assertIsNone(track.list_tier)
            self.assertFalse(track.is_new)
            self.assertFalse(track.is_moved)

        artists = {t.artist for t in playlist.tracks}
        self.assertNotIn("Cliff Richard", artists)
        self.assertNotIn("BBC Sounds", artists)
        self.assertNotIn("BBC Radio 2", artists)

    def test_tierless_bbc_article_falls_back_automatically_and_skips_prose(self) -> None:
        html = """
        <!DOCTYPE html>
        <html>
        <head><title>BBC - Radio 2 New Music Playlist</title></head>
        <body>
          <header><nav><a href="https://www.bbc.co.uk/sounds">BBC Sounds - Listen Live</a></nav></header>
          <main>
            <h1>Radio 2 New Music Playlist</h1>
            <div data-content-block-type="promotion">
              <p><a href="https://www.bbc.co.uk/sounds/brand/m001">Listen to Radio 2 - Live on BBC Sounds</a></p>
            </div>
            <div data-content-block-type="prose">
              <div class="text--prose">
                <h2>This Week's Tracks</h2>
                <p>Here is what we are playing this week - tune in every morning with Vernon Kay. Catch up anytime.</p>
                <img src="banner.jpg" alt="Radio 2" />
                <p>Chaka Khan featuring Sia - Cool You Down</p>
                <p><strong>Freya Skye - crushed</strong></p>
                <p>Sam Fender - You Can’t Always Get What You Want</p>
                <p><a href="https://www.bbc.co.uk/programmes/b006wr3p">Jo Whiley - BBC Radio 2</a></p>
                <h3>Album of the Week</h3>
                <p>Cliff Richard - Only Number Ones</p>
              </div>
            </div>
            <div data-content-block-type="links">
              <p><a href="https://www.bbc.co.uk/programmes/articles/abc">BBC Radio 6 Music - Playlist</a></p>
            </div>
          </main>
        </body>
        </html>
        """
        playlist = parse_bbc_playlist(html, url="https://www.bbc.co.uk/programmes/articles/example")

        self.assertFalse(playlist.is_tiered)
        self.assertEqual(playlist.playlist_name, "Radio 2 New Music Playlist")
        self.assertEqual(
            [t.display_name for t in playlist.tracks],
            [
                "Chaka Khan featuring Sia - Cool You Down",
                "Freya Skye - crushed",
                "Sam Fender - You Can’t Always Get What You Want",
            ],
        )
        for track in playlist.tracks:
            self.assertIsNone(track.list_tier)
            self.assertFalse(track.is_new)
            self.assertFalse(track.is_moved)


if __name__ == "__main__":
    unittest.main()
