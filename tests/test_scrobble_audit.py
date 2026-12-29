import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from last_fm_auto import main, pipeline
from last_fm_auto.local_db import LocalTrackDB
from scripts import audit_scrobbles


class ScrobbleHistoryAndAuditTests(unittest.TestCase):
    def _write_csv(self, path: Path, rows: list[tuple[str, str, str]]) -> None:
        lines = ["Artist;Album;Track"]
        for artist, album, track in rows:
            lines.append(f"{artist};{album};{track}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_manual_tracks_preserved_across_csv_rebuild_and_catalogue_version_bumped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            csv_path = tmp / "lastfmstats-user-december-2026.csv"
            self._write_csv(
                csv_path,
                [
                    ("The Beatles", "Let It Be", "Across the Universe"),
                    ("The Beatles", "Let It Be", "Across the Universe"),
                ],
            )
            db = LocalTrackDB(tmp / "local_tracks.db")
            stats1 = db.build_from_csvs([csv_path])
            self.assertTrue(stats1["catalogue_version"])
            self.assertEqual(db.get_catalogue_version(), stats1["catalogue_version"])
            self.assertEqual(stats1["manual_tracks_preserved"], 0)

            # Manually add a brand-new track not present in the CSV
            db.add_track(
                track="Brand New Release",
                artist="Indie Band",
                album="New EP",
                scrobble_count=1,
                is_manual=True,
            )
            self.assertIsNotNone(db.find_exact_track("Brand New Release", "Indie Band"))

            # Rebuild from the same CSVs — manual track must survive
            stats2 = db.build_from_csvs([csv_path])
            self.assertEqual(stats2["manual_tracks_preserved"], 1)
            preserved = db.find_exact_track("Brand New Release", "Indie Band")
            self.assertIsNotNone(preserved)
            self.assertEqual(preserved["album"], "New EP")
            self.assertEqual(preserved["is_manual"], 1)

            # Ensure artist is also present in artists table
            self.assertIn("Indie Band", db.get_all_artists())

    def test_scrobble_history_is_immutable_write_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local_tracks.db")
            inserted = db.record_scrobble_history(
                request_id=42,
                query="across the universe",
                resolved_title="The Beatles - Across The Universe",
                channel_name="The Beatles - Topic",
                resolved_url="https://www.youtube.com/watch?v=90M60PzmxEE",
                cache_key="yt:90M60PzmxEE",
                track="Across the Universe",
                artist="The Beatles",
                album="Let It Be",
                match_source="local",
                scrobble_status="scrobbled",
                scrobble_ts=1700000000,
                code_version="abc1234",
                catalogue_version="2026-12-07T00:00:00+00:00",
                api_enabled=False,
            )
            self.assertTrue(inserted)

            # Second write with same request_id must be ignored
            inserted_again = db.record_scrobble_history(
                request_id=42,
                query="mutated",
                resolved_title="mutated",
                channel_name="",
                resolved_url="",
                cache_key="mutated",
                track="Wrong",
                artist="Wrong",
                album="",
                match_source="api",
                scrobble_status="failed",
                scrobble_ts=1700009999,
                code_version="fff9999",
                catalogue_version="other",
                api_enabled=True,
            )
            self.assertFalse(inserted_again)

            row = db.get_scrobble_history(42)
            self.assertEqual(row["track"], "Across the Universe")
            self.assertEqual(row["artist"], "The Beatles")
            self.assertEqual(row["code_version"], "abc1234")

    def test_process_new_songs_records_scrobble_history_for_success_and_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            music_db = tmp / "music_log.db"
            conn = sqlite3.connect(music_db)
            conn.execute(
                """
                CREATE TABLE play_history (
                    request_id INTEGER PRIMARY KEY,
                    query TEXT,
                    resolved_title TEXT,
                    channel_name TEXT,
                    resolved_url TEXT,
                    play_start_timestamp TEXT,
                    duration INTEGER,
                    play_status TEXT,
                    scrobble_status TEXT
                )
                """
            )
            now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            conn.executemany(
                "INSERT INTO play_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        101,
                        "someday strokes",
                        "The Strokes - Someday",
                        "The Strokes",
                        "https://www.youtube.com/watch?v=knU9gRUWCno",
                        now_iso,
                        180,
                        "completed",
                        "new",
                    ),
                    (
                        102,
                        "funny podcast clip",
                        "Podcast Episode 99",
                        "Some Podcast",
                        "https://www.youtube.com/watch?v=Tx7Uf6H6Be0",
                        now_iso,
                        300,
                        "completed",
                        "new",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            local_db = LocalTrackDB(tmp / "local_tracks.db")
            local_db.add_track("Someday", "The Strokes", "Is This It", scrobble_count=40)
            pipe = pipeline.TrackPipeline.from_default_config(local_db=local_db)

            with mock.patch.object(main.config, "DB_FILE", str(music_db)), \
                 mock.patch.object(main.config, "SCROBBLE_MODE", "standalone"), \
                 mock.patch.object(main.config, "GUILD_ID", None), \
                 mock.patch.object(main.config, "LAST_FM_API_PREMIUM", False), \
                 mock.patch.object(main.lastfm_client, "scrobble_track", return_value=True):
                processed = main.process_new_songs(pipe, {})

            self.assertEqual(processed, 2)
            row_ok = local_db.get_scrobble_history(101)
            self.assertIsNotNone(row_ok)
            self.assertEqual(row_ok["artist"], "The Strokes")
            self.assertEqual(row_ok["track"], "Someday")
            self.assertEqual(row_ok["match_source"], "local")
            self.assertEqual(row_ok["scrobble_status"], "scrobbled")
            self.assertEqual(row_ok["cache_key"], "yt:knU9gRUWCno")
            self.assertTrue(row_ok["code_version"])
            self.assertTrue(row_ok["catalogue_version"])

            row_fail = local_db.get_scrobble_history(102)
            self.assertIsNotNone(row_fail)
            self.assertIsNone(row_fail["track"])
            self.assertEqual(row_fail["match_source"], "no_match")
            self.assertEqual(row_fail["scrobble_status"], "failed")
            self.assertIsNotNone(row_fail["scrobble_ts"])

    def test_audit_prompt_warns_on_missing_track_and_allows_fuzzy_pick_or_confirm(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local_tracks.db")
            db.add_track("Across the Universe", "The Beatles", "Let It Be", scrobble_count=25)

            # Case 1: User makes a typo, sees warning + fuzzy suggestion, picks [1]
            outputs: list[str] = []
            answers = iter(["The Beatls", "Across the Univrse", "", "1"])
            artist, track, album, missing = audit_scrobbles.prompt_correction_track(
                db, input_fn=lambda _: next(answers), output_fn=outputs.append
            )
            self.assertEqual((artist, track, album, missing), ("The Beatles", "Across the Universe", "Let It Be", False))
            self.assertTrue(any("WARNING" in line for line in outputs))

            # Case 2: Track genuinely missing from DB; user explicitly confirms [y]
            outputs2: list[str] = []
            answers2 = iter(["Brand New Artist", "Brand New Song", "Debut", "y"])
            artist2, track2, album2, missing2 = audit_scrobbles.prompt_correction_track(
                db, input_fn=lambda _: next(answers2), output_fn=outputs2.append
            )
            self.assertEqual((artist2, track2, album2, missing2), ("Brand New Artist", "Brand New Song", "Debut", True))
            self.assertTrue(any("WARNING" in line for line in outputs2))

    def test_two_step_audit_review_and_apply_with_14_day_limit_and_cache_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local_tracks.db")
            db.add_track("Across the Universe", "Fiona Apple", "Pleasantville", scrobble_count=10)
            now_ts = int(datetime.now(timezone.utc).timestamp())
            old_ts = now_ts - (20 * 24 * 60 * 60)  # 20 days ago (>14d)

            # 1: Recent wrong match (needs cache update + Last.fm submission)
            db.record_scrobble_history(
                request_id=1,
                query="across the universe",
                resolved_title="Fiona Apple - Across the Universe",
                channel_name="Fiona Apple",
                resolved_url="https://www.youtube.com/watch?v=CmlnO1EwCT4",
                cache_key="yt:CmlnO1EwCT4",
                track="Across the Universe",
                artist="The Beatles",
                album="Let It Be",
                match_source="local",
                scrobble_status="scrobbled",
                scrobble_ts=now_ts - 3600,
                code_version="abc1234",
                catalogue_version="v1",
                api_enabled=False,
            )
            # 2: Too-old failed match for a track missing from DB (>14d)
            db.record_scrobble_history(
                request_id=2,
                query="new indie track",
                resolved_title="New Artist - New Track",
                channel_name="New Artist",
                resolved_url="https://www.youtube.com/watch?v=AAAAAAAAAAA",
                cache_key="yt:AAAAAAAAAAA",
                track=None,
                artist=None,
                album="",
                match_source="no_match",
                scrobble_status="failed",
                scrobble_ts=old_ts,
                code_version="abc1234",
                catalogue_version="v1",
                api_enabled=False,
            )
            # 3: Correctly failed non-song -> verified
            db.record_scrobble_history(
                request_id=3,
                query="comedy sketch",
                resolved_title="Funny Sketch",
                channel_name="Comedy",
                resolved_url="https://www.youtube.com/watch?v=BBBBBBBBBBB",
                cache_key="yt:BBBBBBBBBBB",
                track=None,
                artist=None,
                album="",
                match_source="no_match",
                scrobble_status="failed",
                scrobble_ts=now_ts - 1800,
                code_version="abc1234",
                catalogue_version="v1",
                api_enabled=False,
            )

            # Step 1: Review — must NOT write to query_cache or call Last.fm
            row1 = db.get_scrobble_history(1)
            ans1 = iter(["c", "Fiona Apple", "Across the Universe", "", "wrong artist"])
            audit_scrobbles.review_single_row(
                db, row1, input_fn=lambda _: next(ans1), output_fn=lambda _: None, now_ts=now_ts
            )

            row2 = db.get_scrobble_history(2)
            ans2 = iter(["c", "New Artist", "New Track", "Single", "y", "too new"])
            audit_scrobbles.review_single_row(
                db, row2, input_fn=lambda _: next(ans2), output_fn=lambda _: None, now_ts=now_ts
            )

            row3 = db.get_scrobble_history(3)
            ans3 = iter(["v"])
            audit_scrobbles.review_single_row(
                db, row3, input_fn=lambda _: next(ans3), output_fn=lambda _: None, now_ts=now_ts
            )

            # Verify query_cache is still untouched before apply
            self.assertEqual(db.cache_count(), 0)
            self.assertEqual(len(db.get_unreviewed_scrobbles()), 0)

            # Verify initial audit statuses
            self.assertEqual(db.get_scrobble_audit(1)["lastfm_status"], "pending")
            self.assertEqual(db.get_scrobble_audit(2)["lastfm_status"], "too_old")
            self.assertEqual(db.get_scrobble_audit(2)["missing_from_db"], 1)
            self.assertEqual(db.get_scrobble_audit(3)["audit_status"], "verified")

            # Step 2: Apply — writes query_cache, adds missing track, submits only recent scrobble
            submitted: list[tuple] = []

            def fake_scrobble(track, artist, ts, album):
                submitted.append((track, artist, ts, album))
                return True

            summary = audit_scrobbles.apply_pending_audits(
                db,
                add_missing_tracks=True,
                assume_yes=True,
                scrobble_fn=fake_scrobble,
                validate_fn=lambda **_: None,
                output_fn=lambda _: None,
                now_ts=now_ts,
            )

            self.assertEqual(summary["cache_updated"], 2)
            self.assertEqual(summary["tracks_added"], 1)
            self.assertEqual(summary["scrobbled"], 1)
            self.assertEqual(len(submitted), 1)
            self.assertEqual(submitted[0][0], "Across the Universe")
            self.assertEqual(submitted[0][1], "Fiona Apple")

            # query_cache now has manual overrides for both URLs
            hit1, m1 = db.get_cached_match("https://www.youtube.com/watch?v=CmlnO1EwCT4")
            self.assertTrue(hit1)
            self.assertEqual(m1["artist"], "Fiona Apple")
            self.assertTrue(m1["is_manual"])

            hit2, m2 = db.get_cached_match("https://www.youtube.com/watch?v=AAAAAAAAAAA")
            self.assertTrue(hit2)
            self.assertEqual(m2["artist"], "New Artist")
            self.assertTrue(m2["is_manual"])

            # Missing track was added to tracks with is_manual=1
            added_track = db.find_exact_track("New Track", "New Artist")
            self.assertIsNotNone(added_track)
            self.assertEqual(added_track["is_manual"], 1)

            # Audit stats reflect 1/3 overall, 1/2 in-catalogue
            stats = db.get_audit_stats()
            self.assertEqual(stats["total_reviewed"], 3)
            self.assertEqual(stats["verified"], 1)
            self.assertEqual(stats["corrected"], 2)
            self.assertEqual(stats["missing_from_db"], 1)

    def test_review_cache_uses_music_log_context_and_supports_verify_correct_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            music_db = tmp / "music_log.db"
            conn = sqlite3.connect(music_db)
            conn.execute(
                """
                CREATE TABLE play_history (
                    request_id INTEGER PRIMARY KEY,
                    query TEXT,
                    resolved_title TEXT,
                    channel_name TEXT,
                    resolved_url TEXT,
                    play_start_timestamp TEXT,
                    play_status TEXT,
                    scrobble_status TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO play_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        10,
                        "across the universe",
                        "Fiona Apple - Across the Universe",
                        "Fiona Apple",
                        "https://www.youtube.com/watch?v=CmlnO1EwCT4",
                        "2026-12-06T12:00:00",
                        "completed",
                        "scrobbled",
                    ),
                    (
                        11,
                        "someday strokes",
                        "The Strokes - Someday",
                        "The Strokes",
                        "https://www.youtube.com/watch?v=knU9gRUWCno",
                        "2026-12-06T12:05:00",
                        "completed",
                        "scrobbled",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            db = LocalTrackDB(tmp / "local_tracks.db")
            db.add_track("Across the Universe", "Fiona Apple", "Pleasantville", scrobble_count=10)
            db.add_track("Someday", "The Strokes", "Is This It", scrobble_count=40)

            db.upsert_cached_match(
                "https://www.youtube.com/watch?v=CmlnO1EwCT4",
                track="Across the Universe",
                artist="The Beatles",
                album="Let It Be",
                source="local",
                is_manual=False,
            )
            db.upsert_cached_match(
                "https://www.youtube.com/watch?v=knU9gRUWCno",
                track="Someday",
                artist="The Strokes",
                album="Is This It",
                source="local",
                is_manual=False,
            )
            db.upsert_cached_match(
                "junk query",
                track="Wrong",
                artist="Wrong",
                source="local",
                is_manual=False,
            )

            plays = audit_scrobbles.fetch_music_log_plays_for_cache_key(
                music_db, "yt:CmlnO1EwCT4", "https://www.youtube.com/watch?v=CmlnO1EwCT4"
            )
            self.assertEqual(len(plays), 1)
            self.assertEqual(plays[0]["resolved_title"], "Fiona Apple - Across the Universe")

            rows = {r["cache_key"]: r for r in db.list_cached_matches(auto_only=True)}
            # Correct the Fiona Apple entry
            ans_c = iter(["c", "Fiona Apple", "Across the Universe", ""])
            out_c: list[str] = []
            res_c = audit_scrobbles.review_single_cache_row(
                db, rows["yt:CmlnO1EwCT4"], music_log_plays=plays, input_fn=lambda _: next(ans_c), output_fn=out_c.append
            )
            self.assertEqual(res_c, "corrected")
            self.assertTrue(any("Fiona Apple - Across the Universe" in line for line in out_c))

            # Verify the Strokes entry (locks is_manual=1)
            ans_v = iter(["v"])
            res_v = audit_scrobbles.review_single_cache_row(
                db, rows["yt:knU9gRUWCno"], input_fn=lambda _: next(ans_v), output_fn=lambda _: None
            )
            self.assertEqual(res_v, "verified")

            # Delete junk query
            ans_d = iter(["d"])
            res_d = audit_scrobbles.review_single_cache_row(
                db, rows["junk query"], input_fn=lambda _: next(ans_d), output_fn=lambda _: None
            )
            self.assertEqual(res_d, "deleted")

            # No auto_only entries left!
            self.assertEqual(len(db.list_cached_matches(auto_only=True)), 0)
            hit_fa, m_fa = db.get_cached_match("https://www.youtube.com/watch?v=CmlnO1EwCT4")
            self.assertTrue(hit_fa)
            self.assertEqual(m_fa["artist"], "Fiona Apple")
            self.assertTrue(m_fa["is_manual"])

    def test_cache_manual_auto_verifies_on_record_and_review(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "tracks.db")
            # New cache_manual row is auto-verified at record time
            db.record_scrobble_history(
                request_id=10,
                query="someday strokes",
                resolved_title="The Strokes - Someday",
                channel_name="The Strokes",
                resolved_url="https://www.youtube.com/watch?v=knU9gRUWCno",
                cache_key="yt:knU9gRUWCno",
                track="Someday",
                artist="The Strokes",
                album="Is This It",
                match_source="cache_manual",
                scrobble_status="scrobbled",
                scrobble_ts=1790000000,
            )
            audit = db.get_scrobble_audit(10)
            self.assertIsNotNone(audit)
            self.assertEqual(audit["audit_status"], "verified")
            self.assertEqual(audit["lastfm_status"], "not_needed")
            self.assertEqual(audit["cache_updated"], 1)
            self.assertEqual(len(db.get_unreviewed_scrobbles()), 0)

            # Existing pre-change unreviewed cache_manual row is auto-verified by cmd_review
            db.delete_scrobble_audit(10)
            self.assertEqual(len(db.get_unreviewed_scrobbles()), 1)

            out: list[str] = []
            audit_scrobbles.cmd_review(
                db,
                limit=50,
                newest_first=False,
                music_log_path=None,
                input_fn=lambda _: "q",
                output_fn=out.append,
            )
            self.assertTrue(any("Auto-verified 1 cache_manual" in line for line in out))
            self.assertEqual(db.get_scrobble_audit(10)["audit_status"], "verified")
            self.assertEqual(len(db.get_unreviewed_scrobbles()), 0)

    def test_exclude_workflow_and_stats_filtering(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local.db")
            now_ts = 1796886000

            # 1. Normal verified scrobble
            db.record_scrobble_history(
                request_id=101,
                query="someday the strokes",
                resolved_title="The Strokes - Someday",
                channel_name="The Strokes",
                resolved_url="https://www.youtube.com/watch?v=knU9gRUWCno",
                cache_key="yt:knU9gRUWCno",
                track="Someday",
                artist="The Strokes",
                album="Is This It",
                match_source="local",
                scrobble_status="scrobbled",
                scrobble_ts=now_ts,
            )
            # 2. yt-dlp mismatch (exclude + cache-only correction)
            db.record_scrobble_history(
                request_id=102,
                query="mr greiver pixies",
                resolved_title="deadmau5 ft. Gerard Way - Professional Griefers (Official Video)",
                channel_name="deadmau5",
                resolved_url="https://www.youtube.com/watch?v=Hr2Bc5qMhE4",
                cache_key="yt:Hr2Bc5qMhE4",
                track="Mr. Grieves",
                artist="Pixies",
                album="Doolittle",
                match_source="local",
                scrobble_status="scrobbled",
                scrobble_ts=now_ts,
            )
            # 3. Bad query (exclude without correction)
            db.record_scrobble_history(
                request_id=103,
                query="all the time beatles",
                resolved_title="Any Time At All (Remastered 2009)",
                channel_name="The Beatles",
                resolved_url="https://www.youtube.com/watch?v=WuB7F-gRdJo",
                cache_key="yt:WuB7F-gRdJo",
                track="Both All the Time",
                artist="Faye Webster",
                album="",
                match_source="local",
                scrobble_status="scrobbled",
                scrobble_ts=now_ts,
            )

            def _inputs(values):
                it = iter(values)
                return lambda _prompt="": next(it)

            # Verify #101
            out1: list[str] = []
            res1 = audit_scrobbles.review_single_row(
                db,
                db.get_scrobble_history(101),
                input_fn=_inputs(["v"]),
                output_fn=out1.append,
                now_ts=now_ts,
            )
            self.assertEqual(res1, "verified")

            # Exclude #102 with yt_mismatch + cache-only override
            out2: list[str] = []
            res2 = audit_scrobbles.review_single_row(
                db,
                db.get_scrobble_history(102),
                input_fn=_inputs([
                    "e",
                    "1",                # yt_mismatch
                    "y",                # also queue correction
                    "deadmau5",         # expected artist
                    "Professional Griefers",  # expected track
                    "",                 # expected album
                    "y",                # confirm missing from DB
                    "n",                # do not include Last.fm remediation (cache-only)
                    "yt-dlp picked deadmau5",
                ]),
                output_fn=out2.append,
                now_ts=now_ts,
            )
            self.assertEqual(res2, "excluded")
            audit_102 = db.get_scrobble_audit(102)
            self.assertEqual(audit_102["excluded"], 1)
            self.assertEqual(audit_102["exclude_reason"], "yt_mismatch")
            self.assertEqual(audit_102["audit_status"], "corrected")
            self.assertEqual(audit_102["lastfm_status"], "not_needed")
            self.assertEqual(audit_102["cache_updated"], 0)

            # Pending should include #102 for cache update (no Last.fm submission)
            pending = db.get_pending_audits()
            self.assertEqual([r["request_id"] for r in pending], [102])

            # Exclude #103 with bad_query and no remediation
            out3: list[str] = []
            res3 = audit_scrobbles.review_single_row(
                db,
                db.get_scrobble_history(103),
                input_fn=_inputs(["e", "2", "n", "non-existent song"]),
                output_fn=out3.append,
                now_ts=now_ts,
            )
            self.assertEqual(res3, "excluded")
            audit_103 = db.get_scrobble_audit(103)
            self.assertEqual(audit_103["excluded"], 1)
            self.assertEqual(audit_103["exclude_reason"], "bad_query")
            self.assertEqual(audit_103["cache_updated"], 1)

            # Stats should exclude #102 and #103 from accuracy denominator
            stats = db.get_audit_stats()
            self.assertEqual(stats["total_reviewed"], 3)
            self.assertEqual(stats["excluded"], 2)
            self.assertEqual(stats["total_evaluated"], 1)
            self.assertEqual(stats["verified"], 1)
            self.assertEqual(stats["corrected"], 0)
            self.assertEqual(stats["missing_from_db"], 0)
            self.assertEqual(stats["exclude_reasons"], {"bad_query": 1, "yt_mismatch": 1})

            stats_out: list[str] = []
            audit_scrobbles.cmd_stats(db, output_fn=stats_out.append)
            joined = "\n".join(stats_out)
            self.assertIn("Overall Accuracy: 1/1 (100.0%) [2 excluded]", joined)
            self.assertIn("Excluded Reasons: bad_query=1, yt_mismatch=1", joined)

            # Re-editing #102 and accepting default [Y/n] includes Last.fm remediation
            res2_edit = audit_scrobbles.review_single_row(
                db,
                db.get_scrobble_history(102),
                input_fn=_inputs([
                    "e",
                    "1",                # yt_mismatch
                    "y",                # also queue correction
                    "deadmau5",         # expected artist
                    "Professional Griefers",  # expected track
                    "",                 # expected album
                    "y",                # confirm missing from DB
                    "",                 # default [Y/n] -> include Last.fm remediation
                    "",
                ]),
                output_fn=out2.append,
                now_ts=now_ts,
            )
            self.assertEqual(res2_edit, "excluded")
            self.assertEqual(db.get_scrobble_audit(102)["lastfm_status"], "pending")

    def test_format_timestamp_matches_lastfm_format_and_local_timezone(self):
        pct = timezone(timedelta(hours=-7), name="PCT")
        # Reference "now": 2026-12-19 16:27:00 PCT
        now_dt = datetime(2026, 12, 19, 16, 27, 0, tzinfo=pct)
        now_ts = int(now_dt.timestamp())

        # None timestamp
        self.assertEqual(audit_scrobbles.format_timestamp(None, now_ts=now_ts, tz=pct), "(unknown timestamp)")

        # < 60 seconds -> just now
        ts_30s = now_ts - 30
        self.assertEqual(
            audit_scrobbles.format_timestamp(ts_30s, now_ts=now_ts, tz=pct),
            "2026-12-19 16:26:30 PCT (just now)",
        )

        # 1 minute ago (singular)
        ts_1m = now_ts - 60
        self.assertEqual(
            audit_scrobbles.format_timestamp(ts_1m, now_ts=now_ts, tz=pct),
            "2026-12-19 16:26:00 PCT (1 minute ago)",
        )

        # 59 minutes ago (plural)
        ts_59m = now_ts - (59 * 60 + 59)
        self.assertEqual(
            audit_scrobbles.format_timestamp(ts_59m, now_ts=now_ts, tz=pct),
            "2026-12-19 15:27:01 PCT (59 minutes ago)",
        )

        # 1 hour ago (singular, starting at 60 minutes)
        ts_1h = now_ts - 3600
        self.assertEqual(
            audit_scrobbles.format_timestamp(ts_1h, now_ts=now_ts, tz=pct),
            "2026-12-19 15:27:00 PCT (1 hour ago)",
        )

        # 23 hours ago (plural, up to < 24 hours)
        ts_23h = now_ts - (23 * 3600)
        self.assertEqual(
            audit_scrobbles.format_timestamp(ts_23h, now_ts=now_ts, tz=pct),
            "2026-12-18 17:27:00 PCT (23 hours ago)",
        )

        # >= 24 hours -> "18 Dec 2:45pm" in local time (matches Last.fm screenshot)
        dt_245pm = datetime(2026, 12, 18, 14, 45, 0, tzinfo=pct)
        self.assertEqual(
            audit_scrobbles.format_timestamp(int(dt_245pm.timestamp()), now_ts=now_ts, tz=pct),
            "2026-12-18 14:45:00 PCT (18 Dec 2:45pm)",
        )

        # Single-digit day and midnight (12:05am)
        dt_midnight = datetime(2026, 12, 5, 0, 5, 0, tzinfo=pct)
        self.assertEqual(
            audit_scrobbles.format_timestamp(int(dt_midnight.timestamp()), now_ts=now_ts, tz=pct),
            "2026-12-05 00:05:00 PCT (5 Dec 12:05am) [>14d - TOO OLD FOR LAST.FM]",
        )

        # Noon (12:00pm)
        dt_noon = datetime(2026, 12, 17, 12, 0, 0, tzinfo=pct)
        self.assertEqual(
            audit_scrobbles.format_timestamp(int(dt_noon.timestamp()), now_ts=now_ts, tz=pct),
            "2026-12-17 12:00:00 PCT (17 Dec 12:00pm)",
        )

        # Dynamic system timezone (tz=None) matches datetime.fromtimestamp().astimezone()
        expected_local = datetime.fromtimestamp(int(dt_245pm.timestamp())).astimezone()
        expected_tz_label = expected_local.tzname() or expected_local.strftime("%z")
        dynamic_out = audit_scrobbles.format_timestamp(int(dt_245pm.timestamp()), now_ts=now_ts)
        self.assertIn(expected_local.strftime("%Y-%m-%d %H:%M:%S"), dynamic_out)
        self.assertIn(expected_tz_label, dynamic_out)

    def test_unreviewed_and_pending_scrobbles_sort_newest_first(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local_tracks.db")
            base_ts = 1797700000

            for req_id, offset in ((10, 0), (11, 3600), (12, 7200)):
                db.record_scrobble_history(
                    request_id=req_id,
                    query=f"song {req_id}",
                    resolved_title=f"Artist - Song {req_id}",
                    channel_name="Artist",
                    resolved_url=f"https://www.youtube.com/watch?v=vid{req_id:08d}",
                    cache_key=f"yt:vid{req_id:08d}",
                    track=f"Song {req_id}",
                    artist="Artist",
                    album="Album",
                    match_source="local",
                    scrobble_status="scrobbled",
                    scrobble_ts=base_ts + offset,
                )

            # Default unreviewed order is newest first
            unreviewed_desc = db.get_unreviewed_scrobbles()
            self.assertEqual([r["request_id"] for r in unreviewed_desc], [12, 11, 10])

            # Explicit oldest_first=True reverses the order
            unreviewed_asc = db.get_unreviewed_scrobbles(oldest_first=True)
            self.assertEqual([r["request_id"] for r in unreviewed_asc], [10, 11, 12])

            # cmd_review defaults to newest first
            seen_ids: list[int] = []
            answers = iter(["s", "s", "s"])
            audit_scrobbles.cmd_review(
                db,
                limit=10,
                input_fn=lambda _: next(answers),
                output_fn=lambda line: seen_ids.append(int(line.split()[-1])) if line.startswith("Request ID:") else None,
            )
            self.assertEqual(seen_ids, [12, 11, 10])

            # Mark all three as corrected with pending Last.fm remediation
            for req_id in (10, 11, 12):
                db.upsert_scrobble_audit(
                    request_id=req_id,
                    audit_status="corrected",
                    expected_artist="Right Artist",
                    expected_track=f"Right Song {req_id}",
                    lastfm_status="pending",
                    cache_updated=False,
                )

            pending = db.get_pending_audits()
            self.assertEqual([r["request_id"] for r in pending], [12, 11, 10])

            # cmd_pending prints deletions newest first
            pending_out: list[str] = []
            audit_scrobbles.cmd_pending(db, output_fn=pending_out.append, now_ts=base_ts + 10000)
            delete_lines = [line for line in pending_out if "| DELETE:" in line]
            self.assertEqual(len(delete_lines), 3)
            self.assertIn("request_id=12", delete_lines[0])
            self.assertIn("request_id=11", delete_lines[1])
            self.assertIn("request_id=10", delete_lines[2])

    def test_apply_marks_deletion_only_audits_applied(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = LocalTrackDB(Path(tmpdir) / "local_tracks.db")
            now_ts = int(datetime.now(timezone.utc).timestamp())

            for req_id, vid in ((101, "vid00000101"), (102, "vid00000102")):
                db.record_scrobble_history(
                    request_id=req_id,
                    query=f"karaoke query {req_id}",
                    resolved_title=f"Karaoke Track {req_id}",
                    channel_name="KaraokeChannel",
                    resolved_url=f"https://www.youtube.com/watch?v={vid}",
                    cache_key=f"yt:{vid}",
                    track="Wrong Song",
                    artist="Wrong Artist",
                    album="Wrong Album",
                    match_source="local",
                    scrobble_status="scrobbled",
                    scrobble_ts=now_ts - 600,
                )
                db.upsert_scrobble_audit(
                    request_id=req_id,
                    audit_status="corrected",
                    expected_artist=None,
                    expected_track=None,
                    lastfm_status="pending",
                    cache_updated=False,
                )

            # With skip_lastfm=True, query_cache updates but lastfm_status stays pending
            summary_skip = audit_scrobbles.apply_pending_audits(
                db,
                skip_lastfm=True,
                assume_yes=True,
                output_fn=lambda _: None,
                now_ts=now_ts,
            )
            self.assertEqual(summary_skip["cache_updated"], 2)
            self.assertEqual(summary_skip["marked_deleted"], 0)
            self.assertEqual(db.get_scrobble_audit(101)["lastfm_status"], "pending")
            self.assertEqual(db.get_scrobble_audit(102)["lastfm_status"], "pending")

            # Normal apply marks deletion-only rows as applied without requiring mark-deleted
            output_lines: list[str] = []
            summary = audit_scrobbles.apply_pending_audits(
                db,
                assume_yes=True,
                output_fn=output_lines.append,
                now_ts=now_ts,
            )
            self.assertEqual(summary["marked_deleted"], 2)
            self.assertEqual(db.get_scrobble_audit(101)["lastfm_status"], "applied")
            self.assertEqual(db.get_scrobble_audit(102)["lastfm_status"], "applied")
            self.assertIsNotNone(db.get_scrobble_audit(101)["applied_at"])
            self.assertEqual(db.get_pending_audits(), [])

            hit, cached = db.get_cached_match("https://www.youtube.com/watch?v=vid00000101")
            self.assertTrue(hit)
            self.assertIsNone(cached)


if __name__ == "__main__":
    unittest.main()
