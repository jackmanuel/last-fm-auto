# last_fm_auto/main.py
"""
Main application entry point for the Last.fm Auto Scrobbler.
Handles command-line arguments, the main processing loop, and database interactions.
"""
import sqlite3
import subprocess
import time
import sys
import argparse
from datetime import datetime, timezone
from typing import List, Dict, Any
from . import config
from . import pipeline
from . import lastfm_client
from . import preprocessing
from .local_db import LocalTrackDB, normalize_cache_key
from .logger import log

_CODE_VERSION: str | None = None


def get_code_version() -> str:
    """Returns the short git commit SHA (with '-dirty' if modified), cached per process."""
    global _CODE_VERSION
    if _CODE_VERSION is not None:
        return _CODE_VERSION
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(config.PROJECT_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if sha:
            dirty = subprocess.check_output(
                ["git", "status", "--porcelain"],
                cwd=str(config.PROJECT_ROOT),
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
            _CODE_VERSION = f"{sha}-dirty" if dirty else sha
            return _CODE_VERSION
    except Exception:
        pass
    _CODE_VERSION = "0.1.0"
    return _CODE_VERSION

# Load local SQLite track DB if present; otherwise fall back to legacy JSON list
LOCAL_DB: LocalTrackDB | None = LocalTrackDB(config.LOCAL_DB_FILE) if config.LOCAL_DB_FILE.exists() else None
if LOCAL_DB is None:
    searchable_tracks_data = preprocessing._load_json_list(config.LOCAL_TRACKS_FILE, "Searchable Tracks")
    SEARCHABLE_TRACKS: List[Dict[Any, Any]] = searchable_tracks_data if isinstance(searchable_tracks_data, list) else []
else:
    SEARCHABLE_TRACKS = []

# --- Database Interaction ---

def _guild_filter(guild_id: str | None) -> tuple[str, tuple[str | None, ...]]:
    """Allow unfiltered reads only when standalone mode is explicitly selected."""
    if config.SCROBBLE_MODE == 'standalone' and not guild_id:
        return "", ()
    return " AND guild_id = ?", (guild_id,)


def get_new_songs(guild_id: str | None) -> list:
    """Fetches completed songs pending scrobbling within the configured scope."""
    guild_filter, params = _guild_filter(guild_id)
    try:
        conn = sqlite3.connect(config.DB_FILE, timeout=config.DB_TIMEOUT)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM play_history WHERE play_status = 'completed' AND scrobble_status = 'new'"
            f"{guild_filter} ORDER BY play_start_timestamp DESC",
            params,
        )
        songs = cursor.fetchall()
        conn.close()
        return songs
    except sqlite3.Error as e:
        log.error(f"Database error fetching new songs: {e}")
        return []

def update_song_scrobble_status(request_id: str, scrobble_status: str):
    """Updates the scrobble_status of a song in the database."""
    try:
        conn = sqlite3.connect(config.DB_FILE, timeout=config.DB_TIMEOUT)
        cursor = conn.cursor()
        cursor.execute("UPDATE play_history SET scrobble_status = ? WHERE request_id = ?", (scrobble_status, request_id))
        conn.commit()
        conn.close()
        log.info(f"Updated song {request_id} to scrobble_status '{scrobble_status}'.")
    except sqlite3.Error as e:
        log.error(f"Database error updating song scrobble_status for {request_id}: {e}")

def get_youtube_channel(song: sqlite3.Row) -> str | None:
    """Returns the YouTube channel name stored by python-music-bot."""
    return str(song['channel_name']) if song['channel_name'] else None

def get_resolved_url(song: sqlite3.Row) -> str | None:
    """Returns the resolved URL stored by python-music-bot, if present."""
    if 'resolved_url' not in song.keys():
        return None
    return str(song['resolved_url']) if song['resolved_url'] else None

def get_playing_song(guild_id: str | None) -> sqlite3.Row | None:
    """Fetches the most recent playing song within the configured scope."""
    guild_filter, params = _guild_filter(guild_id)
    try:
        conn = sqlite3.connect(config.DB_FILE, timeout=config.DB_TIMEOUT)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM play_history WHERE play_status = 'playing'"
            f"{guild_filter} ORDER BY play_start_timestamp DESC LIMIT 1",
            params,
        )
        song = cursor.fetchone()

        conn.close()
        return song
    except sqlite3.Error as e:
        log.error(f"Database error fetching playing song: {e}")
        return None

