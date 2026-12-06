# scripts/build_local_db.py
"""
Builds the SQLite local track database (data/local_tracks.db) from canonical
Last.fm export CSVs (data/lastfmstats-*.csv), preserving any existing query_cache
entries (including manual overrides).
"""
import argparse
import time
from pathlib import Path

from last_fm_auto import config
from last_fm_auto.local_db import LocalTrackDB, discover_source_csvs


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Build the SQLite local track database from canonical Last.fm CSVs. "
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
    args = parser.parse_args()

    csv_paths = [Path(p) for p in args.csv_files] if args.csv_files else discover_source_csvs(config.DATA_DIR)
    if not csv_paths:
        print(f"No source CSV files found in '{config.DATA_DIR}'. Exiting.")
        return

    print(f"Building SQLite track DB at '{args.db}' from {len(csv_paths)} CSV file(s):")
    for p in csv_paths:
        print(f"  - {p.name}")

    t0 = time.perf_counter()
    db = LocalTrackDB(args.db)
    existing_cache = db.cache_count()
    stats = db.build_from_csvs(csv_paths)
    elapsed = time.perf_counter() - t0

    size_mb = Path(args.db).stat().st_size / (1024 * 1024)
    print(f"\nDone in {elapsed:.2f}s ({size_mb:.2f} MB):")
    print(f"  Rows processed:       {stats['total_rows']:,}")
    print(f"  Unique tracks:        {stats['unique_tracks']:,}")
    print(f"  Unique artists:       {stats['unique_artists']:,}")
    print(f"  Preserved cache rows: {existing_cache:,}")


if __name__ == "__main__":
    main()
