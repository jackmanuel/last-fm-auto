# scripts/add_local_track.py
"""
Utility script to manually add a new track to the local SQLite tracks database.
"""
import argparse

from last_fm_auto import config
from last_fm_auto.local_db import LocalTrackDB


def add_local_track(track_name: str, artist_name: str, album_name: str = "", scrobble_count: int = 1, db_path=None):
    """Adds or updates a track in the local SQLite database."""
    db = LocalTrackDB(db_path or config.LOCAL_DB_FILE)
    inserted = db.add_track(
        track=track_name,
        artist=artist_name,
        album=album_name,
        scrobble_count=scrobble_count,
    )
    album_suffix = f" [{album_name}]" if album_name else ""
    if inserted:
        print(f"Successfully added '{track_name}' by '{artist_name}'{album_suffix} to local DB.")
    else:
        print(f"Updated existing track '{track_name}' by '{artist_name}'{album_suffix} in local DB.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Add a new track to the local SQLite tracks database.")
    parser.add_argument("--track", required=True, help="The name of the track.")
    parser.add_argument("--artist", required=True, help="The name of the artist.")
    parser.add_argument("--album", default="", help="Optional album name.")
    parser.add_argument("--scrobble-count", type=int, default=1, help="Optional scrobble count weight (default: 1).")
    parser.add_argument("--db", default=str(config.LOCAL_DB_FILE), help="Path to local SQLite DB.")

    args = parser.parse_args()
    add_local_track(args.track, args.artist, args.album, args.scrobble_count, args.db)
