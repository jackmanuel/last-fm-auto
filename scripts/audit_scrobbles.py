# scripts/audit_scrobbles.py
"""
Two-step CLI tool for auditing immutable scrobble_history entries and applying
corrections to query_cache and Last.fm.

Workflow:
  1. `review`       - Interactively verify or correct unreviewed scrobbles (local only).
  2. `review-cache` - Audit existing query_cache entries with context from music_log.db.
  3. `pending`      - Inspect queued cache updates, Last.fm submissions, and browser deletions.
  4. `edit <id>`    - Modify or remove an audit entry before (or after) applying.
  5. `apply`        - Confirm and write query_cache overrides + submit eligible Last.fm scrobbles.
  6. `mark-deleted` - Mark bad scrobbles as applied after deleting them in the Last.fm web UI.
  7. `stats`        - Display accuracy and catalogue-coverage metrics.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from last_fm_auto import config, lastfm_client
from last_fm_auto.local_db import LocalTrackDB

LASTFM_MAX_AGE_SECONDS = 14 * 24 * 60 * 60
EXCLUDE_REASON_CHOICES = {
    "1": "yt_mismatch",
    "2": "bad_query",
    "3": "other",
}


def prompt_exclude_reason(
    input_fn: Callable[[str], str] = input,
) -> str:
    """Prompts for an exclusion reason via quick picker or custom label."""
    raw = input_fn(
        "  Exclude reason ([1] yt_mismatch / [2] bad_query / [3] other, or custom): "
    ).strip()
    if not raw:
        return "other"
    return EXCLUDE_REASON_CHOICES.get(raw.lower(), raw)


def is_scrobble_too_old(scrobble_ts: Optional[int], now_ts: Optional[int] = None) -> bool:
    """Returns True if ``scrobble_ts`` is missing or older than Last.fm's 14-day window."""
    if scrobble_ts is None:
        return True
    current = int(datetime.now(timezone.utc).timestamp()) if now_ts is None else int(now_ts)
    return (current - int(scrobble_ts)) > LASTFM_MAX_AGE_SECONDS


def format_lastfm_time(
    dt: datetime,
    now_ts: Optional[int] = None,
) -> str:
    """
    Formats a timezone-aware datetime to match Last.fm's scrobble history display:
      - < 60 seconds:      ``just now``
      - 1–59 minutes:      ``1 minute ago`` / ``N minutes ago``
      - 1–23 hours:        ``1 hour ago`` / ``N hours ago``
      - >= 24 hours:       ``18 Dec 2:45pm`` (in the datetime's timezone)
    """
    current = int(datetime.now(timezone.utc).timestamp()) if now_ts is None else int(now_ts)
    age_seconds = max(0, current - int(dt.timestamp()))

    if age_seconds < 60:
        return "just now"
    if age_seconds < 3600:
        minutes = age_seconds // 60
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes} {unit} ago"
    if age_seconds < 86400:
        hours = age_seconds // 3600
        unit = "hour" if hours == 1 else "hours"
        return f"{hours} {unit} ago"

    hour_12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    return f"{dt.day} {dt.strftime('%b')} {hour_12}:{dt.minute:02d}{ampm}"


def format_timestamp(
    scrobble_ts: Optional[int],
    now_ts: Optional[int] = None,
    tz: Optional[tzinfo] = None,
) -> str:
    """Formats a unix timestamp in system local time with Last.fm-style display."""
    if scrobble_ts is None:
        return "(unknown timestamp)"
    if tz is not None:
        local_dt = datetime.fromtimestamp(int(scrobble_ts), tz=tz)
    else:
        local_dt = datetime.fromtimestamp(int(scrobble_ts)).astimezone()
    current = int(datetime.now(timezone.utc).timestamp()) if now_ts is None else int(now_ts)
    tz_label = local_dt.tzname() or local_dt.strftime("%z")
    lastfm_label = format_lastfm_time(local_dt, now_ts=current)
    old_tag = " [>14d - TOO OLD FOR LAST.FM]" if is_scrobble_too_old(scrobble_ts, current) else ""
    return f"{local_dt.strftime('%Y-%m-%d %H:%M:%S')} {tz_label} ({lastfm_label}){old_tag}"


def fetch_music_log_context(
    music_log_path: Optional[str | Path],
    request_ids: List[int],
) -> Dict[int, Dict[str, Any]]:
    """
    Optionally reads ``play_status`` and ``user_name`` from ``music_log.db`` for
    the given ``request_ids``. Returns an empty dict if the DB is unavailable.
    """
    if not music_log_path or not request_ids:
        return {}
    path = Path(music_log_path)
    if not path.is_file():
        return {}

    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(play_history)").fetchall()}
        select_cols = ["request_id"]
        for optional_col in ("play_status", "user_name", "play_start_timestamp"):
            if optional_col in cols:
                select_cols.append(optional_col)
        placeholders = ",".join("?" * len(request_ids))
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM play_history WHERE request_id IN ({placeholders})",
            request_ids,
        ).fetchall()
        conn.close()
        return {int(r["request_id"]): dict(r) for r in rows}
    except sqlite3.Error:
        return {}


