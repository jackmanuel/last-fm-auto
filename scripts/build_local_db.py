# scripts/build_local_db.py
"""
Builds the SQLite local track & unified artist database (data/local_tracks.db)
from canonical Last.fm export CSVs (data/lastfmstats-*.csv), preserving any
existing query_cache entries (including manual overrides).
"""
import argparse
import json
import time
from pathlib import Path

from last_fm_auto import config
from last_fm_auto.local_db import LocalTrackDB, discover_source_csvs

DEFAULT_ALLOWED_ARTISTS = {"Ka"}
SOURCES_CONFIG_FILE = config.DATA_DIR / "local_tracks_sources.json"
REJECTED_COMMA_ARTISTS_FILE = config.DATA_DIR / "rejected_comma_artists.json"
ARTIST_ALLOWLIST_FILE = config.DATA_DIR / "artist_allowlist.json"


def _load_json_list(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [str(x) for x in data] if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError) as e:
        print(f"Warning: Could not read {path}: {e}")
        return []


def _load_high_priority_sources(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("high_priority_sources"), list):
            return [str(x) for x in data["high_priority_sources"]]
    except (OSError, json.JSONDecodeError) as e:
        print(f"Warning: Could not read {path}: {e}")
    return []


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Build the SQLite local track & artist database from canonical Last.fm CSVs. "
            "Preserves existing query_cache entries."
        )
    )
    parser.add_argument(
        "csv_files",
        nargs="*",
        help="Optional CSV paths. If omitted, discovers data/lastfmstats-*.csv (excluding canonical_scrobble_history.csv).",
    )
    parser.add_argument(
        "--db",
        default=str(config.LOCAL_DB_FILE),
        help=f"Output SQLite database path (default: {config.LOCAL_DB_FILE}).",
    )
    parser.add_argument(
        "--sources-config",
        default=str(SOURCES_CONFIG_FILE),
        help=f"Optional JSON file listing high_priority_sources (default: {SOURCES_CONFIG_FILE}).",
    )
    parser.add_argument(
        "--min-hp-artist-scrobbles",
        type=int,
        default=2,
        help="Min scrobbles for high-priority artists to allow query splitting (default: 2).",
    )
    parser.add_argument(
        "--min-lp-artist-scrobbles",
        type=int,
        default=5,
        help="Min scrobbles for low-priority artists to allow query splitting (default: 5).",
    )
    parser.add_argument(
        "--min-hp-track-scrobbles",
        type=int,
        default=1,
        help="Min scrobbles to keep a track by a high-priority artist (default: 1).",
    )
    parser.add_argument(
        "--min-lp-track-scrobbles",
        type=int,
        default=2,
        help="Min scrobbles to keep a track by a low-priority artist (default: 2).",
    )
    args = parser.parse_args()

    csv_paths = [Path(p) for p in args.csv_files] if args.csv_files else discover_source_csvs(config.DATA_DIR)
    if not csv_paths:
        print(f"No source CSV files found in '{config.DATA_DIR}'. Exiting.")
        return

    high_priority_sources = _load_high_priority_sources(Path(args.sources_config))
    hp_tokens = [s.strip().casefold() for s in high_priority_sources if s.strip()]
    rejected_comma = _load_json_list(REJECTED_COMMA_ARTISTS_FILE)
    allowed_artists = DEFAULT_ALLOWED_ARTISTS | set(_load_json_list(ARTIST_ALLOWLIST_FILE))

    print(f"Building SQLite track & artist DB at '{args.db}' from {len(csv_paths)} CSV file(s):")
    for p in csv_paths:
        tag = "HIGH" if any(tok in p.stem.casefold() for tok in hp_tokens) else "LOW "
        print(f"  - [{tag}] {p.name}")

    t0 = time.perf_counter()
    db = LocalTrackDB(args.db)
    existing_cache = db.cache_count()
    stats = db.build_from_csvs(
        csv_paths,
        high_priority_sources=high_priority_sources,
        min_track_scrobbles_high_priority=args.min_hp_track_scrobbles,
        min_track_scrobbles_low_priority=args.min_lp_track_scrobbles,
        min_artist_scrobbles_high_priority=args.min_hp_artist_scrobbles,
        min_artist_scrobbles_low_priority=args.min_lp_artist_scrobbles,
        rejected_comma_artists=rejected_comma,
        allowed_artists=allowed_artists,
    )
    elapsed = time.perf_counter() - t0

    size_mb = Path(args.db).stat().st_size / (1024 * 1024)
    print(f"\nDone in {elapsed:.2f}s ({size_mb:.2f} MB):")
    print(f"  Rows processed:       {stats['total_rows']:,}")
    print(f"  Unique tracks kept:   {stats['unique_tracks']:,} (dropped {stats['tracks_dropped']:,} low-play tracks)")
    print(f"  Manual tracks kept:   {stats['manual_tracks_preserved']:,}")
    print(f"  Unique artists in DB: {stats['unique_artists']:,}")
    print(f"  Split-enabled artists:{stats['split_artists']:,}")
    print(f"  Preserved cache rows: {existing_cache:,}")
    print(f"  Catalogue version:    {stats['catalogue_version']}")


if __name__ == "__main__":
    main()
