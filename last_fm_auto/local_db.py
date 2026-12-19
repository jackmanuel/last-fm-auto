# last_fm_auto/local_db.py
"""
SQLite-backed local track database and persistent query-to-match cache.

Provides:
- Fast indexed & FTS5 local track matching with RapidFuzz and log1p(scrobble_count) tiebreaking.
- A persistent query_cache table supporting automatic caching and manual overrides/rejections.
"""
from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from rapidfuzz import fuzz, process, utils

from .logger import log

# Never use bot scrobble history dumps as canonical track/artist sources.
EXCLUDED_CSV_NAMES = {
    "cannonical_scrobble_history.csv",
    "canonical_scrobble_history.csv",
}

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")

_YEAR_PATTERN = r"(?:19|20)\d{2}"
_EDITION_CORE = (
    rf"(?:"
    rf"{_YEAR_PATTERN}\s+(?:digital\s+|hd\s+|stereo\s+|mono\s+)?remaster(?:ed)?(?:\s+(?:version|edition|mix))?"
    rf"|(?:digital(?:ly)?\s+|hd\s+)?remaster(?:ed)?(?:\s+{_YEAR_PATTERN})?(?:\s+(?:version|edition|mix))?"
    rf"|{_YEAR_PATTERN}\s+(?:[\w'&.]+\s+){{0,3}}mix"
    rf"|(?:original|mono|stereo)\s+mix"
    rf"|mono(?:\s+version)?"
    rf"|stereo(?:\s+version)?"
    rf"|(?:album|single|original)\s+version"
    rf"|radio\s+edit"
    rf"|bonus(?:\s+track)?"
    rf"|explicit(?:\s+version)?"
    rf"|clean(?:\s+version)?"
    rf"|(?:{_YEAR_PATTERN}\s+)?(?:deluxe|super\s+deluxe|anniversary|expanded|special|collector'?s)\s+edition"
    rf")"
)

_PAREN_FEATURE_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:feat|ft|prod)(?:\.\s*|\s+)|(?:featuring|with|produced\s+by)\s+|w/\s*)[^\)\]]+[\)\]]",
    re.IGNORECASE,
)
_TRAILING_FEATURE_RE = re.compile(
    r"(?:\s+[-\u2010-\u2015\u2212]\s+|\s+)(?:(?:feat|ft|prod)(?:\.\s*|\s+)|(?:featuring|produced\s+by)\s+)\S.*$",
    re.IGNORECASE,
)
_PAREN_EDITION_RE = re.compile(
    rf"\s*[\(\[]\s*{_EDITION_CORE}\s*[\)\]]",
    re.IGNORECASE,
)
_DASH_EDITION_RE = re.compile(
    rf"\s+[-\u2010-\u2015\u2212]\s+{_EDITION_CORE}\s*$",
    re.IGNORECASE,
)


