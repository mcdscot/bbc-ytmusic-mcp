"""Unit tests for YouTube Music track matching logic."""

from __future__ import annotations

import unittest
from typing import Any

from sixmusic.matcher import match_track, match_tracks
from sixmusic.models import Track


class FakeSearchClient:
    """Offline mock of ytmusicapi.YTMusic.search()."""

    def __init__(
        self,
        responses: dict[tuple[str, str | None], list[dict[str, Any]]],
    ) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str | None]] = []

    def search(
        self,
        query: str,
        filter: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append((query, filter))
        return self._responses.get((query, filter), [])


class TestTrackMatcher(unittest.TestCase):
    def test_prefers_top_song_result_when_artist_matches(self) -> None:
        track = Track(artist="Shygirl", title="Eternal", list_tier="A", is_new=True)
        query = "Shygirl Eternal"
        yt = FakeSearchClient(
            {
                (query, "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_top_song",
                        "title": "Eternal",
                        "artists": [{"name": "Shygirl"}],
                    },
                    {
                        "resultType": "song",
                        "videoId": "vid_second_song",
                        "title": "Eternal (Single Version)",
                        "artists": [{"name": "Shygirl"}],
                    },
                ]
            }
        )

        result = match_track(yt, track)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.video_id, "vid_top_song")
        self.assertFalse(result.used_fallback)
        # Should NOT issue an unfiltered fallback call when filter="songs" succeeded.
        self.assertEqual(yt.calls, [(query, "songs")])

    def test_tolerates_feat_credits_and_multi_artist_credits(self) -> None:
        track = Track(
            artist="BICEP",
            title="Gas (feat. Lauren Duffus & SOARR)",
            list_tier="A",
        )
        query = "BICEP Gas (feat. Lauren Duffus & SOARR)"
        yt = FakeSearchClient(
            {
                (query, "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_bicep_gas",
                        "title": "Gas",
                        "artists": [
                            {"name": "Bicep"},
                            {"name": "Lauren Duffus"},
                            {"name": "SOARR"},
                        ],
                    }
                ]
            }
        )

        result = match_track(yt, track)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.video_id, "vid_bicep_gas")

    def test_tolerates_punctuation_apostrophes_diacritics_and_uk_us_spelling(self) -> None:
        tracks = [
            Track(artist="Phoebe Bridgers", title="The Governor’s Waltz", list_tier="A"),
            Track(artist="Dermot Henry", title="Pilots Licence", list_tier="A", is_moved=True),
            Track(artist="RÓIS", title="CITÍ", list_tier="B"),
            Track(artist="Capo Lee & Pa Salieu", title="What’s Wrong?", list_tier="B"),
        ]
        yt = FakeSearchClient(
            {
                ("Phoebe Bridgers The Governor’s Waltz", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_phoebe",
                        "title": "The Governor's Waltz",
                        "artists": [{"name": "Phoebe Bridgers"}],
                    }
                ],
                ("Dermot Henry Pilots Licence", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_dermot",
                        "title": "Pilot's License",
                        "artists": [{"name": "Dermot Henry"}],
                    }
                ],
                ("RÓIS CITÍ", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_rois",
                        "title": "CITI",
                        "artists": [{"name": "ROIS"}],
                    }
                ],
                ("Capo Lee & Pa Salieu What’s Wrong?", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_capo",
                        "title": "What's Wrong",
                        "artists": [{"name": "Capo Lee"}, {"name": "Pa Salieu"}],
                    }
                ],
            }
        )

        summary = match_tracks(yt, tracks)
        self.assertEqual(len(summary.unmatched), 0)
        self.assertEqual(
            [m.video_id for m in summary.matched],
            ["vid_phoebe", "vid_dermot", "vid_rois", "vid_capo"],
        )

    def test_falls_back_to_unfiltered_search_when_no_song_result(self) -> None:
        track = Track(artist="Factory Floor", title="Continuation", list_tier="A")
        query = "Factory Floor Continuation"
        yt = FakeSearchClient(
            {
                (query, "songs"): [],
                (query, None): [
                    {
                        "resultType": "album",
                        "browseId": "MPREb_album",
                        "title": "Continuation",
                        "artists": [{"name": "Factory Floor"}],
                    },
                    {
                        "resultType": "video",
                        "videoId": "vid_ff_official",
                        "title": "Factory Floor - Continuation (Official Video)",
                        "artists": [{"name": "DFA Records"}],
                    },
                ],
            }
        )

        result = match_track(yt, track)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.video_id, "vid_ff_official")
        self.assertEqual(result.result_type, "video")
        self.assertTrue(result.used_fallback)
        self.assertEqual(yt.calls, [(query, "songs"), (query, None)])

    def test_never_matches_wrong_artist_and_collects_unmatched(self) -> None:
        matched_track = Track(artist="Blondie", title="Come Back Home", list_tier="B", is_new=True)
        wrong_artist_track = Track(artist="Spanish Horses", title="City I Believe", list_tier="C")
        karaoke_only_track = Track(artist="Sampa The Great", title="Location", list_tier="A")

        yt = FakeSearchClient(
            {
                ("Blondie Come Back Home", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_wrong_first",
                        "title": "Come Back Home",
                        "artists": [{"name": "Completely Different Band"}],
                    },
                    {
                        "resultType": "song",
                        "videoId": "vid_blondie",
                        "title": "Come Back Home",
                        "artists": [{"name": "Blondie"}],
                    },
                ],
                ("Spanish Horses City I Believe", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_wrong_artist",
                        "title": "City I Believe",
                        "artists": [{"name": "Totally Unrelated Artist"}],
                    }
                ],
                ("Spanish Horses City I Believe", None): [
                    {
                        "resultType": "video",
                        "videoId": "vid_wrong_artist_vid",
                        "title": "Other Artist - City I Believe",
                        "artists": [{"name": "Other Artist"}],
                    }
                ],
                ("Sampa The Great Location", "songs"): [
                    {
                        "resultType": "song",
                        "videoId": "vid_karaoke",
                        "title": "Location (Karaoke Version)",
                        "artists": [{"name": "Sampa The Great"}],
                    }
                ],
                ("Sampa The Great Location", None): [],
            }
        )

        summary = match_tracks(yt, [matched_track, wrong_artist_track, karaoke_only_track])
        self.assertEqual(len(summary.matched), 1)
        self.assertEqual(summary.matched[0].video_id, "vid_blondie")
        self.assertEqual(summary.unmatched, (wrong_artist_track, karaoke_only_track))


if __name__ == "__main__":
    unittest.main()
