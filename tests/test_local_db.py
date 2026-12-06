# tests/test_local_db.py
"""
Unit tests for LocalTrackDB, query_cache overrides, CSV exclusion rules,
and TrackPipeline integration with SQLite.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from last_fm_auto import config, lastfm_client, preprocessing
from last_fm_auto.local_db import (
    LocalTrackDB,
    discover_source_csvs,
    normalize_cache_key,
)
from last_fm_auto.pipeline import TrackPipeline


class LocalTrackDBTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.db_path = self.tmp_path / "local_tracks.db"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _write_csv(self, name: str, rows: list[tuple[str, str, str]]) -> Path:
        path = self.tmp_path / name
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("Artist;Album;AlbumId;Track;Date#test\n")
            for artist, album, track in rows:
                f.write(f"{artist};{album};id;{track};1700000000000\n")
        return path

    def test_discover_source_csvs_excludes_canonical_scrobble_history(self):
        self._write_csv("lastfmstats-alice-december-2026.csv", [("Artist A", "Alb", "Track 1")])
        self._write_csv("canonical_scrobble_history.csv", [("Garbage", "Alb", "Bad Track")])
        self._write_csv("cannonical_scrobble_history.csv", [("Garbage2", "Alb", "Bad Track 2")])

        discovered = discover_source_csvs(self.tmp_path)
        self.assertEqual([p.name for p in discovered], ["lastfmstats-alice-december-2026.csv"])

    def test_build_from_csvs_counts_scrobbles_and_preserves_query_cache(self):
        csv_path = self._write_csv(
            "lastfmstats-test.csv",
            [
                ("Danny Brown", "XXX", "1999"),
                ("Danny Brown", "XXX", "1999"),
                ("Danny Brown", "XXX", "1999"),
                ("Charli xcx", "1999", "1999"),
                ("Tyler, The Creator", "Flower Boy", "See You Again"),
            ],
        )
        db = LocalTrackDB(self.db_path)
        db.upsert_cached_match(
            query="manual query",
            track="Custom Track",
            artist="Custom Artist",
            album="Custom Album",
            source="manual",
            is_manual=True,
        )

        stats = db.build_from_csvs([csv_path])
        self.assertEqual(stats["unique_tracks"], 3)
        self.assertEqual(stats["unique_artists"], 3)

        # Manual cache entry survives rebuild
        hit, match = db.get_cached_match("manual query")
        self.assertTrue(hit)
        self.assertEqual(match["name"], "Custom Track")
        self.assertEqual(match["artist"], "Custom Artist")
        self.assertEqual(match["album"], "Custom Album")

        # Scrobble-count tiebreaker picks Danny Brown - 1999 over Charli xcx - 1999
        tie_match = db.search(track="1999", artist=None, min_similarity=80)
        self.assertIsNotNone(tie_match)
        self.assertEqual(tie_match["artist"], "Danny Brown")
        self.assertEqual(tie_match["album"], "XXX")

        # Fuzzy artist fallback handles missing comma
        fuzzy_match = db.search(track="See You Again", artist="Tyler the Creator", min_similarity=80)
        self.assertIsNotNone(fuzzy_match)
        self.assertEqual(fuzzy_match["artist"], "Tyler, The Creator")
        self.assertEqual(fuzzy_match["name"], "See You Again")

    def test_youtube_url_cache_keys_normalize_across_formats(self):
        k1 = normalize_cache_key("https://www.youtube.com/watch?v=esRAdBdox3E&t=12")
        k2 = normalize_cache_key("https://youtu.be/esRAdBdox3E")
        self.assertEqual(k1, "yt:esRAdBdox3E")
        self.assertEqual(k1, k2)

    def test_manual_override_and_no_match_protected_from_auto_writes(self):
        db = LocalTrackDB(self.db_path)
        db.upsert_cached_match(
            query="https://www.youtube.com/watch?v=Tx7Uf6H6Be0",
            track=None,
            artist=None,
            source="no_match",
            is_manual=True,
        )

        # Auto write must not overwrite manual override
        written = db.upsert_cached_match(
            query="https://youtu.be/Tx7Uf6H6Be0",
            track="Wrong Track",
            artist="Wrong Artist",
            source="local",
            is_manual=False,
        )
        self.assertFalse(written)

        hit, match = db.get_cached_match("https://youtu.be/Tx7Uf6H6Be0")
        self.assertTrue(hit)
        self.assertIsNone(match)

    def test_pipeline_uses_local_db_and_caches_result(self):
        db = LocalTrackDB(self.db_path)
        db.add_track(track="The Adults Are Talking", artist="The Strokes", album="The New Abnormal", scrobble_count=20)

        pipeline = TrackPipeline.from_default_config(local_db=db)
        with (
            patch.object(config, "LAST_FM_API_PREMIUM", False),
            patch.object(preprocessing, "ARTIST_LIST", ["The Strokes"]),
            patch.object(lastfm_client, "search_track") as search,
        ):
            match = pipeline.execute(
                original_query="the adults are talking the strokes",
                resolved_title="The Strokes - The Adults Are Talking (Official Audio)",
                verbose=False,
            )

        search.assert_not_called()
        self.assertEqual(
            match,
            {
                "name": "The Adults Are Talking",
                "artist": "The Strokes",
                "album": "The New Abnormal",
            },
        )

        # Verify automatic caching stored the match
        hit, cached = db.get_cached_match("the adults are talking the strokes")
        self.assertTrue(hit)
        self.assertEqual(cached["name"], "The Adults Are Talking")
        self.assertEqual(cached["album"], "The New Abnormal")


if __name__ == "__main__":
    unittest.main()
