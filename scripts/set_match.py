# scripts/set_match.py
"""
CLI tool to view, manually map, reject, or delete query_cache entries in the
local SQLite database. Manual entries (is_manual=1) are never overwritten by
automatic pipeline matches.
"""
import argparse
import sys

from last_fm_auto import config
from last_fm_auto.local_db import LocalTrackDB, normalize_cache_key


def main():
    parser = argparse.ArgumentParser(
        description="Manage persistent query -> track overrides in local_tracks.db."
    )
    parser.add_argument(
        "--db",
        default=str(config.LOCAL_DB_FILE),
        help=f"Path to SQLite local track DB (default: {config.LOCAL_DB_FILE}).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # set
    p_set = sub.add_parser("set", help="Map a query (or YouTube URL) to a track, or mark as --no-match.")
    p_set.add_argument("--query", required=True, help="Raw query string or YouTube URL.")
    p_set.add_argument("--artist", help="Canonical artist name.")
    p_set.add_argument("--track", help="Canonical track name.")
    p_set.add_argument("--album", default="", help="Optional canonical album name.")
    p_set.add_argument(
        "--no-match",
        action="store_true",
        help="Explicitly cache this query as a non-match (do not scrobble).",
    )
    p_set.add_argument(
        "--add-track",
        action="store_true",
        help="Also insert/update the track in the local tracks catalog.",
    )

    # get
    p_get = sub.add_parser("get", help="Look up a cached query.")
    p_get.add_argument("--query", required=True, help="Raw query string or YouTube URL.")

    # delete
    p_del = sub.add_parser("delete", help="Delete a cached query entry.")
    p_del.add_argument("--query", required=True, help="Raw query string or YouTube URL.")

    # list
    p_list = sub.add_parser("list", help="List cached query entries.")
    p_list.add_argument("--manual-only", action="store_true", help="Show only manual overrides.")
    p_list.add_argument("--limit", type=int, default=50, help="Maximum rows to show (default: 50).")

    args = parser.parse_args()
    db = LocalTrackDB(args.db)

    if args.command == "set":
        if args.no_match:
            db.upsert_cached_match(
                query=args.query,
                track=None,
                artist=None,
                album="",
                source="no_match",
                is_manual=True,
                overwrite_manual=True,
            )
            print(f"Mapped '{args.query}' (key='{normalize_cache_key(args.query)}') -> NO MATCH (manual)")
            return

        if not args.artist or not args.track:
            print("Error: --artist and --track are required unless --no-match is set.", file=sys.stderr)
            sys.exit(1)

        db.upsert_cached_match(
            query=args.query,
            track=args.track,
            artist=args.artist,
            album=args.album,
            source="manual",
            is_manual=True,
            overwrite_manual=True,
        )
        if args.add_track:
            db.add_track(track=args.track, artist=args.artist, album=args.album)

        album_suffix = f" [{args.album}]" if args.album else ""
        print(
            f"Mapped '{args.query}' (key='{normalize_cache_key(args.query)}') "
            f"-> {args.artist} - {args.track}{album_suffix} (manual)"
        )

    elif args.command == "get":
        hit, match = db.get_cached_match(args.query)
        key = normalize_cache_key(args.query)
        if not hit:
            print(f"No cache entry found for '{args.query}' (key='{key}').")
        elif match is None:
            print(f"Cached NO MATCH for '{args.query}' (key='{key}').")
        else:
            alb = f" [{match['album']}]" if match.get("album") else ""
            tag = "manual" if match.get("is_manual") else "auto"
            print(f"Cache hit ({tag}) for '{key}': {match['artist']} - {match['name']}{alb}")

    elif args.command == "delete":
        deleted = db.delete_cached_match(args.query)
        key = normalize_cache_key(args.query)
        if deleted:
            print(f"Deleted cache entry for '{args.query}' (key='{key}').")
        else:
            print(f"No cache entry found for '{args.query}' (key='{key}').")

    elif args.command == "list":
        rows = db.list_cached_matches(manual_only=args.manual_only, limit=args.limit)
        if not rows:
            print("No cached queries found.")
            return
        for row in rows:
            tag = "MANUAL" if row["is_manual"] else row["source"].upper()
            if row["source"] == "no_match" or not row["track"]:
                target = "<NO MATCH>"
            else:
                alb = f" [{row['album']}]" if row["album"] else ""
                target = f"{row['artist']} - {row['track']}{alb}"
            print(f"[{tag:<6}] {row['cache_key']} -> {target}")


if __name__ == "__main__":
    main()
