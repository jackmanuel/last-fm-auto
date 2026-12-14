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
    strip_track_noise,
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
        k3 = normalize_cache_key("yt:esRAdBdox3E")
        self.assertEqual(k1, "yt:esRAdBdox3E")
        self.assertEqual(k1, k2)
        self.assertEqual(k1, k3)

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

    def test_pipeline_keys_cache_by_resolved_youtube_url_across_query_variants(self):
        db = LocalTrackDB(self.db_path)
        db.add_track(track="Someday", artist="The Strokes", album="Is This It", scrobble_count=42)

        pipeline = TrackPipeline.from_default_config(local_db=db)
        resolved_url = "https://www.youtube.com/watch?v=knU9gRUWCno"

        with (
            patch.object(config, "LAST_FM_API_PREMIUM", False),
            patch.object(preprocessing, "ARTIST_LIST", ["The Strokes"]),
        ):
            match1 = pipeline.execute(
                original_query="someday the strokes",
                resolved_title="The Strokes - Someday (Official Video)",
                resolved_url=resolved_url,
                verbose=False,
            )

        self.assertEqual(
            match1,
            {"name": "Someday", "artist": "The Strokes", "album": "Is This It"},
        )

        # Stored under yt:<video_id>, not raw query text
        hit_url, cached_url = db.get_cached_match(resolved_url)
        self.assertTrue(hit_url)
        self.assertEqual(cached_url["name"], "Someday")
        hit_text, _ = db.get_cached_match("someday the strokes")
        self.assertFalse(hit_text)

        # A typo'd query resolving to the same video hits the yt:<video_id> cache without uncached search
        with patch.object(pipeline, "_execute_uncached") as uncached:
            match2 = pipeline.execute(
                original_query="somday strokes",
                resolved_title="Completely Different Title",
                resolved_url="https://youtu.be/knU9gRUWCno",
                verbose=False,
            )
        uncached.assert_not_called()
        self.assertEqual(match2, match1)

    def test_pipeline_resolved_url_cache_priority_and_query_fallback(self):
        db = LocalTrackDB(self.db_path)
        db.upsert_cached_match(
            query="somday strokes",
            track="Legacy Query Match",
            artist="The Strokes",
            source="local",
            is_manual=False,
        )
        pipeline = TrackPipeline.from_default_config(local_db=db)

        # Without a yt:<video_id> entry, falls back to existing query-keyed entry
        with patch.object(pipeline, "_execute_uncached") as uncached:
            fallback_match = pipeline.execute(
                original_query="somday strokes",
                resolved_title="The Strokes - Someday",
                resolved_url="https://www.youtube.com/watch?v=knU9gRUWCno",
                verbose=False,
            )
        uncached.assert_not_called()
        self.assertEqual(fallback_match["name"], "Legacy Query Match")

        # Once a yt:<video_id> entry exists, it takes priority over the plain-text query entry
        db.upsert_cached_match(
            query="https://www.youtube.com/watch?v=knU9gRUWCno",
            track="Someday",
            artist="The Strokes",
            album="Is This It",
            source="manual",
            is_manual=True,
        )
        with patch.object(pipeline, "_execute_uncached") as uncached:
            url_match = pipeline.execute(
                original_query="somday strokes",
                resolved_title="The Strokes - Someday",
                resolved_url="https://www.youtube.com/watch?v=knU9gRUWCno",
                verbose=False,
            )
        uncached.assert_not_called()
        self.assertEqual(
            url_match,
            {"name": "Someday", "artist": "The Strokes", "album": "Is This It"},
        )

    def test_manual_no_match_by_youtube_url_blocks_plain_text_play(self):
        db = LocalTrackDB(self.db_path)
        db.upsert_cached_match(
            query="https://www.youtube.com/watch?v=Tx7Uf6H6Be0",
            track=None,
            artist=None,
            source="no_match",
            is_manual=True,
        )
        pipeline = TrackPipeline.from_default_config(local_db=db)

        with patch.object(pipeline, "_execute_uncached") as uncached:
            result = pipeline.execute(
                original_query="funny podcast clip",
                resolved_title="Funny Podcast Clip",
                resolved_url="https://www.youtube.com/watch?v=Tx7Uf6H6Be0",
                verbose=False,
            )
        uncached.assert_not_called()
        self.assertIsNone(result)

    def test_build_from_csvs_priority_cutoffs_and_allow_split(self):
        hp_csv = self._write_csv(
            "lastfmstats-primaryuser-december-2026.csv",
            [
                ("The Beatles", "Let It Be", "Across the Universe"),
                ("The Beatles", "Abbey Road", "Something"),
                ("One Play HP Artist", "Album", "Rare HP Song"),
            ],
        )
        lp_csv = self._write_csv(
            "lastfmstats-otheruser-december-2026.csv",
            [
                # Low-priority artist with 5 plays (>= 5 -> allow_split=1)
                ("Popular Secondary", "Alb", "Hit Song"),
                ("Popular Secondary", "Alb", "Hit Song"),
                ("Popular Secondary", "Alb", "Hit Song"),
                ("Popular Secondary", "Alb", "Hit Song"),
                ("Popular Secondary", "Alb", "Hit Song"),
                # Low-priority artist with 3 plays (< 5 -> allow_split=0, track kept because >= 2)
                ("Shae Universe", "EP", "Real Track"),
                ("Shae Universe", "EP", "Real Track"),
                ("Shae Universe", "EP", "One Play B-Side"),
                # Low-priority artist with only 1 play (track dropped, artist dropped)
                ("Garbage Artist", "Alb", "Single Play"),
            ],
        )

        db = LocalTrackDB(self.db_path)
        stats = db.build_from_csvs(
            [hp_csv, lp_csv],
            high_priority_sources=["primaryuser"],
            min_track_scrobbles_high_priority=1,
            min_track_scrobbles_low_priority=2,
            min_artist_scrobbles_high_priority=2,
            min_artist_scrobbles_low_priority=5,
        )

        # Kept tracks: 2 Beatles + 1 One Play HP + 1 Popular Secondary + 1 Shae Universe (2 plays) = 5
        # Dropped tracks: Shae Universe's 1-play B-Side + Garbage Artist's 1-play track = 2
        self.assertEqual(stats["unique_tracks"], 5)
        self.assertEqual(stats["tracks_dropped"], 2)
        self.assertEqual(stats["unique_artists"], 4)
        self.assertEqual(stats["split_artists"], 2)

        split_artists = set(db.get_split_artists())
        self.assertEqual(split_artists, {"The Beatles", "Popular Secondary"})
        all_artists = set(db.get_all_artists())
        self.assertIn("Shae Universe", all_artists)
        self.assertIn("One Play HP Artist", all_artists)
        self.assertNotIn("Garbage Artist", all_artists)

        # Pipeline uses DB split_artists: Shae Universe is NOT split, but still matches unsplit
        pipeline = TrackPipeline.from_default_config(local_db=db)
        with patch.object(config, "LAST_FM_API_PREMIUM", False):
            # "across the universe" should NOT falsely split into Shae Universe
            m_beatles = pipeline.execute("across the universe", "Across the Universe", verbose=False)
            self.assertEqual(m_beatles["artist"], "The Beatles")
            # Rare artist with allow_split=0 still matches via unsplit search
            m_rare = pipeline.execute("shae universe real track", "Shae Universe - Real Track", verbose=False)
            self.assertEqual(m_rare["artist"], "Shae Universe")
            self.assertEqual(m_rare["name"], "Real Track")

    def test_strip_track_noise_patterns_and_preservations(self):
        # Remasters, mixes, editions, and chained suffixes
        self.assertEqual(strip_track_noise("I Will - Remastered 2009"), "I Will")
        self.assertEqual(strip_track_noise("I Will (Remastered 2009)"), "I Will")
        self.assertEqual(strip_track_noise("This Night Has Opened My Eyes - 2011 Remaster"), "This Night Has Opened My Eyes")
        self.assertEqual(strip_track_noise("1979 - Remastered 2012"), "1979")
        self.assertEqual(strip_track_noise("Across The Universe - 2021 Glyn Johns Mix"), "Across The Universe")
        self.assertEqual(strip_track_noise("Life on Mars? - 2015 Remaster"), "Life on Mars?")
        self.assertEqual(strip_track_noise("Contingency Song (Album Version)"), "Contingency Song")
        self.assertEqual(strip_track_noise("Song - Single Version"), "Song")
        self.assertEqual(strip_track_noise("Song - Radio Edit"), "Song")
        self.assertEqual(strip_track_noise("Song - 2012 Digital Remaster"), "Song")
        self.assertEqual(strip_track_noise("Song - 2012 Remastered Version"), "Song")
        self.assertEqual(strip_track_noise("Song (Mono)"), "Song")
        self.assertEqual(strip_track_noise("Song - Bonus Track"), "Song")
        self.assertEqual(strip_track_noise("Song (Deluxe Edition)"), "Song")
        self.assertEqual(strip_track_noise("Song (Original Mix)"), "Song")

        # Feature / producer templates
        self.assertEqual(strip_track_noise("The Mint (feat. Navy Blue)"), "The Mint")
        self.assertEqual(strip_track_noise("John Wayne [Feat. Buzzy Lee]"), "John Wayne")
        self.assertEqual(strip_track_noise("Uncanny long arms (with Jane Remover)"), "Uncanny long arms")
        self.assertEqual(
            strip_track_noise("Supersonic (My Existence) [with Noisia, josh pan & Dylan Brady]"),
            "Supersonic (My Existence)",
        )
        self.assertEqual(strip_track_noise("Track (ft. Someone)"), "Track")
        self.assertEqual(strip_track_noise("Track (feat Someone)"), "Track")
        self.assertEqual(strip_track_noise("Track (featuring Someone)"), "Track")
        self.assertEqual(strip_track_noise("Track (w/ Someone)"), "Track")
        self.assertEqual(strip_track_noise("Track (prod. Alchemist)"), "Track")
        self.assertEqual(strip_track_noise("Track (Produced by Alchemist)"), "Track")
        self.assertEqual(strip_track_noise("Track feat. Someone"), "Track")
        self.assertEqual(strip_track_noise("Track ft. Someone & Another"), "Track")
        self.assertEqual(strip_track_noise("Track (feat. Someone) - 2011 Remaster"), "Track")

        # Preserved distinct recordings and safety fallbacks
        self.assertEqual(strip_track_noise("All Too Well (Taylor's Version)"), "All Too Well (Taylor's Version)")
        self.assertEqual(strip_track_noise("DOTS FREESTYLE REMIX"), "DOTS FREESTYLE REMIX")
        self.assertEqual(strip_track_noise("Something (Acoustic)"), "Something (Acoustic)")
        self.assertEqual(strip_track_noise("Something - Live"), "Something - Live")
        self.assertEqual(strip_track_noise("Something (Demo)"), "Something (Demo)")
        self.assertEqual(strip_track_noise("Something - Nightcore Edit"), "Something - Nightcore Edit")
        self.assertEqual(strip_track_noise("Come Away With Me"), "Come Away With Me")
        self.assertEqual(strip_track_noise("Remastered"), "Remastered")

    def test_search_matches_remastered_and_featured_tracks_preserving_canonical_names(self):
        db = LocalTrackDB(self.db_path)
        db.add_track("I Will - Remastered 2009", "The Beatles", "The Beatles", scrobble_count=45)
        db.add_track("The Mint (feat. Navy Blue)", "Earl Sweatshirt", "Some Rap Songs", scrobble_count=369)
        db.add_track("All Too Well", "Taylor Swift", "Red", scrobble_count=30)
        db.add_track("All Too Well (Taylor's Version)", "Taylor Swift", "Red (Taylor's Version)", scrobble_count=50)
        db.add_track("Life on Mars? - 2015 Remaster", "David Bowie", "Hunky Dory", scrobble_count=144)

        # Short Beatles remaster query (split and unsplit)
        split_hit = db.search(track="I will", artist="The Beatles", min_similarity=80)
        self.assertIsNotNone(split_hit)
        self.assertEqual(split_hit["name"], "I Will - Remastered 2009")
        self.assertEqual(split_hit["artist"], "The Beatles")
        self.assertEqual(split_hit["similarity"], 100.0)

        unsplit_hit = db.search(track="beatles i will", artist=None, min_similarity=80)
        self.assertIsNotNone(unsplit_hit)
        self.assertEqual(unsplit_hit["name"], "I Will - Remastered 2009")

        # Featured track query without and with feature credit
        feat_omitted = db.search(track="The Mint", artist="Earl Sweatshirt", min_similarity=80)
        self.assertIsNotNone(feat_omitted)
        self.assertEqual(feat_omitted["name"], "The Mint (feat. Navy Blue)")
        self.assertEqual(feat_omitted["similarity"], 100.0)

        feat_included = db.search(track="The Mint feat. Navy Blue", artist=None, min_similarity=80)
        self.assertIsNotNone(feat_included)
        self.assertEqual(feat_included["name"], "The Mint (feat. Navy Blue)")

        # Split search keeps word order (swapped words should not match at 100%)
        ordered_hit = db.search(track="life on mars", artist="David Bowie", min_similarity=80)
        self.assertIsNotNone(ordered_hit)
        self.assertEqual(ordered_hit["name"], "Life on Mars? - 2015 Remaster")
        self.assertEqual(ordered_hit["similarity"], 100.0)

        swapped_hit = db.search(track="mars on life", artist="David Bowie", min_similarity=80)
        self.assertIsNone(swapped_hit)

        # Taylor's Version stays distinct from the original
        tv_original = db.search(track="All Too Well", artist="Taylor Swift", min_similarity=80)
        self.assertIsNotNone(tv_original)
        self.assertEqual(tv_original["name"], "All Too Well")

        tv_explicit = db.search(track="All Too Well (Taylor's Version)", artist="Taylor Swift", min_similarity=80)
        self.assertIsNotNone(tv_explicit)
        self.assertEqual(tv_explicit["name"], "All Too Well (Taylor's Version)")

    def test_legacy_db_schema_auto_migrates_processed_columns(self):
        import sqlite3

        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(
            """
            CREATE TABLE tracks (
                id INTEGER PRIMARY KEY,
                track TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                track_norm TEXT NOT NULL,
                artist_norm TEXT NOT NULL,
                scrobble_count INTEGER NOT NULL DEFAULT 1,
                UNIQUE(track_norm, artist_norm)
            );
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                track, artist, content='tracks', content_rowid='id',
                tokenize='unicode61 remove_diacritics 2'
            );
            CREATE TABLE query_cache (
                cache_key TEXT PRIMARY KEY,
                raw_query TEXT NOT NULL,
                track TEXT,
                artist TEXT,
                album TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL,
                is_manual INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            INSERT INTO tracks (track, artist, album, track_norm, artist_norm, scrobble_count)
            VALUES ('I Will - Remastered 2009', 'The Beatles', 'The Beatles', 'i will - remastered 2009', 'the beatles', 20);
            INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild');
            INSERT INTO query_cache (cache_key, raw_query, track, artist, album, source, is_manual, updated_at)
            VALUES ('manual key', 'manual key', 'Saved', 'Artist', '', 'manual', 1, '2026-01-01T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        # Opening with LocalTrackDB should auto-migrate columns, backfill, rebuild FTS5, and keep query_cache
        db = LocalTrackDB(self.db_path)
        hit = db.search(track="I will", artist="The Beatles", min_similarity=80)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "I Will - Remastered 2009")

        cache_hit, cached = db.get_cached_match("manual key")
        self.assertTrue(cache_hit)
        self.assertEqual(cached["name"], "Saved")

    def test_auto_cache_guard_skips_mismatched_and_qualifier_videos(self):
        db = LocalTrackDB(self.db_path)
        db.add_track("Mr. Grieves", "Pixies", "Doolittle", scrobble_count=20)
        db.add_track("Stargazing", "The Neighbourhood", "Hard to Imagine", scrobble_count=20)
        db.add_track("expectations", "Olivia Rodrigo", "album", scrobble_count=20)
        db.add_track("Live or Die", "Noah Cyrus", "album", scrobble_count=20)

        pipeline = TrackPipeline.from_default_config(local_db=db)

        with patch.object(config, "LAST_FM_API_PREMIUM", False):
            # 1. yt-dlp mismatch: matches Pixies from query, but YT video is deadmau5 -> skip auto-cache
            m1 = pipeline.execute(
                original_query="mr greiver pixies",
                resolved_title="deadmau5 ft. Gerard Way - Professional Griefers (Official Video)",
                youtube_channel="deadmau5",
                resolved_url="https://www.youtube.com/watch?v=Hr2Bc5qMhE4",
                verbose=False,
            )
            self.assertIsNotNone(m1)
            self.assertEqual(m1["artist"], "Pixies")
            self.assertEqual(db.get_cached_match("https://www.youtube.com/watch?v=Hr2Bc5qMhE4"), (False, None))

            # 2. Title-only wrong artist: YT video is Myles Smith, pipeline matched The Neighbourhood -> skip auto-cache
            m2 = pipeline.execute(
                original_query="stargazing",
                resolved_title="Myles Smith - Stargazing",
                youtube_channel="LatinHype",
                resolved_url="https://www.youtube.com/watch?v=aaaaaaaaaaa",
                verbose=False,
            )
            self.assertIsNotNone(m2)
            self.assertEqual(m2["artist"], "The Neighbourhood")
            self.assertEqual(db.get_cached_match("https://www.youtube.com/watch?v=aaaaaaaaaaa"), (False, None))

            # 3. Unmatched qualifier (feat. Chappell Roan) on YT video -> skip auto-cache
            m3 = pipeline.execute(
                original_query="expectations olivia rodrigo",
                resolved_title="Olivia Rodrigo - expectations (feat. Chappell Roan) (Official Music Video)",
                youtube_channel="Olivia Rodrigo",
                resolved_url="https://www.youtube.com/watch?v=gsZauX8gwxo",
                verbose=False,
            )
            self.assertIsNotNone(m3)
            self.assertEqual(m3["name"], "expectations")
            self.assertEqual(db.get_cached_match("https://www.youtube.com/watch?v=gsZauX8gwxo"), (False, None))

            # 4. Track whose own title contains "Live" should still cache normally
            m4 = pipeline.execute(
                original_query="live or die noah cyrus",
                resolved_title="Noah Cyrus - Live or Die (Official Video)",
                youtube_channel="Noah Cyrus",
                resolved_url="https://www.youtube.com/watch?v=bbbbbbbbbbb",
                verbose=False,
            )
            self.assertIsNotNone(m4)
            hit, cached = db.get_cached_match("https://www.youtube.com/watch?v=bbbbbbbbbbb")
            self.assertTrue(hit)
            self.assertEqual(cached["name"], "Live or Die")


if __name__ == "__main__":
    unittest.main()
