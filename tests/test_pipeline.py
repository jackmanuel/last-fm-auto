# tests/test_pipeline.py
"""
Unit tests for the TrackPipeline class and its matching strategies.
"""
import unittest
from unittest.mock import patch

from last_fm_auto import config, lastfm_client, preprocessing
from last_fm_auto.pipeline import TrackPipeline


class TrackPipelineYouTubeChannelTests(unittest.TestCase):
    def test_uses_strong_youtube_channel_artist_hint_for_title_only_video(self):
        original_artist_list = preprocessing.ARTIST_LIST
        preprocessing.ARTIST_LIST = ["Known Artist"]
        try:
            pipeline = TrackPipeline.from_default_config(
                searchable_tracks=[
                    {"track": "Darkness", "artist": "Known Artist"},
                    {"track": "Darkness", "artist": "Popular Wrong Artist"},
                ]
            )

            match = pipeline.execute(
                original_query="https://www.youtube.com/watch?v=example",
                resolved_title="Darkness",
                youtube_channel="Known Artist - Topic",
                verbose=False,
            )
        finally:
            preprocessing.ARTIST_LIST = original_artist_list

        self.assertEqual(match, {"name": "Darkness", "artist": "Known Artist"})


class TrackPipelineQueryPreparationTests(unittest.TestCase):
    def test_preserves_query_when_raw_artist_match_exists_before_abbreviation(self):
        original_artist_list = preprocessing.ARTIST_LIST
        preprocessing.ARTIST_LIST = ["Earl Sweatshirt"]
        try:
            pipeline = TrackPipeline.from_default_config(searchable_tracks=[])

            queries = pipeline._prepare_non_url_queries("couch earl sweatshirt")
        finally:
            preprocessing.ARTIST_LIST = original_artist_list

        self.assertEqual(queries, ["couch earl sweatshirt"])

    def test_expands_abbreviation_when_raw_artist_match_is_missing(self):
        original_artist_list = preprocessing.ARTIST_LIST
        preprocessing.ARTIST_LIST = ["Earl Sweatshirt"]
        try:
            pipeline = TrackPipeline.from_default_config(searchable_tracks=[])

            queries = pipeline._prepare_non_url_queries("veins earl")
        finally:
            preprocessing.ARTIST_LIST = original_artist_list

        self.assertEqual(queries, ["veins Earl Sweatshirt"])


class TrackPipelineLastFmAccessTests(unittest.TestCase):
    def test_non_premium_uses_local_fallback_without_last_fm_lookup(self):
        pipeline = TrackPipeline.from_default_config(
            searchable_tracks=[{"track": "Darkness", "artist": "Known Artist"}]
        )
        with (
            patch.object(config, "LAST_FM_API_PREMIUM", False),
            patch.object(preprocessing, "ARTIST_LIST", []),
            patch.object(lastfm_client, "search_track") as search,
            patch.object(lastfm_client, "get_track_info") as get_info,
        ):
            match = pipeline.execute("Something entirely different", "Darkness")
            self.assertIsNone(pipeline.execute("An unknown track", "An unrelated title"))

        self.assertEqual(match, {"name": "Darkness", "artist": "Known Artist"})
        search.assert_not_called()
        get_info.assert_not_called()

    def test_premium_searches_last_fm_and_loads_the_album(self):
        pipeline = TrackPipeline.from_default_config(searchable_tracks=[])
        candidate = {"name": "Darkness", "artist": "Known Artist", "listeners": "1000"}
        with (
            patch.object(config, "LAST_FM_API_PREMIUM", True),
            patch.object(preprocessing, "ARTIST_LIST", []),
            patch.object(lastfm_client, "search_track", return_value=[candidate]) as search,
            patch.object(lastfm_client, "get_track_info", return_value={"album": "An Album"}) as get_info,
        ):
            match = pipeline.execute("Darkness", "Darkness")

        search.assert_called_once_with("Darkness", artist=None)
        get_info.assert_called_once_with("Darkness", "Known Artist")
        self.assertEqual(match["album"], "An Album")


if __name__ == "__main__":
    unittest.main()