def process_now_playing(pipeline_inst: pipeline.TrackPipeline, last_fm_now_playing_track: dict, processed_tracks_cache: dict) -> dict:
    """
    Checks the currently playing song, updates Last.fm 'Now Playing' status,
    and caches the processed track details.
    Returns the updated now playing track.
    """
    playing_song = get_playing_song(config.GUILD_ID)
    if not playing_song:
        return last_fm_now_playing_track

    if last_fm_now_playing_track and last_fm_now_playing_track.get('request_id') == playing_song['request_id']:
        return last_fm_now_playing_track

    request_id = playing_song['request_id']
    log.info(f"--- New song detected, processing: {request_id} ---")
    resolved_url = get_resolved_url(playing_song)
    best_track = pipeline_inst.execute(
        playing_song['query'],
        playing_song['resolved_title'],
        youtube_channel=get_youtube_channel(playing_song),
        resolved_url=resolved_url,
    )

    fallback_cache_query = (resolved_url or "").strip() or (playing_song['query'] or "") or (playing_song['resolved_title'] or "")
    processed_tracks_cache[request_id] = {
        "match": best_track,
        "match_source": getattr(pipeline_inst, "last_match_source", "no_match" if not best_track else "local"),
        "cache_key": getattr(pipeline_inst, "last_cache_key", "") or (normalize_cache_key(fallback_cache_query) if fallback_cache_query else ""),
    }
    log.info(f"Cached processed info for request_id: {request_id}")

    updated_track_info = {
        'request_id': request_id,
        'name': best_track.get('name') if best_track else None,
        'artist': best_track.get('artist') if best_track else None,
        'album': best_track.get('album') if best_track else None
    }

    if best_track:
        lastfm_client.update_now_playing(
            updated_track_info['artist'],
            updated_track_info['name'],
            updated_track_info.get('album')
        )
        log.info(f"Updated 'Now Playing' to: {updated_track_info['name']}")
    else:
        log.warning("No suitable track found for 'Now Playing'. Caching failure.")
    
    return updated_track_info

