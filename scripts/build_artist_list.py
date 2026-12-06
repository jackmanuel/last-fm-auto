# scripts/build_artist_list.py
"""
Utility script to extract and compile a filtered list of artists from canonical
Last.fm CSV datasets (data/lastfmstats-*.csv) for query splitting.

Filtering rules:
1. Never reads canonical_scrobble_history.csv (only lastfmstats-*.csv).
2. Excludes rejected comma-containing artists (data/rejected_comma_artists.json).
3. Excludes very short artists (length <= 2) except explicit allowlist entries (e.g. 'Ka').
4. Excludes ambiguous/common-word artists that frequently collide with the trailing
   words of other artists' track titles in the dataset, while keeping heavily
   listened-to artists and allowlist overrides.
"""
import csv
import json
import re
from collections import Counter
from pathlib import Path

from last_fm_auto.local_db import EXCLUDED_CSV_NAMES, discover_source_csvs


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"

KNOWN_COMMA_ARTISTS_FILE = DATA_DIR / "known_comma_artists.json"
REJECTED_COMMA_ARTISTS_FILE = DATA_DIR / "rejected_comma_artists.json"
ARTIST_ALLOWLIST_FILE = DATA_DIR / "artist_allowlist.json"

DEFAULT_ALLOWED_ARTISTS = {"Ka"}
MIN_COLLISION_HITS = 15
MAX_COLLISION_SCROBBLES = 150


def load_json_list(file_path: Path, description: str, warn_missing: bool = True) -> set[str]:
    """Loads a JSON list, returning an empty set when the file is absent."""
    try:
        with open(file_path, "r", encoding="utf-8") as jsonfile:
            values = json.load(jsonfile)
    except FileNotFoundError:
        if warn_missing:
            print(f"{description} file not found at: {file_path}")
        return set()
    except json.JSONDecodeError as e:
        print(f"Warning: Could not parse {description} file at {file_path}. Error: {e}")
        return set()

    if not isinstance(values, list):
        print(f"Warning: {description} file must contain a JSON list: {file_path}")
        return set()

    return set(values)


def merge_artists_to_json(
    data_directory: Path | str,
    output_file_path: Path | str,
    min_collision_hits: int = MIN_COLLISION_HITS,
    max_collision_scrobbles: int = MAX_COLLISION_SCROBBLES,
):
    """
    Merges the 'Artist' column from canonical Last.fm CSVs into a filtered JSON
    artist list for query splitting.
    """
    data_dir = Path(data_directory)
    if not data_dir.is_dir():
        print(f"Error: The directory specified in DATA_DIR does not exist: {data_dir}")
        return

    csv_paths = discover_source_csvs(data_dir)
    if not csv_paths:
        print(f"Warning: No canonical source CSV files (lastfmstats-*.csv) found in {data_dir}.")
        return

    print(f"Reading {len(csv_paths)} canonical CSV file(s) from: {data_dir}")
    known_comma_artists = load_json_list(KNOWN_COMMA_ARTISTS_FILE, "Known comma artist")
    rejected_comma_artists = load_json_list(REJECTED_COMMA_ARTISTS_FILE, "Rejected comma artist")
    allowed_artists = {
        a.casefold()
        for a in (DEFAULT_ALLOWED_ARTISTS | load_json_list(ARTIST_ALLOWLIST_FILE, "Artist allowlist", warn_missing=False))
    }

    all_artists: set[str] = set()
    artists_ci: dict[str, str] = {}
    artist_scrobbles: Counter[str] = Counter()
    unique_tracks: set[tuple[str, str]] = set()

    for file_path in csv_paths:
        if file_path.name.casefold() in EXCLUDED_CSV_NAMES:
            continue
        print(f"  - {file_path.name}")
        try:
            with open(file_path, "r", encoding="utf-8-sig", errors="replace", newline="") as csvfile:
                reader = csv.DictReader(csvfile, delimiter=";")
                for row in reader:
                    artist = (row.get("Artist") or "").strip()
                    track = (row.get("Track") or "").strip()
                    if not artist:
                        continue
                    all_artists.add(artist)
                    a_low = artist.casefold()
                    artists_ci.setdefault(a_low, artist)
                    artist_scrobbles[a_low] += 1
                    if track:
                        unique_tracks.add((track.casefold(), a_low))
        except Exception as e:
            print(f"Warning: Could not process file {file_path.name}. Error: {e}")

    # Compute end-of-title collision counts against other artists' track titles
    trailing_hits: Counter[str] = Counter()
    for t_low, a_low in unique_tracks:
        words = re.findall(r"[a-z0-9]+", t_low)
        if len(words) >= 2:
            for k in (1, 2):
                if len(words) > k:
                    tail = " ".join(words[-k:])
                    if tail in artists_ci and tail != a_low:
                        trailing_hits[tail] += 1

    excluded_short: list[str] = []
    excluded_collision: list[tuple[str, int, int]] = []
    excluded_comma: list[str] = []
    kept_artists: list[str] = []

    for artist in sorted(all_artists):
        a_low = artist.casefold()
        if artist in rejected_comma_artists:
            excluded_comma.append(artist)
            continue

        if a_low not in allowed_artists:
            if len(artist) <= 2:
                excluded_short.append(artist)
                continue

            hits = trailing_hits.get(a_low, 0)
            scrobbles = artist_scrobbles.get(a_low, 0)
            if hits >= min_collision_hits and scrobbles < max_collision_scrobbles:
                excluded_collision.append((artist, hits, scrobbles))
                continue

        kept_artists.append(artist)

    comma_artists = {artist for artist in all_artists if "," in artist}
    undecided_comma_artists = sorted(
        artist for artist in comma_artists
        if artist not in known_comma_artists and artist not in rejected_comma_artists
    )

    try:
        with open(output_file_path, "w", encoding="utf-8") as jsonfile:
            json.dump(kept_artists, jsonfile, indent=2, ensure_ascii=False)
        print(f"\nSuccessfully merged {len(kept_artists):,} unique artists into {output_file_path}.")
        print(f"  Removed {len(excluded_comma):,} rejected comma-containing artists.")
        print(f"  Removed {len(excluded_short):,} short artists (len <= 2; kept allowlisted: {sorted(DEFAULT_ALLOWED_ARTISTS)}).")
        print(f"  Removed {len(excluded_collision):,} end-of-title collision artists (hits >= {min_collision_hits}, scrobbles < {max_collision_scrobbles}):")
        for art, hits, scr in sorted(excluded_collision, key=lambda x: -x[1])[:40]:
            print(f"    - {art:<20} (end-of-title hits: {hits:>3}, scrobbles: {scr:>3})")
        if len(excluded_collision) > 40:
            print(f"    ... and {len(excluded_collision) - 40} more")
        if undecided_comma_artists:
            print(f"  Kept {len(undecided_comma_artists):,} undecided comma-containing artists (run scripts.curate_comma_artists if desired).")
    except Exception as e:
        print(f"Error: Could not write to output file {output_file_path}. {e}")


if __name__ == "__main__":
    output_json_path = DATA_DIR / "artists.json"
    merge_artists_to_json(DATA_DIR, output_json_path)