def fetch_music_log_plays_for_cache_key(
    music_log_path: Optional[str | Path],
    cache_key: str,
    raw_query: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """
    Looks up recent matching rows in ``music_log.db`` (``play_history``) for a
    ``query_cache`` entry by YouTube video ID or query text.
    """
    if not music_log_path or not cache_key:
        return []
    path = Path(music_log_path)
    if not path.is_file():
        return []

    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(play_history)").fetchall()}
        select_cols = ["request_id", "query", "resolved_title"]
        for opt in ("channel_name", "resolved_url", "play_status", "scrobble_status", "play_start_timestamp", "user_name"):
            if opt in cols:
                select_cols.append(opt)
        col_sql = ", ".join(select_cols)

        if cache_key.startswith("yt:"):
            vid = cache_key[3:]
            like_pat = f"%{vid}%"
            if "resolved_url" in cols:
                rows = conn.execute(
                    f"""
                    SELECT {col_sql} FROM play_history
                    WHERE resolved_url LIKE ? OR query LIKE ?
                    ORDER BY request_id DESC LIMIT ?
                    """,
                    (like_pat, like_pat, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {col_sql} FROM play_history
                    WHERE query LIKE ?
                    ORDER BY request_id DESC LIMIT ?
                    """,
                    (like_pat, int(limit)),
                ).fetchall()
        else:
            q_val = (raw_query or cache_key).strip().casefold()
            rows = conn.execute(
                f"""
                SELECT {col_sql} FROM play_history
                WHERE LOWER(TRIM(query)) = ? OR LOWER(TRIM(resolved_title)) = ?
                ORDER BY request_id DESC LIMIT ?
                """,
                (q_val, q_val, int(limit)),
            ).fetchall()

        conn.close()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def resolve_cache_query(row: Dict[str, Any]) -> str:
    """Returns the raw query string to pass to ``LocalTrackDB.upsert_cached_match``."""
    for field in ("resolved_url", "cache_key", "query", "resolved_title"):
        val = (row.get(field) or "").strip()
        if val:
            return val
    return ""


def prompt_correction_track(
    db: LocalTrackDB,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> Tuple[Optional[str], Optional[str], str, bool]:
    """
    Prompts the user for a corrected ``(artist, track, album)`` (or blank for
    "should not have scrobbled").

    If the entered track does not exist in ``local_tracks.db``, displays a
    warning with fuzzy suggestions from the catalogue and requires explicit
    confirmation before recording ``missing_from_db=True``.

    Returns ``(artist, track, album, missing_from_db)``.
    """
    while True:
        artist = input_fn("  Expected artist (leave blank for NO SCROBBLE): ").strip()
        if not artist:
            confirm_none = input_fn("  Confirm NO SCROBBLE (non-music / reject)? [y/N]: ").strip().lower()
            if confirm_none in ("y", "yes"):
                return None, None, "", False
            continue

        track = input_fn("  Expected track: ").strip()
        if not track:
            output_fn("  Track title is required when an artist is provided.")
            continue

        album = input_fn("  Expected album (optional): ").strip()

        exact = db.find_exact_track(track=track, artist=artist)
        if exact is not None:
            canonical_artist = exact["artist"]
            canonical_track = exact["track"]
            canonical_album = album or exact.get("album", "")
            alb_str = f" [{canonical_album}]" if canonical_album else ""
            output_fn(f"  Found in local DB: {canonical_artist} - {canonical_track}{alb_str}")
            return canonical_artist, canonical_track, canonical_album, False

        output_fn(
            f"\n  WARNING: '{artist} - {track}' was NOT found in local_tracks.db."
        )
        suggestions = db.suggest_candidates(f"{artist} {track}", limit=5, min_similarity=50.0)
        if suggestions:
            output_fn("  Closest tracks in local_tracks.db:")
            for idx, cand in enumerate(suggestions, start=1):
                alb = f" [{cand['album']}]" if cand.get("album") else ""
                output_fn(
                    f"    [{idx}] {cand['artist']} - {cand['name']}{alb} "
                    f"({cand['similarity']:.1f}%, {cand.get('scrobble_count', 1)} scrobbles)"
                )
            prompt = f"  Pick [1-{len(suggestions)}], [r]e-enter, or [y]es confirm missing from DB: "
        else:
            output_fn("  No close matches found in local_tracks.db.")
            prompt = "  [r]e-enter, or [y]es confirm missing from DB: "

        choice = input_fn(prompt).strip().lower()
        if choice in ("y", "yes"):
            return artist, track, album, True
        if choice.isdigit() and suggestions:
            idx = int(choice)
            if 1 <= idx <= len(suggestions):
                picked = suggestions[idx - 1]
                picked_album = album or picked.get("album", "")
                alb_str = f" [{picked_album}]" if picked_album else ""
                output_fn(f"  Selected: {picked['artist']} - {picked['name']}{alb_str}")
                return picked["artist"], picked["name"], picked_album, False
        output_fn("  Let's re-enter the artist and track.")


def compute_initial_lastfm_status(
    history_row: Dict[str, Any],
    expected_artist: Optional[str],
    expected_track: Optional[str],
    now_ts: Optional[int] = None,
) -> str:
    """Determines initial ``lastfm_status`` for a ``corrected`` audit row."""
    originally_scrobbled = history_row.get("scrobble_status") == "scrobbled"
    has_replacement = bool(expected_artist and expected_track)

    if has_replacement:
        if is_scrobble_too_old(history_row.get("scrobble_ts"), now_ts=now_ts):
            return "too_old"
        return "pending"

    # Corrected to "should not have scrobbled"
    return "pending" if originally_scrobbled else "not_needed"


def display_history_entry(
    row: Dict[str, Any],
    music_log_row: Optional[Dict[str, Any]] = None,
    output_fn: Callable[[str], None] = print,
    now_ts: Optional[int] = None,
) -> None:
    """Pretty-prints a scrobble_history row for interactive review."""
    output_fn("-" * 72)
    output_fn(f"Request ID:     {row['request_id']}")
    output_fn(f"Scrobble Time:  {format_timestamp(row.get('scrobble_ts'), now_ts=now_ts)}")
    if music_log_row:
        extra = []
        if music_log_row.get("play_status"):
            extra.append(f"play_status={music_log_row['play_status']}")
        if music_log_row.get("user_name"):
            extra.append(f"user={music_log_row['user_name']}")
        if extra:
            output_fn(f"Music Log:      {', '.join(extra)}")
    output_fn(f"Raw Query:      {row.get('query') or '(empty)'}")
    output_fn(f"Resolved Title: {row.get('resolved_title') or '(empty)'}")
    if row.get("channel_name"):
        output_fn(f"Channel:        {row['channel_name']}")
    if row.get("resolved_url"):
        output_fn(f"Resolved URL:   {row['resolved_url']}")

    if row.get("artist") and row.get("track"):
        alb = f" [{row['album']}]" if row.get("album") else ""
        matched_str = f"{row['artist']} - {row['track']}{alb}"
    else:
        matched_str = "<FAILED / NO MATCH>"

    output_fn(f"Scrobbler Out:  {matched_str}")
    output_fn(
        f"Details:        status={row.get('scrobble_status')}, "
        f"source={row.get('match_source')}, "
        f"cache_key={row.get('cache_key') or '(none)'}"
    )
    output_fn(
        f"Versions:       code={row.get('code_version') or '(unknown)'}, "
        f"catalogue={row.get('catalogue_version') or '(unknown)'}, "
        f"api={'on' if row.get('api_enabled') else 'off'}"
    )


def review_single_row(
    db: LocalTrackDB,
    row: Dict[str, Any],
    music_log_row: Optional[Dict[str, Any]] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    now_ts: Optional[int] = None,
) -> str:
    """
    Interactively reviews one ``scrobble_history`` row.
    Returns one of ``'verified'``, ``'corrected'``, ``'excluded'``, ``'skipped'``, or ``'quit'``.
    """
    display_history_entry(row, music_log_row=music_log_row, output_fn=output_fn, now_ts=now_ts)
    while True:
        action = input_fn("Action: [v]erify / [c]orrect / [e]xclude / [s]kip / [q]uit: ").strip().lower()
        if action in ("q", "quit"):
            return "quit"
        if action in ("s", "skip", ""):
            return "skipped"
        if action in ("v", "verify"):
            db.upsert_scrobble_audit(
                request_id=row["request_id"],
                audit_status="verified",
                lastfm_status="not_needed",
                cache_updated=True,
            )
            output_fn(f"  Marked request {row['request_id']} as VERIFIED.")
            return "verified"
        if action in ("c", "correct"):
            exp_artist, exp_track, exp_album, missing = prompt_correction_track(
                db, input_fn=input_fn, output_fn=output_fn
            )
            notes = input_fn("  Notes (optional): ").strip()
            lastfm_status = compute_initial_lastfm_status(
                row, exp_artist, exp_track, now_ts=now_ts
            )
            db.upsert_scrobble_audit(
                request_id=row["request_id"],
                audit_status="corrected",
                expected_track=exp_track,
                expected_artist=exp_artist,
                expected_album=exp_album,
                missing_from_db=missing,
                lastfm_status=lastfm_status,
                cache_updated=False,
                notes=notes,
            )
            target = f"{exp_artist} - {exp_track}" if (exp_artist and exp_track) else "<NO SCROBBLE>"
            missing_tag = " [missing_from_db]" if missing else ""
            output_fn(
                f"  Saved CORRECTION for request {row['request_id']} -> {target}{missing_tag} "
                f"(lastfm_status={lastfm_status}; run 'apply' when ready)."
            )
            return "corrected"
        if action in ("e", "exclude"):
            reason = prompt_exclude_reason(input_fn=input_fn)
            queue_fix = input_fn("  Also queue a cache/Last.fm correction? [y/N]: ").strip().lower()
            if queue_fix in ("y", "yes"):
                exp_artist, exp_track, exp_album, missing = prompt_correction_track(
                    db, input_fn=input_fn, output_fn=output_fn
                )
                include_lastfm = (
                    input_fn("  Include Last.fm remediation? [Y/n]: ")
                    .strip()
                    .lower()
                    not in ("n", "no")
                )
                notes = input_fn("  Notes (optional): ").strip()
                lastfm_status = (
                    compute_initial_lastfm_status(row, exp_artist, exp_track, now_ts=now_ts)
                    if include_lastfm
                    else "not_needed"
                )
                db.upsert_scrobble_audit(
                    request_id=row["request_id"],
                    audit_status="corrected",
                    expected_track=exp_track,
                    expected_artist=exp_artist,
                    expected_album=exp_album,
                    missing_from_db=missing,
                    excluded=True,
                    exclude_reason=reason,
                    lastfm_status=lastfm_status,
                    cache_updated=False,
                    notes=notes,
                )
                target = f"{exp_artist} - {exp_track}" if (exp_artist and exp_track) else "<NO SCROBBLE>"
                output_fn(
                    f"  Marked request {row['request_id']} as EXCLUDED ({reason}) with correction -> "
                    f"{target} (lastfm_status={lastfm_status}; run 'apply' when ready)."
                )
            else:
                notes = input_fn("  Notes (optional): ").strip()
                db.upsert_scrobble_audit(
                    request_id=row["request_id"],
                    audit_status="verified",
                    excluded=True,
                    exclude_reason=reason,
                    lastfm_status="not_needed",
                    cache_updated=True,
                    notes=notes,
                )
                output_fn(f"  Marked request {row['request_id']} as EXCLUDED ({reason}).")
            return "excluded"
        output_fn("  Please enter 'v', 'c', 'e', 's', or 'q'.")


def cmd_review(
    db: LocalTrackDB,
    limit: int,
    newest_first: bool = True,
    music_log_path: Optional[str] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    auto_verified = db.auto_verify_cache_manual()
    if auto_verified:
        output_fn(f"Auto-verified {auto_verified} cache_manual scrobble(s).")

    rows = db.get_unreviewed_scrobbles(limit=limit, oldest_first=not newest_first)
    if not rows:
        output_fn("No unreviewed scrobbles found.")
        return

    music_log_map = fetch_music_log_context(music_log_path, [int(r["request_id"]) for r in rows])
    output_fn(f"Starting review of {len(rows)} unreviewed scrobble(s). Nothing is sent to Last.fm during review.")

    counts = {"verified": 0, "corrected": 0, "excluded": 0, "skipped": 0}
    for row in rows:
        outcome = review_single_row(
            db,
            row,
            music_log_row=music_log_map.get(int(row["request_id"])),
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if outcome == "quit":
            break
        counts[outcome] += 1

    output_fn(
        f"\nReview session ended: {counts['verified']} verified, "
        f"{counts['corrected']} corrected, {counts['excluded']} excluded, {counts['skipped']} skipped."
    )
    if counts["corrected"] > 0 or (counts["excluded"] > 0 and db.get_pending_audits()):
        output_fn("Run `python scripts/audit_scrobbles.py pending` to inspect queued changes before applying.")


def review_single_cache_row(
    db: LocalTrackDB,
    row: Dict[str, Any],
    music_log_plays: Optional[List[Dict[str, Any]]] = None,
    add_missing_tracks: bool = True,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> str:
    """
    Interactively audits a single ``query_cache`` row with optional play context
    from ``music_log.db``. Returns ``'verified'``, ``'corrected'``, ``'deleted'``,
    ``'skipped'``, or ``'quit'``.
    """
    output_fn("-" * 72)
    output_fn(f"Cache Key:      {row['cache_key']}")
    output_fn(f"Raw Query:      {row.get('raw_query') or '(empty)'}")
    if row.get("artist") and row.get("track"):
        alb = f" [{row['album']}]" if row.get("album") else ""
        cached_str = f"{row['artist']} - {row['track']}{alb}"
    else:
        cached_str = "<NO MATCH>"
    tag = "manual" if row.get("is_manual") else row.get("source", "auto")
    output_fn(f"Cached Match:   {cached_str} ({tag}, updated {row.get('updated_at', '')})")

    if music_log_plays:
        output_fn("Matching plays in music_log.db (most recent first):")
        for p in music_log_plays:
            ts = p.get("play_start_timestamp") or ""
            status = p.get("play_status") or "?"
            scrob = p.get("scrobble_status") or "?"
            chan = f" | channel={p['channel_name']}" if p.get("channel_name") else ""
            output_fn(
                f"  - req #{p['request_id']} [{status}/{scrob}] {ts} | "
                f"query='{p.get('query') or ''}' | title='{p.get('resolved_title') or ''}'{chan}"
            )
    else:
        output_fn("Matching plays in music_log.db: (none found)")

    cache_query = (row.get("raw_query") or row["cache_key"]).strip()
    while True:
        action = input_fn("Action: [v]erify (lock) / [c]orrect / [d]elete / [s]kip / [q]uit: ").strip().lower()
        if action in ("q", "quit"):
            return "quit"
        if action in ("s", "skip", ""):
            return "skipped"
        if action in ("v", "verify"):
            has_match = bool(row.get("artist") and row.get("track"))
            db.upsert_cached_match(
                query=cache_query,
                track=row.get("track") if has_match else None,
                artist=row.get("artist") if has_match else None,
                album=row.get("album", "") if has_match else "",
                source="manual" if has_match else "no_match",
                is_manual=True,
                overwrite_manual=True,
            )
            output_fn(f"  Verified and locked '{row['cache_key']}' (is_manual=1).")
            return "verified"
        if action in ("c", "correct"):
            exp_artist, exp_track, exp_album, missing = prompt_correction_track(
                db, input_fn=input_fn, output_fn=output_fn
            )
            if exp_artist and exp_track:
                db.upsert_cached_match(
                    query=cache_query,
                    track=exp_track,
                    artist=exp_artist,
                    album=exp_album,
                    source="manual",
                    is_manual=True,
                    overwrite_manual=True,
                )
                if add_missing_tracks and missing:
                    db.add_track(track=exp_track, artist=exp_artist, album=exp_album, is_manual=True)
                output_fn(f"  Updated '{row['cache_key']}' -> {exp_artist} - {exp_track} (manual).")
            else:
                db.upsert_cached_match(
                    query=cache_query,
                    track=None,
                    artist=None,
                    album="",
                    source="no_match",
                    is_manual=True,
                    overwrite_manual=True,
                )
                output_fn(f"  Updated '{row['cache_key']}' -> <NO MATCH> (manual).")
            return "corrected"
        if action in ("d", "delete"):
            db.delete_cached_match(row["cache_key"])
            output_fn(f"  Deleted '{row['cache_key']}' from query_cache.")
            return "deleted"
        output_fn("  Please enter 'v', 'c', 'd', 's', or 'q'.")


def cmd_review_cache(
    db: LocalTrackDB,
    limit: int,
    include_manual: bool,
    add_missing_tracks: bool,
    music_log_path: Optional[str],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    rows = db.list_cached_matches(auto_only=not include_manual, limit=limit)
    if not rows:
        output_fn("No matching query_cache entries found to review.")
        return

    output_fn(f"Reviewing {len(rows)} query_cache entry(ies). Nothing is submitted to Last.fm.")
    counts = {"verified": 0, "corrected": 0, "deleted": 0, "skipped": 0}
    for row in rows:
        plays = fetch_music_log_plays_for_cache_key(
            music_log_path,
            cache_key=row["cache_key"],
            raw_query=row.get("raw_query", ""),
        )
        outcome = review_single_cache_row(
            db,
            row,
            music_log_plays=plays,
            add_missing_tracks=add_missing_tracks,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if outcome == "quit":
            break
        counts[outcome] += 1

    output_fn(
        f"\nCache review ended: {counts['verified']} verified, {counts['corrected']} corrected, "
        f"{counts['deleted']} deleted, {counts['skipped']} skipped."
    )


def cmd_pending(
    db: LocalTrackDB,
    output_fn: Callable[[str], None] = print,
    now_ts: Optional[int] = None,
) -> List[Dict[str, Any]]:
    rows = db.get_pending_audits()
    if not rows:
        output_fn("No pending audit corrections.")
        return []

    deletions = []
    submissions = []
    too_old = []
    cache_only = []

    for r in rows:
        has_replacement = bool(r.get("expected_artist") and r.get("expected_track"))
        if r.get("scrobble_status") == "scrobbled" and r.get("lastfm_status") == "pending":
            deletions.append(r)

        if r.get("lastfm_status") == "pending" and has_replacement:
            if is_scrobble_too_old(r.get("scrobble_ts"), now_ts=now_ts):
                too_old.append(r)
            else:
                submissions.append(r)
        elif not r.get("cache_updated"):
            cache_only.append(r)

    output_fn(f"Pending audit corrections: {len(rows)} row(s)\n")

    if deletions:
        output_fn("1. Manual browser deletions needed on Last.fm:")
        for r in deletions:
            output_fn(
                f"   - request_id={r['request_id']} | {format_timestamp(r.get('scrobble_ts'), now_ts=now_ts)} "
                f"| DELETE: {r['artist']} - {r['track']}"
            )
        output_fn("")

    if submissions:
        output_fn("2. Replacement scrobbles ready to submit via Last.fm API:")
        for r in submissions:
            alb = f" [{r['expected_album']}]" if r.get("expected_album") else ""
            output_fn(
                f"   - request_id={r['request_id']} | {format_timestamp(r.get('scrobble_ts'), now_ts=now_ts)} "
                f"| SUBMIT: {r['expected_artist']} - {r['expected_track']}{alb}"
            )
        output_fn("")

    if too_old:
        output_fn("3. Expired (>14 days) — will be marked 'too_old' (cache still updated):")
        for r in too_old:
            output_fn(
                f"   - request_id={r['request_id']} | {format_timestamp(r.get('scrobble_ts'), now_ts=now_ts)} "
                f"| {r['expected_artist']} - {r['expected_track']}"
            )
        output_fn("")

    pending_cache = [r for r in rows if not r.get("cache_updated")]
    if pending_cache:
        output_fn("4. query_cache manual overrides to write:")
        for r in pending_cache:
            target = (
                f"{r['expected_artist']} - {r['expected_track']}"
                if (r.get("expected_artist") and r.get("expected_track"))
                else "<NO MATCH>"
            )
            output_fn(
                f"   - request_id={r['request_id']} | key={r.get('cache_key') or resolve_cache_query(r)} -> {target}"
            )
        output_fn("")

    return rows


def cmd_edit(
    db: LocalTrackDB,
    request_id: int,
    delete: bool = False,
    music_log_path: Optional[str] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    history = db.get_scrobble_history(request_id)
    if history is None:
        output_fn(f"No scrobble_history row found for request_id={request_id}.")
        return

    if delete:
        if db.delete_scrobble_audit(request_id):
            output_fn(f"Deleted audit entry for request_id={request_id}. It is back in the unreviewed queue.")
        else:
            output_fn(f"No audit entry existed for request_id={request_id}.")
        return

    existing = db.get_scrobble_audit(request_id)
    if existing:
        excl_str = (
            f", excluded=1 ({existing['exclude_reason'] or 'other'})"
            if existing.get("excluded")
            else ""
        )
        output_fn(
            f"Current audit for request_id={request_id}: status={existing['audit_status']}{excl_str}, "
            f"expected={existing['expected_artist']} - {existing['expected_track']}, "
            f"missing_from_db={existing['missing_from_db']}, "
            f"lastfm_status={existing['lastfm_status']}, cache_updated={existing['cache_updated']}"
        )

    music_log_map = fetch_music_log_context(music_log_path, [request_id])
    review_single_row(
        db,
        history,
        music_log_row=music_log_map.get(request_id),
        input_fn=input_fn,
        output_fn=output_fn,
    )


def apply_pending_audits(
    db: LocalTrackDB,
    add_missing_tracks: bool = True,
    skip_lastfm: bool = False,
    assume_yes: bool = False,
    scrobble_fn: Callable[[str, str, int, Optional[str]], bool] = lastfm_client.scrobble_track,
    validate_fn: Callable[..., None] = config.validate_config,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    now_ts: Optional[int] = None,
) -> Dict[str, int]:
    """
    Applies pending corrected audits:
      - Writes manual overrides to ``query_cache``
      - Optionally adds ``missing_from_db`` tracks to ``tracks``
      - Submits eligible (<14 days) replacement scrobbles to Last.fm
      - Marks expired (>14 days) replacement scrobbles as ``too_old``
      - Marks deletion-only scrobbles as ``applied`` (confirmed via apply prompt)
    """
    rows = cmd_pending(db, output_fn=output_fn, now_ts=now_ts)
    summary = {
        "cache_updated": 0,
        "tracks_added": 0,
        "scrobbled": 0,
        "scrobble_failed": 0,
        "marked_too_old": 0,
        "marked_deleted": 0,
    }
    if not rows:
        return summary

    if not assume_yes:
        confirm = input_fn("Apply these pending changes? [y/N]: ").strip().lower()
        if confirm not in ("y", "yes"):
            output_fn("Cancelled. No changes were applied.")
            return summary

    needs_api = any(
        (not skip_lastfm)
        and r.get("lastfm_status") == "pending"
        and r.get("expected_artist")
        and r.get("expected_track")
        and not is_scrobble_too_old(r.get("scrobble_ts"), now_ts=now_ts)
        for r in rows
    )
    if needs_api:
        validate_fn(require_session_key=True)

    now_iso = datetime.now(timezone.utc).isoformat()

    for r in rows:
        req_id = int(r["request_id"])
        exp_artist = r.get("expected_artist")
        exp_track = r.get("expected_track")
        exp_album = r.get("expected_album") or ""
        has_replacement = bool(exp_artist and exp_track)

        # 1. Update query_cache if not yet synced
        cache_synced = bool(r.get("cache_updated"))
        if not cache_synced:
            cache_query = resolve_cache_query(r)
            if cache_query:
                if has_replacement:
                    db.upsert_cached_match(
                        query=cache_query,
                        track=exp_track,
                        artist=exp_artist,
                        album=exp_album,
                        source="manual",
                        is_manual=True,
                        overwrite_manual=True,
                    )
                else:
                    db.upsert_cached_match(
                        query=cache_query,
                        track=None,
                        artist=None,
                        album="",
                        source="no_match",
                        is_manual=True,
                        overwrite_manual=True,
                    )
                cache_synced = True
                summary["cache_updated"] += 1

                if add_missing_tracks and has_replacement and r.get("missing_from_db"):
                    db.add_track(
                        track=exp_track,
                        artist=exp_artist,
                        album=exp_album,
                        is_manual=True,
                    )
                    summary["tracks_added"] += 1

        # 2. Remediate Last.fm
        new_lastfm_status: Optional[str] = None
        applied_at: Optional[str] = None

        if r.get("lastfm_status") == "pending":
            if has_replacement:
                if is_scrobble_too_old(r.get("scrobble_ts"), now_ts=now_ts):
                    new_lastfm_status = "too_old"
                    applied_at = now_iso
                    summary["marked_too_old"] += 1
                elif not skip_lastfm:
                    ok = scrobble_fn(
                        exp_track,
                        exp_artist,
                        int(r["scrobble_ts"]),
                        exp_album or None,
                    )
                    if ok:
                        new_lastfm_status = "applied"
                        applied_at = now_iso
                        summary["scrobbled"] += 1
                    else:
                        summary["scrobble_failed"] += 1
            elif not skip_lastfm:
                # Deletion-only: listed under manual browser deletions above before
                # confirmation, so confirming apply marks it as applied.
                new_lastfm_status = "applied"
                applied_at = now_iso
                summary["marked_deleted"] += 1

        db.update_audit_remediation(
            request_id=req_id,
            lastfm_status=new_lastfm_status,
            cache_updated=cache_synced,
            applied_at=applied_at,
        )

    output_fn("\nApply summary:")
    output_fn(f"  query_cache overrides written: {summary['cache_updated']}")
    if add_missing_tracks:
        output_fn(f"  Missing tracks added to DB:    {summary['tracks_added']}")
    output_fn(f"  Last.fm scrobbles submitted:   {summary['scrobbled']}")
    if summary["scrobble_failed"]:
        output_fn(f"  Last.fm submissions failed:    {summary['scrobble_failed']}")
    if summary["marked_too_old"]:
        output_fn(f"  Marked too_old (>14 days):     {summary['marked_too_old']}")
    if summary["marked_deleted"]:
        output_fn(f"  Manual deletions marked done:  {summary['marked_deleted']}")
    return summary


def cmd_mark_deleted(
    db: LocalTrackDB,
    request_ids: List[int],
    output_fn: Callable[[str], None] = print,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    for req_id in request_ids:
        updated = db.update_audit_remediation(
            request_id=req_id,
            lastfm_status="applied",
            applied_at=now_iso,
        )
        if updated:
            output_fn(f"Marked request_id={req_id} as lastfm_status='applied'.")
        else:
            output_fn(f"No audit entry found for request_id={req_id}.")


def _print_breakdown(title: str, rows: List[Dict[str, Any]], output_fn: Callable[[str], None]) -> None:
    if not rows:
        return
    output_fn(f"\n{title}:")
    for r in rows:
        evaluated = r.get("evaluated", r["reviewed"] - r.get("excluded", 0))
        excluded = r.get("excluded", 0)
        verified = r["verified"]
        missing = r["missing_from_db"]
        overall_acc = (100.0 * verified / evaluated) if evaluated else 0.0
        in_cat = evaluated - missing
        in_cat_acc = (100.0 * verified / in_cat) if in_cat > 0 else 0.0
        excl_tag = f" excl={excluded:<3}" if excluded else ""
        output_fn(
            f"  {r['label']:<28} evaluated={evaluated:<4} verified={verified:<4} "
            f"corrected={r['corrected']:<4} missing_db={missing:<3}{excl_tag} "
            f"acc={overall_acc:5.1f}% (in-catalogue={in_cat_acc:5.1f}%)"
        )


def cmd_stats(db: LocalTrackDB, output_fn: Callable[[str], None] = print) -> None:
    stats = db.get_audit_stats()
    reviewed = stats["total_reviewed"]
    excluded = stats.get("excluded", 0)
    evaluated = stats.get("total_evaluated", reviewed - excluded)
    verified = stats["verified"]
    missing = stats["missing_from_db"]
    in_cat = evaluated - missing

    excl_summary = f", {excluded} excluded" if excluded else ""
    output_fn(
        f"Scrobble History: {stats['total_history']} total "
        f"({reviewed} reviewed{excl_summary}, {stats['unreviewed']} unreviewed)"
    )
    if evaluated:
        overall_acc = 100.0 * verified / evaluated
        in_cat_acc = (100.0 * verified / in_cat) if in_cat > 0 else 0.0
        excl_note = f" [{excluded} excluded]" if excluded else ""
        output_fn(
            f"Overall Accuracy: {verified}/{evaluated} ({overall_acc:.1f}%){excl_note}"
        )
        output_fn(
            f"In-Catalogue Acc: {verified}/{in_cat} ({in_cat_acc:.1f}%) "
            f"[excluding {missing} missing_from_db]"
        )
    if excluded and stats.get("exclude_reasons"):
        reason_parts = [f"{k}={v}" for k, v in sorted(stats["exclude_reasons"].items())]
        output_fn(f"Excluded Reasons: {', '.join(reason_parts)}")
    if stats["lastfm_status"]:
        parts = [f"{k}={v}" for k, v in sorted(stats["lastfm_status"].items())]
        output_fn(f"Last.fm Status:   {', '.join(parts)}")

    _print_breakdown("By Match Source", stats["by_match_source"], output_fn)
    _print_breakdown("By Code Version", stats["by_code_version"], output_fn)
    _print_breakdown("By Catalogue Version", stats["by_catalogue_version"], output_fn)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit scrobble_history entries and apply corrections to query_cache and Last.fm."
    )
    parser.add_argument(
        "--db",
        default=str(config.LOCAL_DB_FILE),
        help=f"Path to SQLite local track DB (default: {config.LOCAL_DB_FILE}).",
    )
    parser.add_argument(
        "--music-log",
        default=config.DB_FILE or "",
        help="Optional path to music_log.db for extra play_status / user_name context.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_rev = sub.add_parser("review", help="Interactively review unreviewed scrobbles (local only).")
    p_rev.add_argument("--limit", type=int, default=50, help="Max unreviewed scrobbles to show (default: 50).")
    order_group = p_rev.add_mutually_exclusive_group()
    order_group.add_argument(
        "--newest-first",
        action="store_true",
        help="Review newest scrobbles first (default).",
    )
    order_group.add_argument(
        "--oldest-first",
        action="store_true",
        help="Review oldest scrobbles first.",
    )

    p_rc = sub.add_parser(
        "review-cache",
        help="Interactively audit existing query_cache entries with context from music_log.db.",
    )
    p_rc.add_argument("--limit", type=int, default=50, help="Max cache entries to show (default: 50).")
    p_rc.add_argument(
        "--include-manual",
        action="store_true",
        help="Also include entries already locked with is_manual=1.",
    )
    p_rc.add_argument(
        "--no-add-missing-tracks",
        dest="add_missing_tracks",
        action="store_false",
        default=True,
        help="Do not add confirmed missing tracks to the local tracks table when correcting.",
    )

    sub.add_parser("pending", help="List pending corrections before applying.")

    p_edit = sub.add_parser("edit", help="Edit or delete an existing audit entry.")
    p_edit.add_argument("request_id", type=int, help="The request_id to edit.")
    p_edit.add_argument("--delete", action="store_true", help="Delete the audit entry (return to unreviewed).")

    p_apply = sub.add_parser("apply", help="Apply pending query_cache updates and Last.fm scrobbles.")
    p_apply.add_argument(
        "--no-add-missing-tracks",
        dest="add_missing_tracks",
        action="store_false",
        default=True,
        help="Do not add confirmed missing_from_db tracks to the local tracks table.",
    )
    p_apply.add_argument(
        "--skip-lastfm",
        action="store_true",
        help="Only update query_cache; do not submit scrobbles to Last.fm.",
    )
    p_apply.add_argument("--yes", action="store_true", help="Skip confirmation prompt.")

    p_del = sub.add_parser("mark-deleted", help="Mark bad scrobbles as applied after deleting them on Last.fm.")
    p_del.add_argument("request_ids", nargs="+", type=int, help="One or more request_id values.")

    sub.add_parser("stats", help="Show audit accuracy and catalogue coverage statistics.")

    args = parser.parse_args()
    db = LocalTrackDB(args.db)

    if args.command == "review":
        cmd_review(
            db,
            limit=args.limit,
            newest_first=not args.oldest_first,
            music_log_path=args.music_log,
        )
    elif args.command == "review-cache":
        cmd_review_cache(
            db,
            limit=args.limit,
            include_manual=args.include_manual,
            add_missing_tracks=args.add_missing_tracks,
            music_log_path=args.music_log,
        )
    elif args.command == "pending":
        cmd_pending(db)
    elif args.command == "edit":
        cmd_edit(db, request_id=args.request_id, delete=args.delete, music_log_path=args.music_log)
    elif args.command == "apply":
        try:
            apply_pending_audits(
                db,
                add_missing_tracks=args.add_missing_tracks,
                skip_lastfm=args.skip_lastfm,
                assume_yes=args.yes,
            )
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.command == "mark-deleted":
        cmd_mark_deleted(db, request_ids=args.request_ids)
    elif args.command == "stats":
        cmd_stats(db)


if __name__ == "__main__":
    main()