def process_new_songs(pipeline_inst: pipeline.TrackPipeline, processed_tracks_cache: dict):
    """
    Fetches new songs, processes them, and scrobbles them.
    Uses a cache of processed tracks to avoid redundant pipeline calls.
    """
    new_songs = get_new_songs(config.GUILD_ID)
    if not new_songs:
        return 0

    log.info(f"Found {len(new_songs)} new song(s) to process.")

    candidate_db = getattr(pipeline_inst, "local_db", None)
    history_db = candidate_db if isinstance(candidate_db, LocalTrackDB) else None
    code_version = get_code_version()

    for song in new_songs:
        request_id = song['request_id']
        log.info(f"--- Processing Song ID: {request_id} ---")
        
        track_name, artist_name, album_name = None, None, None
        youtube_channel = get_youtube_channel(song)
        resolved_url = get_resolved_url(song)
        fallback_cache_query = (resolved_url or "").strip() or (song['query'] or "") or (song['resolved_title'] or "")
        cache_key = normalize_cache_key(fallback_cache_query) if fallback_cache_query else ""
        match_source = "no_match"

        start_ts_utc = datetime.fromisoformat(song['play_start_timestamp']).replace(tzinfo=timezone.utc)
        calculated_ts = int(start_ts_utc.timestamp()) + song['duration']
        current_ts = int(datetime.now(timezone.utc).timestamp())
        scrobble_ts = min(calculated_ts, current_ts)

        if request_id in processed_tracks_cache:
            log.info(f"Using cached info for scrobbling request_id: {request_id}")
            cached_entry = processed_tracks_cache.pop(request_id)
            if isinstance(cached_entry, dict) and "match" in cached_entry:
                cached_info = cached_entry["match"]
                match_source = cached_entry.get("match_source") or ("no_match" if cached_info is None else "local")
                cache_key = cached_entry.get("cache_key") or cache_key
            else:
                cached_info = cached_entry
                match_source = "no_match" if cached_info is None else "local"

            if cached_info is None:
                log.warning("Cached result was a failure. Marking as failed.")
                update_song_scrobble_status(request_id, 'failed')
                if history_db is not None:
                    history_db.record_scrobble_history(
                        request_id=request_id,
                        query=song['query'],
                        resolved_title=song['resolved_title'],
                        channel_name=youtube_channel,
                        resolved_url=resolved_url,
                        cache_key=cache_key,
                        track=None,
                        artist=None,
                        album="",
                        match_source=match_source,
                        scrobble_status='failed',
                        scrobble_ts=scrobble_ts,
                        code_version=code_version,
                        api_enabled=config.LAST_FM_API_PREMIUM,
                    )
                continue

            track_name = cached_info.get('name')
            artist_name = cached_info.get('artist')
            album_name = cached_info.get('album')
        else:
            log.info(f"No cache hit. Query: {song['query']}, Resolved Title: {song['resolved_title']}")
            best_track = pipeline_inst.execute(
                song['query'],
                song['resolved_title'],
                youtube_channel=youtube_channel,
                resolved_url=resolved_url,
            )
            match_source = getattr(pipeline_inst, "last_match_source", "no_match" if not best_track else "local")
            cache_key = getattr(pipeline_inst, "last_cache_key", "") or cache_key
            if best_track:
                track_name = best_track.get('name')
                artist_name = best_track.get('artist')
                album_name = best_track.get('album')

        if track_name and artist_name:
            scrobble_result = lastfm_client.scrobble_track(track_name, artist_name, scrobble_ts, album_name)
            final_status = 'scrobbled' if scrobble_result else 'failed'
            update_song_scrobble_status(request_id, final_status)
        else:
            log.warning("No suitable track found to scrobble.")
            final_status = 'failed'
            update_song_scrobble_status(request_id, final_status)

        if history_db is not None:
            history_db.record_scrobble_history(
                request_id=request_id,
                query=song['query'],
                resolved_title=song['resolved_title'],
                channel_name=youtube_channel,
                resolved_url=resolved_url,
                cache_key=cache_key,
                track=track_name,
                artist=artist_name,
                album=album_name or "",
                match_source=match_source,
                scrobble_status=final_status,
                scrobble_ts=scrobble_ts,
                code_version=code_version,
                api_enabled=config.LAST_FM_API_PREMIUM,
            )
            
    return len(new_songs)

def main():
    parser = argparse.ArgumentParser(description="Last.fm Auto Scrobbler")
    parser.add_argument('--run-once', action='store_true', help='Run the scrobbler once and exit.')
    parser.add_argument('--authenticate', action='store_true', help='Authenticate with Last.fm.')
    args = parser.parse_args()

    if args.authenticate:
        lastfm_client.authenticate()
        sys.exit(0)
    
    try:
        config.validate_config(require_session_key=True)
    except ValueError as e:
        log.error(str(e))
        sys.exit(1)

    log.info("Last.fm API premium mode (LAST_FM_API_PREMIUM) is %s.", config.LAST_FM_API_PREMIUM)

    pipeline_inst = pipeline.TrackPipeline.from_default_config(
        searchable_tracks=SEARCHABLE_TRACKS,
        local_db=LOCAL_DB,
    )

    if args.run_once:
        if not process_new_songs(pipeline_inst, {}):
            log.info("No new songs to process.")
        sys.exit(0)

    log.info("Scrobbler starting in continuous mode... Press Ctrl+C to stop.")
    log.debug(f"Scrobble mode: {config.SCROBBLE_MODE}")
    log.debug(f"Guild ID: {config.GUILD_ID}")
    wait_seconds = 5
    last_fm_now_playing_track: Dict[Any, Any] | None = None
    processed_tracks_cache = {}

    try:
        while True:
            last_fm_now_playing_track = process_now_playing(
                pipeline_inst, last_fm_now_playing_track or {}, processed_tracks_cache
            )

            process_new_songs(pipeline_inst, processed_tracks_cache)
            
            log.debug(f"Waiting for {wait_seconds} seconds before next check.")
            time.sleep(wait_seconds)

    except KeyboardInterrupt:
        log.info("Scrobbler stopped by user.")
        sys.exit(0)

if __name__ == '__main__':
    main()