def normalize_text(value: str | None) -> str:
    """Lowercases and collapses whitespace for canonical key normalization."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", str(value).strip().casefold())


def strip_track_noise(track: str | None) -> str:
    """
    Strips common remaster, reissue/edition, and featured-artist suffixes from a
    track title for fuzzy matching while leaving distinct recordings (such as
    Live, Acoustic, Demo, Remix, or Taylor's Version) intact.
    Falls back to the original trimmed title if stripping would leave it empty.
    """
    if not track:
        return ""
    original = re.sub(r"\s+", " ", str(track).strip())
    if not original:
        return ""

    cleaned = original
    previous = None
    while previous != cleaned:
        previous = cleaned
        cleaned = _PAREN_FEATURE_RE.sub(" ", cleaned)
        cleaned = _PAREN_EDITION_RE.sub(" ", cleaned)
        cleaned = _DASH_EDITION_RE.sub("", cleaned)
        cleaned = _TRAILING_FEATURE_RE.sub("", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned or not utils.default_process(cleaned):
        return original
    return cleaned


def process_ordered(value: str | None) -> str:
    """Case-folds and strips punctuation while preserving word order."""
    if not value:
        return ""
    return utils.default_process(str(value))


def process_sorted(value: str | None) -> str:
    """Case-folds, strips punctuation, and sorts tokens alphabetically."""
    processed = process_ordered(value)
    if not processed:
        return ""
    return " ".join(sorted(processed.split()))


def build_processed_track_fields(track: str, artist: str) -> Tuple[str, str, str, str]:
    """
    Computes pre-processed matching columns for a (track, artist) pair:
    ``(track_clean, track_clean_norm, track_proc, combined_proc)``.
    """
    track_clean = strip_track_noise(track)
    track_clean_norm = process_ordered(track_clean)
    track_proc = process_sorted(track_clean)
    combined_proc = process_sorted(f"{artist} {track_clean}")
    return track_clean, track_clean_norm, track_proc, combined_proc


def extract_youtube_video_id(value: str) -> Optional[str]:
    """Extracts an 11-character YouTube video ID from common YouTube URL formats or yt:<id> keys."""
    if not value:
        return None
    text = value.strip()
    if text.lower().startswith("yt:"):
        vid = text[3:].strip()
        return vid if _YOUTUBE_ID_RE.match(vid) else None
    if "youtube.com" not in text.lower() and "youtu.be" not in text.lower():
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None

    host = (parsed.netloc or "").lower()
    if "youtu.be" in host:
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if _YOUTUBE_ID_RE.match(vid) else None

    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            vid = qs["v"][0]
            return vid if _YOUTUBE_ID_RE.match(vid) else None
        path_parts = [p for p in parsed.path.split("/") if p]
        if len(path_parts) >= 2 and path_parts[0] in ("shorts", "embed", "live", "v"):
            vid = path_parts[1]
            return vid if _YOUTUBE_ID_RE.match(vid) else None

    return None


def normalize_cache_key(query: str) -> str:
    """Normalizes a raw query or YouTube URL into a stable query_cache key."""
    yt_id = extract_youtube_video_id(query)
    if yt_id:
        return f"yt:{yt_id}"
    return normalize_text(query)


def discover_source_csvs(data_dir: Path | str) -> List[Path]:
    """
    Discovers canonical Last.fm export CSVs in ``data_dir``.
    Explicitly excludes bot scrobble history dumps such as
    ``cannonical_scrobble_history.csv``.
    """
    base = Path(data_dir)
    if not base.is_dir():
        return []

    csvs = sorted(base.glob("lastfmstats-*.csv"))
    return [p for p in csvs if p.name.casefold() not in EXCLUDED_CSV_NAMES]


def _pick_best_candidate(
    candidates: List[Tuple[Dict[str, Any], float]],
    min_similarity: float,
    weight_similarity: float,
    weight_popularity: float,
) -> Optional[Dict[str, Any]]:
    """
    Ranks eligible candidates (similarity >= min_similarity) using a weighted sum
    of normalized similarity and log1p(scrobble_count).
    """
    eligible = [(rec, sim) for rec, sim in candidates if sim >= min_similarity]
    if not eligible:
        return None

    if weight_popularity <= 0.0:
        best_rec, best_sim = max(eligible, key=lambda item: item[1])
    else:
        log_pops = [math.log1p(max(0, int(rec.get("scrobble_count", 1)))) for rec, _ in eligible]
        max_log_pop = max(log_pops) if log_pops else 0.0

        best_rec = None
        best_sim = 0.0
        best_score = -1.0
        for (rec, sim), lp in zip(eligible, log_pops):
            norm_sim = sim / 100.0
            norm_pop = (lp / max_log_pop) if max_log_pop > 0 else 0.0
            score = (weight_similarity * norm_sim) + (weight_popularity * norm_pop)
            if score > best_score:
                best_score = score
                best_rec = rec
                best_sim = sim

    if best_rec is None:
        return None

    result: Dict[str, Any] = {
        "name": best_rec["track"],
        "artist": best_rec["artist"],
        "similarity": best_sim,
        "scrobble_count": best_rec.get("scrobble_count", 1),
    }
    album = best_rec.get("album")
    if album:
        result["album"] = album
    return result


class LocalTrackDB:
    """SQLite-backed local track catalog and persistent query match cache."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._unique_artists_cache: Optional[List[str]] = None
        self._split_artists_cache: Optional[List[str]] = None
        self._all_artists_cache: Optional[List[str]] = None
        self._fallback_rows_cache: Optional[List[Dict[str, Any]]] = None
        self._fallback_combined_cache: Optional[List[str]] = None
        self._fallback_tracks_cache: Optional[List[str]] = None
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tracks (
                    id INTEGER PRIMARY KEY,
                    track TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    album TEXT NOT NULL DEFAULT '',
                    track_norm TEXT NOT NULL,
                    artist_norm TEXT NOT NULL,
                    track_clean TEXT NOT NULL DEFAULT '',
                    track_clean_norm TEXT NOT NULL DEFAULT '',
                    track_proc TEXT NOT NULL DEFAULT '',
                    combined_proc TEXT NOT NULL DEFAULT '',
                    scrobble_count INTEGER NOT NULL DEFAULT 1,
                    is_manual INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(track_norm, artist_norm)
                );

                CREATE INDEX IF NOT EXISTS idx_tracks_artist_norm ON tracks(artist_norm);
                CREATE INDEX IF NOT EXISTS idx_tracks_track_norm ON tracks(track_norm);

                CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
                    track_clean,
                    artist,
                    content='tracks',
                    content_rowid='id',
                    tokenize='unicode61 remove_diacritics 2'
                );

                CREATE TABLE IF NOT EXISTS artists (
                    artist_norm TEXT PRIMARY KEY,
                    artist TEXT NOT NULL,
                    scrobble_count INTEGER NOT NULL DEFAULT 1,
                    high_priority_scrobbles INTEGER NOT NULL DEFAULT 0,
                    is_high_priority INTEGER NOT NULL DEFAULT 0,
                    allow_split INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_artists_allow_split ON artists(allow_split);

                CREATE TABLE IF NOT EXISTS query_cache (
                    cache_key TEXT PRIMARY KEY,
                    raw_query TEXT NOT NULL,
                    track TEXT,
                    artist TEXT,
                    album TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL,
                    is_manual INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS db_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scrobble_history (
                    request_id INTEGER PRIMARY KEY,
                    query TEXT NOT NULL DEFAULT '',
                    resolved_title TEXT NOT NULL DEFAULT '',
                    channel_name TEXT NOT NULL DEFAULT '',
                    resolved_url TEXT NOT NULL DEFAULT '',
                    cache_key TEXT NOT NULL DEFAULT '',
                    track TEXT,
                    artist TEXT,
                    album TEXT NOT NULL DEFAULT '',
                    match_source TEXT NOT NULL,
                    scrobble_status TEXT NOT NULL,
                    scrobble_ts INTEGER,
                    code_version TEXT NOT NULL DEFAULT '',
                    catalogue_version TEXT NOT NULL DEFAULT '',
                    api_enabled INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_scrobble_history_recorded_at ON scrobble_history(recorded_at);

                CREATE TABLE IF NOT EXISTS scrobble_audits (
                    request_id INTEGER PRIMARY KEY REFERENCES scrobble_history(request_id),
                    audit_status TEXT NOT NULL,
                    expected_track TEXT,
                    expected_artist TEXT,
                    expected_album TEXT NOT NULL DEFAULT '',
                    missing_from_db INTEGER NOT NULL DEFAULT 0,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    exclude_reason TEXT NOT NULL DEFAULT '',
                    lastfm_status TEXT NOT NULL,
                    cache_updated INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    audited_at TEXT NOT NULL,
                    applied_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_scrobble_audits_lastfm_status ON scrobble_audits(lastfm_status);
                """
            )
            self._migrate_processed_columns(conn)

    def _migrate_processed_columns(self, conn: sqlite3.Connection) -> None:
        """
        Migrates older SQLite databases by adding pre-processed track columns,
        backfilling existing rows, and updating ``tracks_fts`` to index ``track_clean``.
        """
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        if "is_manual" not in existing_cols:
            conn.execute("ALTER TABLE tracks ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0")
            conn.commit()

        required_cols = ("track_clean", "track_clean_norm", "track_proc", "combined_proc")
        added_any = False
        for col in required_cols:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                added_any = True

        # Check if FTS5 still points to the legacy `track` column instead of `track_clean`
        fts_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tracks_fts'"
        ).fetchone()
        fts_needs_recreate = bool(fts_row and "track_clean" not in (fts_row["sql"] or ""))

        if added_any:
            rows = conn.execute("SELECT id, track, artist FROM tracks").fetchall()
            if rows:
                updates = []
                for r in rows:
                    tc, tcn, tp, cp = build_processed_track_fields(r["track"], r["artist"])
                    updates.append((tc, tcn, tp, cp, r["id"]))
                conn.executemany(
                    """
                    UPDATE tracks
                    SET track_clean = ?, track_clean_norm = ?, track_proc = ?, combined_proc = ?
                    WHERE id = ?
                    """,
                    updates,
                )

        if added_any or fts_needs_recreate:
            conn.execute("DROP TABLE IF EXISTS tracks_fts")
            conn.execute(
                """
                CREATE VIRTUAL TABLE tracks_fts USING fts5(
                    track_clean,
                    artist,
                    content='tracks',
                    content_rowid='id',
                    tokenize='unicode61 remove_diacritics 2'
                )
                """
            )
            conn.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
            conn.commit()

    def _invalidate_memory_caches(self) -> None:
        self._unique_artists_cache = None
        self._split_artists_cache = None
        self._all_artists_cache = None
        self._fallback_rows_cache = None
        self._fallback_combined_cache = None
        self._fallback_tracks_cache = None

    def track_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()
            return int(row[0]) if row else 0

    def artist_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM artists").fetchone()
            if row and int(row[0]) > 0:
                return int(row[0])
            row = conn.execute("SELECT COUNT(DISTINCT artist_norm) FROM tracks").fetchone()
            return int(row[0]) if row else 0

    def split_artist_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM artists WHERE allow_split = 1").fetchone()
            return int(row[0]) if row else 0

    def cache_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM query_cache").fetchone()
            return int(row[0]) if row else 0

    def scrobble_history_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM scrobble_history").fetchone()
            return int(row[0]) if row else 0

    def get_metadata(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM db_metadata WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_metadata(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO db_metadata (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )
            conn.commit()

    def get_catalogue_version(self) -> str:
        return self.get_metadata("catalogue_version", "")

    def find_exact_track(self, track: str, artist: str) -> Optional[Dict[str, Any]]:
        """Returns the canonical track row matching normalized (track, artist), or None."""
        track_norm = normalize_text(track)
        artist_norm = normalize_text(artist)
        if not track_norm or not artist_norm:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT track, artist, album, scrobble_count, is_manual
                FROM tracks
                WHERE track_norm = ? AND artist_norm = ?
                """,
                (track_norm, artist_norm),
            ).fetchone()
            return dict(row) if row else None

    def build_from_csvs(
        self,
        csv_paths: Iterable[Path | str],
        high_priority_sources: Optional[Iterable[str]] = None,
        min_track_scrobbles_high_priority: int = 1,
        min_track_scrobbles_low_priority: int = 1,
        min_artist_scrobbles_high_priority: int = 1,
        min_artist_scrobbles_low_priority: int = 1,
        rejected_comma_artists: Optional[Iterable[str]] = None,
        allowed_artists: Optional[Iterable[str]] = None,
        min_collision_hits: int = 15,
        max_collision_scrobbles: int = 150,
    ) -> Dict[str, int]:
        """
        Rebuilds the ``tracks``, ``tracks_fts``, and ``artists`` tables from
        semicolon-delimited Last.fm export CSVs while preserving ``query_cache``.
        """
        hp_tokens = [s.strip().casefold() for s in (high_priority_sources or []) if s and s.strip()]
        rejected_set = {normalize_text(a) for a in (rejected_comma_artists or []) if a}
        allowed_set = {normalize_text(a) for a in (allowed_artists or []) if a}

        counts: Counter[Tuple[str, str]] = Counter()
        artist_total_counts: Counter[str] = Counter()
        artist_hp_counts: Counter[str] = Counter()
        canonical: Dict[Tuple[str, str], Tuple[str, str]] = {}
        canonical_from_hp: set[Tuple[str, str]] = set()
        canonical_artist: Dict[str, str] = {}
        canonical_artist_from_hp: set[str] = set()
        album_counts: Dict[Tuple[str, str], Counter[str]] = {}
        total_rows = 0
        files_used = 0

        # Snapshot manually added tracks so they survive the CSV rebuild.
        with self._connect() as conn:
            saved_manual_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT track, artist, album, track_norm, artist_norm, scrobble_count
                    FROM tracks
                    WHERE is_manual = 1
                    """
                ).fetchall()
            ]
        saved_manual_keys = {(r["track_norm"], r["artist_norm"]) for r in saved_manual_rows}
        source_csv_names: List[str] = []

        for raw_path in csv_paths:
            path = Path(raw_path)
            if path.name.casefold() in EXCLUDED_CSV_NAMES:
                log.warning(f"Skipping excluded CSV file: {path.name}")
                continue
            if not path.is_file():
                log.warning(f"Source CSV not found: {path}")
                continue

            files_used += 1
            source_csv_names.append(path.name)
            stem_cf = path.stem.casefold()
            is_hp_file = any(tok in stem_cf for tok in hp_tokens) if hp_tokens else False

            with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                reader = csv.DictReader(f, delimiter=";")
                if not reader.fieldnames or "Track" not in reader.fieldnames or "Artist" not in reader.fieldnames:
                    log.warning(f"CSV '{path.name}' is missing 'Track' or 'Artist' columns; skipping.")
                    continue
                for row in reader:
                    total_rows += 1
                    track = (row.get("Track") or "").strip()
                    artist = (row.get("Artist") or "").strip()
                    album = (row.get("Album") or "").strip()
                    if not track or not artist:
                        continue

                    track_norm = normalize_text(track)
                    artist_norm = normalize_text(artist)
                    key = (track_norm, artist_norm)
                    counts[key] += 1
                    artist_total_counts[artist_norm] += 1
                    if is_hp_file:
                        artist_hp_counts[artist_norm] += 1

                    # Prefer canonical capitalization from high-priority CSVs
                    if key not in canonical or (is_hp_file and key not in canonical_from_hp):
                        canonical[key] = (track, artist)
                        if is_hp_file:
                            canonical_from_hp.add(key)

                    if artist_norm not in canonical_artist or (
                        is_hp_file and artist_norm not in canonical_artist_from_hp
                    ):
                        canonical_artist[artist_norm] = artist
                        if is_hp_file:
                            canonical_artist_from_hp.add(artist_norm)

                    if album:
                        if key not in album_counts:
                            album_counts[key] = Counter()
                        album_counts[key][album] += 1

        # Filter tracks: keep >= min_track_scrobbles_high_priority for high-priority artists,
        # and >= min_track_scrobbles_low_priority for low-priority artists.
        records = []
        kept_track_keys: set[Tuple[str, str]] = set()
        kept_artist_norms: set[str] = set()
        tracks_dropped = 0
        for (track_norm, artist_norm), scrobble_count in counts.items():
            key = (track_norm, artist_norm)
            is_manual_track = key in saved_manual_keys
            is_hp_artist = artist_hp_counts.get(artist_norm, 0) > 0
            min_req = min_track_scrobbles_high_priority if is_hp_artist else min_track_scrobbles_low_priority
            if scrobble_count < min_req and not is_manual_track:
                tracks_dropped += 1
                continue

            track_name, artist_name = canonical[key]
            alb_counter = album_counts.get(key)
            best_album = alb_counter.most_common(1)[0][0] if alb_counter else ""
            track_clean, track_clean_norm, track_proc, combined_proc = build_processed_track_fields(
                track_name, artist_name
            )
            records.append(
                (
                    track_name,
                    artist_name,
                    best_album,
                    track_norm,
                    artist_norm,
                    track_clean,
                    track_clean_norm,
                    track_proc,
                    combined_proc,
                    scrobble_count,
                    1 if is_manual_track else 0,
                )
            )
            kept_track_keys.add(key)
            kept_artist_norms.add(artist_norm)

        # Re-insert any manually added tracks that did not appear in the CSVs.
        manual_tracks_preserved = 0
        for m in saved_manual_rows:
            key = (m["track_norm"], m["artist_norm"])
            manual_tracks_preserved += 1
            if key in kept_track_keys:
                continue
            track_name = m["track"]
            artist_name = m["artist"]
            track_clean, track_clean_norm, track_proc, combined_proc = build_processed_track_fields(
                track_name, artist_name
            )
            records.append(
                (
                    track_name,
                    artist_name,
                    m["album"] or "",
                    m["track_norm"],
                    m["artist_norm"],
                    track_clean,
                    track_clean_norm,
                    track_proc,
                    combined_proc,
                    max(1, int(m["scrobble_count"])),
                    1,
                )
            )
            kept_track_keys.add(key)
            kept_artist_norms.add(m["artist_norm"])
            if m["artist_norm"] not in canonical_artist:
                canonical_artist[m["artist_norm"]] = artist_name
            if artist_total_counts[m["artist_norm"]] == 0:
                artist_total_counts[m["artist_norm"]] = max(1, int(m["scrobble_count"]))

        # Compute end-of-title collision counts across kept tracks for allow_split filtering
        trailing_hits: Counter[str] = Counter()
        for rec in records:
            track_norm = rec[3]
            artist_norm = rec[4]
            words = re.findall(r"[a-z0-9]+", track_norm)
            if len(words) >= 2:
                for k in (1, 2):
                    if len(words) > k:
                        tail = " ".join(words[-k:])
                        if tail in kept_artist_norms and tail != artist_norm:
                            trailing_hits[tail] += 1

        artist_records = []
        split_allowed_count = 0
        for artist_norm in sorted(kept_artist_norms):
            artist_name = canonical_artist[artist_norm]
            total_scrobbles = artist_total_counts[artist_norm]
            hp_scrobbles = artist_hp_counts.get(artist_norm, 0)
            is_hp = 1 if hp_scrobbles > 0 else 0

            meets_scrobble_cutoff = (
                (is_hp and hp_scrobbles >= min_artist_scrobbles_high_priority)
                or (total_scrobbles >= min_artist_scrobbles_low_priority)
            )

            allow_split = meets_scrobble_cutoff
            if allow_split and artist_norm in rejected_set:
                allow_split = False
            if allow_split and artist_norm not in allowed_set:
                if len(artist_name) <= 2:
                    allow_split = False
                elif (
                    trailing_hits.get(artist_norm, 0) >= min_collision_hits
                    and total_scrobbles < max_collision_scrobbles
                ):
                    allow_split = False

            if allow_split:
                split_allowed_count += 1

            artist_records.append(
                (
                    artist_norm,
                    artist_name,
                    total_scrobbles,
                    hp_scrobbles,
                    is_hp,
                    1 if allow_split else 0,
                )
            )

        catalogue_version = datetime.now(timezone.utc).isoformat()
        build_info = json.dumps(
            {
                "catalogue_version": catalogue_version,
                "source_csvs": source_csv_names,
                "unique_tracks": len(records),
                "unique_artists": len(artist_records),
                "manual_tracks_preserved": manual_tracks_preserved,
                "min_track_scrobbles_high_priority": min_track_scrobbles_high_priority,
                "min_track_scrobbles_low_priority": min_track_scrobbles_low_priority,
                "min_artist_scrobbles_high_priority": min_artist_scrobbles_high_priority,
                "min_artist_scrobbles_low_priority": min_artist_scrobbles_low_priority,
            }
        )

        with self._connect() as conn:
            conn.execute("DELETE FROM tracks")
            conn.executemany(
                """
                INSERT INTO tracks (
                    track, artist, album, track_norm, artist_norm,
                    track_clean, track_clean_norm, track_proc, combined_proc, scrobble_count, is_manual
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                records,
            )
            conn.execute("DELETE FROM artists")
            conn.executemany(
                """
                INSERT INTO artists (
                    artist_norm, artist, scrobble_count, high_priority_scrobbles, is_high_priority, allow_split
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                artist_records,
            )
            conn.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
            conn.execute(
                """
                INSERT INTO db_metadata (key, value) VALUES ('catalogue_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (catalogue_version,),
            )
            conn.execute(
                """
                INSERT INTO db_metadata (key, value) VALUES ('catalogue_build_info', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (build_info,),
            )
            conn.commit()

        self._invalidate_memory_caches()
        return {
            "files_used": files_used,
            "total_rows": total_rows,
            "unique_tracks": len(records),
            "tracks_dropped": tracks_dropped,
            "unique_artists": len(artist_records),
            "split_artists": split_allowed_count,
            "manual_tracks_preserved": manual_tracks_preserved,
            "catalogue_version": catalogue_version,
        }

    def add_track(
        self,
        track: str,
        artist: str,
        album: str = "",
        scrobble_count: int = 1,
        is_manual: bool = True,
    ) -> bool:
        """
        Inserts or updates a single track in the local DB and refreshes FTS5.
        Manual tracks (``is_manual=True``) are preserved across CSV rebuilds.
        Returns True if a new track was inserted, False if an existing track was updated.
        """
        track_trimmed = track.strip()
        artist_trimmed = artist.strip()
        album_trimmed = (album or "").strip()
        track_norm = normalize_text(track_trimmed)
        artist_norm = normalize_text(artist_trimmed)
        if not track_norm or not artist_norm:
            raise ValueError("Track and artist must be non-empty.")

        track_clean, track_clean_norm, track_proc, combined_proc = build_processed_track_fields(
            track_trimmed, artist_trimmed
        )
        manual_flag = 1 if is_manual else 0

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, album, scrobble_count, is_manual FROM tracks WHERE track_norm = ? AND artist_norm = ?",
                (track_norm, artist_norm),
            ).fetchone()

            if existing:
                new_album = album_trimmed or existing["album"]
                new_count = max(int(existing["scrobble_count"]), int(scrobble_count))
                new_manual = max(int(existing["is_manual"]), manual_flag)
                conn.execute(
                    """
                    UPDATE tracks
                    SET track = ?, artist = ?, album = ?,
                        track_clean = ?, track_clean_norm = ?, track_proc = ?, combined_proc = ?,
                        scrobble_count = ?, is_manual = ?
                    WHERE id = ?
                    """,
                    (
                        track_trimmed,
                        artist_trimmed,
                        new_album,
                        track_clean,
                        track_clean_norm,
                        track_proc,
                        combined_proc,
                        new_count,
                        new_manual,
                        existing["id"],
                    ),
                )
                inserted = False
            else:
                conn.execute(
                    """
                    INSERT INTO tracks (
                        track, artist, album, track_norm, artist_norm,
                        track_clean, track_clean_norm, track_proc, combined_proc, scrobble_count, is_manual
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        track_trimmed,
                        artist_trimmed,
                        album_trimmed,
                        track_norm,
                        artist_norm,
                        track_clean,
                        track_clean_norm,
                        track_proc,
                        combined_proc,
                        max(1, int(scrobble_count)),
                        manual_flag,
                    ),
                )
                inserted = True

            conn.execute(
                """
                INSERT INTO artists (artist_norm, artist, scrobble_count, high_priority_scrobbles, is_high_priority, allow_split)
                VALUES (?, ?, ?, 0, 0, ?)
                ON CONFLICT(artist_norm) DO UPDATE SET
                    artist = excluded.artist,
                    scrobble_count = MAX(artists.scrobble_count, excluded.scrobble_count)
                """,
                (artist_norm, artist_trimmed, max(1, int(scrobble_count)), 1 if len(artist_trimmed) > 2 else 0),
            )

            conn.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
            if inserted:
                now_version = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO db_metadata (key, value) VALUES ('catalogue_version', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (now_version,),
                )
            conn.commit()

        self._invalidate_memory_caches()
        return inserted

    # --- Query Cache Methods ---

    def get_cached_match(
        self,
        query: str,
        resolved_title: Optional[str] = None,
        resolved_url: Optional[str] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """
        Looks up a cached match in ``query_cache``.
        Checks ``resolved_url`` (normalized to ``yt:<video_id>`` for YouTube URLs)
        first when provided, then falls back to ``query`` and ``resolved_title``.
        Returns ``(hit, match_dict_or_None)`` where ``(True, None)`` indicates an
        explicit cached ``no_match`` rejection.
        """
        keys_to_try = []
        if resolved_url:
            k_url = normalize_cache_key(resolved_url)
            if k_url:
                keys_to_try.append(k_url)
        if query:
            k = normalize_cache_key(query)
            if k and k not in keys_to_try:
                keys_to_try.append(k)
        if resolved_title:
            k_res = normalize_cache_key(resolved_title)
            if k_res and k_res not in keys_to_try:
                keys_to_try.append(k_res)

        if not keys_to_try:
            return False, None

        with self._connect() as conn:
            for key in keys_to_try:
                row = conn.execute(
                    "SELECT track, artist, album, source, is_manual FROM query_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is not None:
                    if row["source"] == "no_match" or not row["track"] or not row["artist"]:
                        return True, None
                    result: Dict[str, Any] = {
                        "name": row["track"],
                        "artist": row["artist"],
                        "cached": True,
                        "is_manual": bool(row["is_manual"]),
                    }
                    if row["album"]:
                        result["album"] = row["album"]
                    return True, result

        return False, None

    def upsert_cached_match(
        self,
        query: str,
        track: Optional[str],
        artist: Optional[str],
        album: str = "",
        source: str = "local",
        is_manual: bool = False,
        overwrite_manual: bool = False,
    ) -> bool:
        """
        Stores a query -> match mapping in ``query_cache``.
        Automatic writes (is_manual=False) never overwrite existing manual overrides
        unless overwrite_manual=True.
        Returns True if the row was written, False if skipped to protect a manual override.
        """
        cache_key = normalize_cache_key(query)
        if not cache_key:
            return False

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT is_manual FROM query_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if existing and existing["is_manual"] and not is_manual and not overwrite_manual:
                return False

            conn.execute(
                """
                INSERT INTO query_cache (cache_key, raw_query, track, artist, album, source, is_manual, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    raw_query = excluded.raw_query,
                    track = excluded.track,
                    artist = excluded.artist,
                    album = excluded.album,
                    source = excluded.source,
                    is_manual = excluded.is_manual,
                    updated_at = excluded.updated_at
                """,
                (
                    cache_key,
                    query.strip(),
                    track.strip() if track else None,
                    artist.strip() if artist else None,
                    (album or "").strip(),
                    source,
                    1 if is_manual else 0,
                    now,
                ),
            )
            conn.commit()
        return True

    def delete_cached_match(self, query: str) -> bool:
        """Deletes a cached query entry by raw query or normalized key."""
        cache_key = normalize_cache_key(query)
        if not cache_key:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM query_cache WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return cur.rowcount > 0

    def list_cached_matches(
        self,
        manual_only: bool = False,
        auto_only: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Lists entries in ``query_cache``, most recently updated first."""
        sql = "SELECT * FROM query_cache"
        params: List[Any] = []
        if manual_only:
            sql += " WHERE is_manual = 1"
        elif auto_only:
            sql += " WHERE is_manual = 0"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    # --- Scrobble History & Audit Methods ---

    def record_scrobble_history(
        self,
        request_id: int,
        query: str,
        resolved_title: str,
        channel_name: Optional[str],
        resolved_url: Optional[str],
        cache_key: str,
        track: Optional[str],
        artist: Optional[str],
        album: str,
        match_source: str,
        scrobble_status: str,
        scrobble_ts: Optional[int],
        code_version: str = "",
        catalogue_version: Optional[str] = None,
        api_enabled: bool = False,
    ) -> bool:
        """
        Appends an immutable per-play scrobble record to ``scrobble_history``.
        Uses INSERT OR IGNORE so existing rows for a ``request_id`` are never modified.
        Returns True if a new row was inserted, False if ``request_id`` already existed.
        """
        now = datetime.now(timezone.utc).isoformat()
        cat_ver = catalogue_version if catalogue_version is not None else self.get_catalogue_version()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO scrobble_history (
                    request_id, query, resolved_title, channel_name, resolved_url,
                    cache_key, track, artist, album, match_source, scrobble_status,
                    scrobble_ts, code_version, catalogue_version, api_enabled, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(request_id),
                    (query or "").strip(),
                    (resolved_title or "").strip(),
                    (channel_name or "").strip(),
                    (resolved_url or "").strip(),
                    (cache_key or "").strip(),
                    track.strip() if track else None,
                    artist.strip() if artist else None,
                    (album or "").strip(),
                    match_source,
                    scrobble_status,
                    int(scrobble_ts) if scrobble_ts is not None else None,
                    (code_version or "").strip(),
                    (cat_ver or "").strip(),
                    1 if api_enabled else 0,
                    now,
                ),
            )
            inserted = cur.rowcount > 0
            if inserted and match_source == "cache_manual":
                conn.execute(
                    """
                    INSERT OR IGNORE INTO scrobble_audits (
                        request_id, audit_status, expected_track, expected_artist, expected_album,
                        missing_from_db, lastfm_status, cache_updated, notes, audited_at, applied_at
                    )
                    VALUES (?, 'verified', NULL, NULL, '', 0, 'not_needed', 1, 'auto-verified (cache_manual)', ?, NULL)
                    """,
                    (int(request_id), now),
                )
            conn.commit()
            return inserted

    def auto_verify_cache_manual(self) -> int:
        """
        Automatically marks any unreviewed ``scrobble_history`` rows with
        ``match_source = 'cache_manual'`` as ``verified`` in ``scrobble_audits``.
        Returns the number of rows auto-verified.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO scrobble_audits (
                    request_id, audit_status, expected_track, expected_artist, expected_album,
                    missing_from_db, lastfm_status, cache_updated, notes, audited_at, applied_at
                )
                SELECT
                    h.request_id, 'verified', NULL, NULL, '', 0, 'not_needed', 1,
                    'auto-verified (cache_manual)', ?, NULL
                FROM scrobble_history h
                LEFT JOIN scrobble_audits a ON a.request_id = h.request_id
                WHERE a.request_id IS NULL
                  AND h.match_source = 'cache_manual'
                """,
                (now,),
            )
            conn.commit()
            return int(cur.rowcount)

    def get_scrobble_history(self, request_id: int) -> Optional[Dict[str, Any]]:
        """Returns a single immutable scrobble_history row by request_id, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scrobble_history WHERE request_id = ?",
                (int(request_id),),
            ).fetchone()
            return dict(row) if row else None

    def get_unreviewed_scrobbles(
        self,
        limit: int = 100,
        oldest_first: bool = False,
    ) -> List[Dict[str, Any]]:
        """Returns scrobble_history rows that do not yet have an entry in scrobble_audits, newest first by default."""
        order = "ASC" if oldest_first else "DESC"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT h.*
                FROM scrobble_history h
                LEFT JOIN scrobble_audits a ON a.request_id = h.request_id
                WHERE a.request_id IS NULL
                ORDER BY COALESCE(h.scrobble_ts, 0) {order}, h.request_id {order}
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_scrobble_audit(
        self,
        request_id: int,
        audit_status: str,
        expected_track: Optional[str] = None,
        expected_artist: Optional[str] = None,
        expected_album: str = "",
        missing_from_db: bool = False,
        excluded: bool = False,
        exclude_reason: str = "",
        lastfm_status: str = "not_needed",
        cache_updated: bool = False,
        notes: str = "",
    ) -> None:
        """Creates or updates an audit entry for a given scrobble_history request_id."""
        if audit_status not in ("verified", "corrected"):
            raise ValueError("audit_status must be 'verified' or 'corrected'.")
        if lastfm_status not in ("not_needed", "pending", "applied", "too_old", "skipped"):
            raise ValueError("Invalid lastfm_status.")

        clean_reason = (exclude_reason or "").strip() if excluded else ""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scrobble_audits (
                    request_id, audit_status, expected_track, expected_artist, expected_album,
                    missing_from_db, excluded, exclude_reason, lastfm_status, cache_updated,
                    notes, audited_at, applied_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(request_id) DO UPDATE SET
                    audit_status = excluded.audit_status,
                    expected_track = excluded.expected_track,
                    expected_artist = excluded.expected_artist,
                    expected_album = excluded.expected_album,
                    missing_from_db = excluded.missing_from_db,
                    excluded = excluded.excluded,
                    exclude_reason = excluded.exclude_reason,
                    lastfm_status = excluded.lastfm_status,
                    cache_updated = excluded.cache_updated,
                    notes = excluded.notes,
                    audited_at = excluded.audited_at,
                    applied_at = NULL
                """,
                (
                    int(request_id),
                    audit_status,
                    expected_track.strip() if expected_track else None,
                    expected_artist.strip() if expected_artist else None,
                    (expected_album or "").strip(),
                    1 if missing_from_db else 0,
                    1 if excluded else 0,
                    clean_reason,
                    lastfm_status,
                    1 if cache_updated else 0,
                    (notes or "").strip(),
                    now,
                ),
            )
            conn.commit()

    def get_scrobble_audit(self, request_id: int) -> Optional[Dict[str, Any]]:
        """Returns the audit row joined with its scrobble_history row, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    h.*,
                    a.audit_status,
                    a.expected_track,
                    a.expected_artist,
                    a.expected_album,
                    a.missing_from_db,
                    a.excluded,
                    a.exclude_reason,
                    a.lastfm_status,
                    a.cache_updated,
                    a.notes,
                    a.audited_at,
                    a.applied_at
                FROM scrobble_audits a
                JOIN scrobble_history h ON h.request_id = a.request_id
                WHERE a.request_id = ?
                """,
                (int(request_id),),
            ).fetchone()
            return dict(row) if row else None

    def delete_scrobble_audit(self, request_id: int) -> bool:
        """Deletes an audit entry so the scrobble returns to the unreviewed queue."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM scrobble_audits WHERE request_id = ?",
                (int(request_id),),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_pending_audits(self) -> List[Dict[str, Any]]:
        """
        Returns corrected audits that still have pending Last.fm remediation
        or have not yet been synced to query_cache, sorted newest first to match Last.fm.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    h.*,
                    a.audit_status,
                    a.expected_track,
                    a.expected_artist,
                    a.expected_album,
                    a.missing_from_db,
                    a.excluded,
                    a.exclude_reason,
                    a.lastfm_status,
                    a.cache_updated,
                    a.notes,
                    a.audited_at,
                    a.applied_at
                FROM scrobble_audits a
                JOIN scrobble_history h ON h.request_id = a.request_id
                WHERE a.audit_status = 'corrected'
                  AND (a.lastfm_status = 'pending' OR a.cache_updated = 0)
                ORDER BY COALESCE(h.scrobble_ts, 0) DESC, h.request_id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_audit_remediation(
        self,
        request_id: int,
        lastfm_status: Optional[str] = None,
        cache_updated: Optional[bool] = None,
        applied_at: Optional[str] = None,
    ) -> bool:
        """Updates remediation tracking fields on an existing scrobble_audits row."""
        updates: List[str] = []
        params: List[Any] = []
        if lastfm_status is not None:
            if lastfm_status not in ("not_needed", "pending", "applied", "too_old", "skipped"):
                raise ValueError("Invalid lastfm_status.")
            updates.append("lastfm_status = ?")
            params.append(lastfm_status)
        if cache_updated is not None:
            updates.append("cache_updated = ?")
            params.append(1 if cache_updated else 0)
        if applied_at is not None:
            updates.append("applied_at = ?")
            params.append(applied_at)

        if not updates:
            return False

        params.append(int(request_id))
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE scrobble_audits SET {', '.join(updates)} WHERE request_id = ?",
                params,
            )
            conn.commit()
            return cur.rowcount > 0

    def get_audit_stats(self) -> Dict[str, Any]:
        """Aggregates accuracy and coverage statistics from scrobble_history and scrobble_audits."""
        with self._connect() as conn:
            total_history = int(conn.execute("SELECT COUNT(*) FROM scrobble_history").fetchone()[0])
            total_reviewed = int(conn.execute("SELECT COUNT(*) FROM scrobble_audits").fetchone()[0])
            excluded = int(
                conn.execute("SELECT COUNT(*) FROM scrobble_audits WHERE excluded = 1").fetchone()[0]
            )
            verified = int(
                conn.execute(
                    "SELECT COUNT(*) FROM scrobble_audits WHERE audit_status = 'verified' AND excluded = 0"
                ).fetchone()[0]
            )
            corrected = int(
                conn.execute(
                    "SELECT COUNT(*) FROM scrobble_audits WHERE audit_status = 'corrected' AND excluded = 0"
                ).fetchone()[0]
            )
            missing_from_db = int(
                conn.execute(
                    "SELECT COUNT(*) FROM scrobble_audits WHERE missing_from_db = 1 AND excluded = 0"
                ).fetchone()[0]
            )

            exclude_reason_rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(exclude_reason, ''), 'other') AS reason, COUNT(*) AS cnt
                FROM scrobble_audits
                WHERE excluded = 1
                GROUP BY reason
                """
            ).fetchall()
            exclude_reasons = {r["reason"]: int(r["cnt"]) for r in exclude_reason_rows}

            lastfm_rows = conn.execute(
                "SELECT lastfm_status, COUNT(*) AS cnt FROM scrobble_audits GROUP BY lastfm_status"
            ).fetchall()
            lastfm_breakdown = {r["lastfm_status"]: int(r["cnt"]) for r in lastfm_rows}

            def _group_breakdown(column: str) -> List[Dict[str, Any]]:
                rows = conn.execute(
                    f"""
                    SELECT
                        COALESCE(NULLIF(h.{column}, ''), '(unknown)') AS label,
                        COUNT(*) AS reviewed,
                        SUM(CASE WHEN a.excluded = 1 THEN 1 ELSE 0 END) AS excluded,
                        SUM(CASE WHEN a.audit_status = 'verified' AND a.excluded = 0 THEN 1 ELSE 0 END) AS verified,
                        SUM(CASE WHEN a.audit_status = 'corrected' AND a.excluded = 0 THEN 1 ELSE 0 END) AS corrected,
                        SUM(CASE WHEN a.missing_from_db = 1 AND a.excluded = 0 THEN 1 ELSE 0 END) AS missing_from_db
                    FROM scrobble_audits a
                    JOIN scrobble_history h ON h.request_id = a.request_id
                    GROUP BY label
                    ORDER BY reviewed DESC, label ASC
                    """
                ).fetchall()
                return [
                    {
                        "label": r["label"],
                        "reviewed": int(r["reviewed"]),
                        "excluded": int(r["excluded"]),
                        "evaluated": int(r["reviewed"]) - int(r["excluded"]),
                        "verified": int(r["verified"]),
                        "corrected": int(r["corrected"]),
                        "missing_from_db": int(r["missing_from_db"]),
                    }
                    for r in rows
                ]

            return {
                "total_history": total_history,
                "total_reviewed": total_reviewed,
                "total_evaluated": max(0, total_reviewed - excluded),
                "excluded": excluded,
                "exclude_reasons": exclude_reasons,
                "unreviewed": max(0, total_history - total_reviewed),
                "verified": verified,
                "corrected": corrected,
                "missing_from_db": missing_from_db,
                "lastfm_status": lastfm_breakdown,
                "by_match_source": _group_breakdown("match_source"),
                "by_code_version": _group_breakdown("code_version"),
                "by_catalogue_version": _group_breakdown("catalogue_version"),
            }

    # --- Search Methods ---

    def _get_unique_artists(self) -> List[str]:
        if self._unique_artists_cache is None:
            with self._connect() as conn:
                rows = conn.execute("SELECT artist_norm FROM artists").fetchall()
                if not rows:
                    rows = conn.execute("SELECT DISTINCT artist_norm FROM tracks").fetchall()
                self._unique_artists_cache = [r[0] for r in rows]
        return self._unique_artists_cache

    def get_split_artists(self) -> List[str]:
        """Returns cached canonical artist names where allow_split = 1."""
        if self._split_artists_cache is None:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT artist FROM artists WHERE allow_split = 1 ORDER BY artist"
                ).fetchall()
                self._split_artists_cache = [r[0] for r in rows]
        return self._split_artists_cache

    def get_all_artists(self) -> List[str]:
        """Returns cached canonical names for all artists in the local DB."""
        if self._all_artists_cache is None:
            with self._connect() as conn:
                rows = conn.execute("SELECT artist FROM artists ORDER BY artist").fetchall()
                if not rows:
                    rows = conn.execute("SELECT DISTINCT artist FROM tracks ORDER BY artist").fetchall()
                self._all_artists_cache = [r[0] for r in rows]
        return self._all_artists_cache

    def _ensure_fallback_cache(self) -> None:
        if self._fallback_rows_cache is not None:
            return
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT track, artist, album, track_norm, artist_norm,
                       track_clean, track_clean_norm, track_proc, combined_proc, scrobble_count
                FROM tracks
                """
            ).fetchall()
            records = [dict(r) for r in rows]
        self._fallback_rows_cache = records
        self._fallback_tracks_cache = [r["track_proc"] for r in records]
        self._fallback_combined_cache = [r["combined_proc"] for r in records]

    def search(
        self,
        track: str,
        artist: Optional[str] = None,
        min_similarity: float = 80.0,
        weight_similarity: float = 0.80,
        weight_popularity: float = 0.20,
    ) -> Optional[Dict[str, Any]]:
        """
        Searches the SQLite track catalogue using tiered filtering + RapidFuzz
        and log1p(scrobble_count) tiebreaking.
        """
        q_track_norm = normalize_text(track)
        if not q_track_norm:
            return None

        if artist:
            return self._search_split(
                q_track_raw=track,
                q_artist_norm=normalize_text(artist),
                min_similarity=min_similarity,
                weight_similarity=weight_similarity,
                weight_popularity=weight_popularity,
            )

        return self._search_unsplit(
            q_raw=track,
            min_similarity=min_similarity,
            weight_similarity=weight_similarity,
            weight_popularity=weight_popularity,
        )

    def _score_split_track(
        self,
        q_track_clean_norm: str,
        q_track_raw_norm: str,
        rec: Dict[str, Any],
    ) -> float:
        """
        Scores a track in split search while preserving word order.
        Compares the stripped, punctuation-normalized query against ``track_clean_norm``,
        and also checks the raw normalized title if the DB entry was stripped so explicit
        edition/feature queries still score cleanly.
        """
        t_sim = fuzz.ratio(q_track_clean_norm, rec["track_clean_norm"])
        if rec["track_clean"] != rec["track"]:
            raw_sim = fuzz.ratio(q_track_raw_norm, process_ordered(rec["track"]))
            if raw_sim > t_sim:
                t_sim = raw_sim
        return t_sim

    def _search_split(
        self,
        q_track_raw: str,
        q_artist_norm: str,
        min_similarity: float,
        weight_similarity: float,
        weight_popularity: float,
    ) -> Optional[Dict[str, Any]]:
        q_track_clean = strip_track_noise(q_track_raw)
        q_track_clean_norm = process_ordered(q_track_clean)
        q_track_raw_norm = process_ordered(q_track_raw)
        if not q_track_clean_norm:
            return None

        # Tier 1: Exact normalized artist lookup (<1 ms)
        with self._connect() as conn:
            exact_rows = conn.execute(
                """
                SELECT track, artist, album, track_norm, artist_norm,
                       track_clean, track_clean_norm, scrobble_count
                FROM tracks
                WHERE artist_norm = ?
                """,
                (q_artist_norm,),
            ).fetchall()

        if exact_rows:
            cands = []
            for r in exact_rows:
                rec = dict(r)
                t_sim = self._score_split_track(q_track_clean_norm, q_track_raw_norm, rec)
                sim = 0.4 * 100.0 + 0.6 * t_sim
                cands.append((rec, sim))
            match = _pick_best_candidate(cands, min_similarity, weight_similarity, weight_popularity)
            if match:
                return match

        # Tier 2: Fuzzy artist lookup across unique artists (~25 ms)
        unique_artists = self._get_unique_artists()
        if not unique_artists:
            return None

        top_artists = process.extract(
            q_artist_norm,
            unique_artists,
            scorer=fuzz.WRatio,
            limit=5,
            score_cutoff=75,
        )
        if not top_artists:
            return None

        art_scores = {art_key: float(score) for art_key, score, _ in top_artists}
        placeholders = ",".join("?" * len(art_scores))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT track, artist, album, track_norm, artist_norm,
                       track_clean, track_clean_norm, scrobble_count
                FROM tracks
                WHERE artist_norm IN ({placeholders})
                """,
                list(art_scores.keys()),
            ).fetchall()

        cands = []
        for r in rows:
            rec = dict(r)
            a_sim = art_scores.get(rec["artist_norm"], 0.0)
            t_sim = self._score_split_track(q_track_clean_norm, q_track_raw_norm, rec)
            sim = 0.4 * a_sim + 0.6 * t_sim
            cands.append((rec, sim))

        return _pick_best_candidate(cands, min_similarity, weight_similarity, weight_popularity)

    def _score_unsplit_record(
        self,
        q_proc: str,
        q_raw_proc: str,
        rec: Dict[str, Any],
    ) -> float:
        """
        Scores a track in unsplit search using pre-sorted token strings.
        """
        s1 = fuzz.ratio(q_proc, rec["track_proc"])
        s2 = fuzz.ratio(q_proc, rec["combined_proc"])
        best = max(s1, s2)
        if rec["track_clean"] != rec["track"]:
            r1 = fuzz.ratio(q_raw_proc, process_sorted(rec["track"]))
            r2 = fuzz.ratio(q_raw_proc, process_sorted(f"{rec['artist']} {rec['track']}"))
            best = max(best, r1, r2)
        return best

    def _search_unsplit(
        self,
        q_raw: str,
        min_similarity: float,
        weight_similarity: float,
        weight_popularity: float,
    ) -> Optional[Dict[str, Any]]:
        q_clean = strip_track_noise(q_raw)
        q_proc = process_sorted(q_clean)
        q_raw_proc = process_sorted(q_raw)
        if not q_proc:
            return None

        # Tier 1: SQLite FTS5 BM25 pre-filter over cleaned track titles + artist names
        tokens = [tok for tok in _FTS_TOKEN_RE.findall(q_clean) if len(tok) >= 2]
        if tokens:
            fts_query = " OR ".join(f'"{tok}"*' for tok in tokens[:12])
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT t.track, t.artist, t.album, t.track_norm, t.artist_norm,
                               t.track_clean, t.track_proc, t.combined_proc, t.scrobble_count
                        FROM tracks_fts f
                        JOIN tracks t ON t.id = f.rowid
                        WHERE tracks_fts MATCH ?
                        ORDER BY bm25(tracks_fts)
                        LIMIT 100
                        """,
                        (fts_query,),
                    ).fetchall()
            except sqlite3.OperationalError:
                rows = []

            if rows:
                cands = []
                for r in rows:
                    rec = dict(r)
                    sim = self._score_unsplit_record(q_proc, q_raw_proc, rec)
                    cands.append((rec, sim))
                match = _pick_best_candidate(cands, min_similarity, weight_similarity, weight_popularity)
                if match:
                    return match

        # Tier 2: Full-catalogue RapidFuzz C++ fallback on pre-sorted strings (no per-row preprocessing)
        self._ensure_fallback_cache()
        if not self._fallback_rows_cache:
            return None

        best_by_idx: Dict[int, float] = {}
        for _, score, idx in process.extract(
            q_proc,
            self._fallback_combined_cache,
            scorer=fuzz.ratio,
            processor=None,
            limit=25,
            score_cutoff=min_similarity,
        ):
            best_by_idx[idx] = max(best_by_idx.get(idx, 0.0), float(score))

        for _, score, idx in process.extract(
            q_proc,
            self._fallback_tracks_cache,
            scorer=fuzz.ratio,
            processor=None,
            limit=25,
            score_cutoff=min_similarity,
        ):
            best_by_idx[idx] = max(best_by_idx.get(idx, 0.0), float(score))

        if not best_by_idx:
            return None

        cands = [(self._fallback_rows_cache[idx], sc) for idx, sc in best_by_idx.items()]
        return _pick_best_candidate(cands, min_similarity, weight_similarity, weight_popularity)

    def suggest_candidates(
        self,
        query: str,
        limit: int = 3,
        min_similarity: float = 55.0,
    ) -> List[Dict[str, Any]]:
        """
        Returns up to ``limit`` closest track candidates from the local DB for
        interactive selection (e.g. backfill CLI).
        """
        q_clean = strip_track_noise(query)
        q_proc = process_sorted(q_clean)
        q_raw_proc = process_sorted(query)
        if not q_proc:
            return []

        scored: Dict[Tuple[str, str], Tuple[Dict[str, Any], float]] = {}

        tokens = [tok for tok in _FTS_TOKEN_RE.findall(q_clean) if len(tok) >= 2]
        if tokens:
            fts_query = " OR ".join(f'"{tok}"*' for tok in tokens[:12])
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT t.track, t.artist, t.album, t.track_norm, t.artist_norm,
                               t.track_clean, t.track_proc, t.combined_proc, t.scrobble_count
                        FROM tracks_fts f
                        JOIN tracks t ON t.id = f.rowid
                        WHERE tracks_fts MATCH ?
                        ORDER BY bm25(tracks_fts)
                        LIMIT 100
                        """,
                        (fts_query,),
                    ).fetchall()
            except sqlite3.OperationalError:
                rows = []

            for r in rows:
                rec = dict(r)
                sim = self._score_unsplit_record(q_proc, q_raw_proc, rec)
                if sim >= min_similarity:
                    key = (rec["track_norm"], rec["artist_norm"])
                    if key not in scored or sim > scored[key][1]:
                        scored[key] = (rec, sim)

        if len(scored) < limit:
            self._ensure_fallback_cache()
            if self._fallback_rows_cache:
                for _, sim, idx in process.extract(
                    q_proc,
                    self._fallback_combined_cache,
                    scorer=fuzz.ratio,
                    processor=None,
                    limit=limit * 3,
                    score_cutoff=min_similarity,
                ):
                    rec = self._fallback_rows_cache[idx]
                    key = (rec["track_norm"], rec["artist_norm"])
                    if key not in scored or sim > scored[key][1]:
                        scored[key] = (rec, float(sim))

        ranked = sorted(
            scored.values(),
            key=lambda item: (item[1], math.log1p(item[0].get("scrobble_count", 1))),
            reverse=True,
        )
        results = []
        for rec, sim in ranked[:limit]:
            entry: Dict[str, Any] = {
                "name": rec["track"],
                "artist": rec["artist"],
                "similarity": sim,
                "scrobble_count": rec.get("scrobble_count", 1),
            }
            if rec.get("album"):
                entry["album"] = rec["album"]
            results.append(entry)
        return results
