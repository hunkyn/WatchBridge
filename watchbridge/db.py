"""SQLite state: observed cards, bindings, canonical events, queues and audit rows."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .differ import CandidateEvent, Observation, ReviewItem, observation_from_card
from .util import iso_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observed (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    year INTEGER,
    season INTEGER,
    episode INTEGER,
    episode_title TEXT,
    status TEXT NOT NULL,
    minutes_left INTEGER,
    progress REAL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    binding_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title_key TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    tmdb_id INTEGER NOT NULL,
    tmdb_title TEXT NOT NULL,
    tmdb_year INTEGER,
    seasons_json TEXT NOT NULL DEFAULT '{}',
    resolved_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    year INTEGER,
    season INTEGER,
    episode INTEGER,
    episode_title TEXT,
    confidence TEXT NOT NULL DEFAULT 'auto',
    status TEXT NOT NULL,
    reason TEXT,
    tmdb_id INTEGER,
    tmdb_title TEXT,
    tmdb_year INTEGER,
    watched_at TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    dedupe_key TEXT UNIQUE,
    payload_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_writes (
    dedupe_key TEXT PRIMARY KEY,
    event_id INTEGER,
    tmdb_id INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    season INTEGER,
    episode INTEGER,
    watched_at TEXT NOT NULL,
    title TEXT,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_attempt_at TEXT
);
CREATE TABLE IF NOT EXISTS review_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    title_key TEXT,
    title TEXT,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS poll_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger TEXT NOT NULL,
    outcome TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    cards INTEGER,
    events INTEGER,
    reviews INTEGER,
    message TEXT,
    snapshot_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);
CREATE INDEX IF NOT EXISTS idx_reviews_status ON review_items(status);
CREATE INDEX IF NOT EXISTS idx_poll_runs_started ON poll_runs(started_at);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(path: Path | str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(SCHEMA)


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def pause_reason(conn: sqlite3.Connection) -> str | None:
    return get_meta(conn, "paused_reason")


def set_pause(conn: sqlite3.Connection, reason: str, at: str | None = None) -> None:
    set_meta(conn, "paused_reason", reason)
    set_meta(conn, "paused_at", at or iso_now())


def clear_pause(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM meta WHERE key IN ('paused_reason', 'paused_at')")


def load_observed(conn: sqlite3.Connection) -> dict[str, Observation]:
    rows = conn.execute("SELECT * FROM observed ORDER BY key").fetchall()
    output: dict[str, Observation] = {}
    for row in rows:
        obs = observation_from_card(
            {
                "kind": row["kind"],
                "title": row["title"],
                "title_key": row["title_key"],
                "year": row["year"],
                "season": row["season"],
                "episode": row["episode"],
                "episode_title": row["episode_title"],
                "status": row["status"],
                "minutes_left": row["minutes_left"],
                "progress": row["progress"],
            }
        )
        output[obs.key] = obs
    return output


def replace_observed(conn: sqlite3.Connection, observations: Sequence[Observation], seen_at: str) -> None:
    first_seen = {
        row["key"]: row["first_seen_at"]
        for row in conn.execute("SELECT key, first_seen_at FROM observed").fetchall()
    }
    conn.execute("DELETE FROM observed")
    for obs in observations:
        conn.execute(
            """
            INSERT INTO observed(
                key, kind, title, title_key, year, season, episode, episode_title,
                status, minutes_left, progress, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                obs.key,
                obs.kind,
                obs.title,
                obs.title_key,
                obs.year,
                obs.season,
                obs.episode,
                obs.episode_title,
                obs.status,
                obs.minutes_left,
                obs.progress,
                first_seen.get(obs.key, seen_at),
                seen_at,
            ),
        )


def observed_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM observed").fetchone()["n"])


def baseline_exists(conn: sqlite3.Connection) -> bool:
    return bool(get_meta(conn, "baseline_at"))


def set_baseline(conn: sqlite3.Connection, at: str) -> None:
    set_meta(conn, "baseline_at", at)


def get_binding(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM bindings WHERE binding_key=?", (key,)).fetchone()
    if not row:
        return None
    data = dict(row)
    try:
        data["seasons"] = json.loads(data.pop("seasons_json") or "{}")
    except json.JSONDecodeError:
        data["seasons"] = {}
    return data


def save_binding(
    conn: sqlite3.Connection,
    *,
    binding_key: str,
    kind: str,
    title_key: str,
    title: str,
    year: int | None,
    tmdb_id: int,
    tmdb_title: str,
    tmdb_year: int | None,
    seasons: Mapping[Any, Any],
    resolved_by: str,
    at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO bindings(
            binding_key, kind, title_key, title, year, tmdb_id, tmdb_title,
            tmdb_year, seasons_json, resolved_by, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(binding_key) DO UPDATE SET
            kind=excluded.kind, title_key=excluded.title_key, title=excluded.title,
            year=excluded.year, tmdb_id=excluded.tmdb_id, tmdb_title=excluded.tmdb_title,
            tmdb_year=excluded.tmdb_year, seasons_json=excluded.seasons_json,
            resolved_by=excluded.resolved_by, created_at=excluded.created_at
        """,
        (
            binding_key,
            kind,
            title_key,
            title,
            year,
            int(tmdb_id),
            tmdb_title,
            tmdb_year,
            json.dumps(seasons, sort_keys=True),
            resolved_by,
            at,
        ),
    )


def season_counts_for(conn: sqlite3.Connection, observations: Iterable[Observation]) -> dict[str, dict[str, int]]:
    output: dict[str, dict[str, int]] = {}
    for obs in observations:
        if obs.kind != "show":
            continue
        binding = get_binding(conn, f"{obs.kind}:{obs.title_key}")
        if not binding:
            continue
        seasons = binding.get("seasons") or {}
        counts: dict[str, int] = {}
        for season, count in seasons.items():
            try:
                counts[str(int(season))] = int(count)
            except (TypeError, ValueError):
                continue
        if counts:
            output[obs.key] = counts
    return output


def add_reviews(conn: sqlite3.Connection, reviews: Sequence[ReviewItem], at: str) -> list[dict[str, Any]]:
    inserted: list[dict[str, Any]] = []
    for review in reviews:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO review_items(
                fingerprint, kind, title_key, title, message, details_json,
                status, created_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                review.fingerprint,
                review.kind,
                review.title_key,
                review.title,
                review.message,
                json.dumps(review.details, sort_keys=True),
                at,
                at,
            ),
        )
        if cur.rowcount:
            inserted.append(
                {"id": cur.lastrowid, "kind": review.kind, "title": review.title, "message": review.message}
            )
        else:
            conn.execute(
                "UPDATE review_items SET last_seen_at=? WHERE fingerprint=? AND status='open'",
                (at, review.fingerprint),
            )
    return inserted


def add_tmdb_review(
    conn: sqlite3.Connection,
    *,
    kind: str,
    title_key: str,
    title: str,
    message: str,
    details: Mapping[str, Any],
    at: str,
) -> dict[str, Any] | None:
    """One open TMDB ask per title. Returns the new row, or None if already open/resolved."""
    fingerprint = f"tmdb:{kind}:{title_key}"
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO review_items(
            fingerprint, kind, title_key, title, message, details_json,
            status, created_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
        """,
        (
            fingerprint,
            f"tmdb_{kind}",
            title_key,
            title,
            message,
            json.dumps(details, sort_keys=True),
            at,
            at,
        ),
    )
    if cur.rowcount:
        return {"id": cur.lastrowid, "kind": f"tmdb_{kind}", "title": title, "message": message}
    conn.execute(
        "UPDATE review_items SET last_seen_at=? WHERE fingerprint=? AND status='open'", (at, fingerprint)
    )
    return None


def open_tmdb_review_exists(conn: sqlite3.Connection, title_key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM review_items WHERE title_key=? AND kind IN ('tmdb_ambiguous','tmdb_unmatched') AND status='open' LIMIT 1",
        (title_key,),
    ).fetchone()
    return bool(row)


def list_reviews(conn: sqlite3.Connection, include_resolved: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM review_items"
    if not include_resolved:
        sql += " WHERE status='open'"
    sql += " ORDER BY id"
    rows = conn.execute(sql).fetchall()
    output = []
    for row in rows:
        item = dict(row)
        try:
            item["details"] = json.loads(item.pop("details_json") or "{}")
        except json.JSONDecodeError:
            item["details"] = {}
        output.append(item)
    return output


def get_review(conn: sqlite3.Connection, review_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM review_items WHERE id=?", (review_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["details"] = json.loads(item.pop("details_json") or "{}")
    except json.JSONDecodeError:
        item["details"] = {}
    return item


def resolve_review(conn: sqlite3.Connection, review_id: int, at: str) -> None:
    conn.execute("UPDATE review_items SET status='resolved', resolved_at=? WHERE id=? AND status='open'", (at, review_id))


def resolve_tmdb_reviews_for(conn: sqlite3.Connection, title_key: str, at: str) -> None:
    conn.execute(
        "UPDATE review_items SET status='resolved', resolved_at=? "
        "WHERE title_key=? AND kind IN ('tmdb_ambiguous','tmdb_unmatched') AND status='open'",
        (at, title_key),
    )


def ack_reviews(conn: sqlite3.Connection, review_id: int | None, at: str) -> int:
    if review_id is None:
        cur = conn.execute(
            "UPDATE review_items SET status='resolved', resolved_at=? WHERE status='open'", (at,)
        )
    else:
        cur = conn.execute(
            "UPDATE review_items SET status='resolved', resolved_at=? WHERE id=? AND status='open'",
            (at, review_id),
        )
    return int(cur.rowcount)


def event_key_for(event: CandidateEvent) -> str:
    return (
        f"{event.source}:{event.kind}:{event.title_key}:"
        f"{event.season if event.season is not None else 0}:"
        f"{event.episode if event.episode is not None else 0}:{event.detected_at}"
    )


def insert_event(conn: sqlite3.Connection, event: CandidateEvent, at: str) -> tuple[int | None, bool]:
    key = event_key_for(event)
    payload = {
        "episode_title": event.episode_title,
        "year": event.year,
        "confidence": event.confidence,
    }
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO events(
            event_key, source, kind, title, title_key, year, season, episode,
            episode_title, confidence, status, reason, watched_at, detected_at,
            payload_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            event.source,
            event.kind,
            event.title,
            event.title_key,
            event.year,
            event.season,
            event.episode,
            event.episode_title,
            event.confidence,
            event.reason,
            event.watched_at,
            event.detected_at,
            json.dumps(payload, sort_keys=True),
            at,
            at,
        ),
    )
    if cur.rowcount:
        return int(cur.lastrowid), True
    row = conn.execute("SELECT id FROM events WHERE event_key=?", (key,)).fetchone()
    return (int(row["id"]) if row else None), False


def get_event(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    return dict(row) if row else None


def events_with_status(conn: sqlite3.Connection, statuses: Sequence[str]) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT * FROM events WHERE status IN ({placeholders}) ORDER BY id", tuple(statuses)
    ).fetchall()
    return [dict(row) for row in rows]


def event_with_dedupe_exists(conn: sqlite3.Connection, key: str, exclude_id: int) -> bool:
    row = conn.execute(
        "SELECT id FROM events WHERE dedupe_key=? AND id<>? LIMIT 1", (key, exclude_id)
    ).fetchone()
    return bool(row)


def update_event(
    conn: sqlite3.Connection,
    event_id: int,
    *,
    at: str,
    status: str | None = None,
    reason: str | None = None,
    tmdb_id: int | None = None,
    tmdb_title: str | None = None,
    tmdb_year: int | None = None,
    dedupe_key: str | None = None,
) -> None:
    fields: list[str] = ["updated_at=?"]
    values: list[Any] = [at]
    if status is not None:
        fields.append("status=?")
        values.append(status)
    if reason is not None:
        fields.append("reason=?")
        values.append(reason)
    if tmdb_id is not None:
        fields.extend(["tmdb_id=?", "tmdb_title=?", "tmdb_year=?"])
        values.extend([int(tmdb_id), tmdb_title, tmdb_year])
    if dedupe_key is not None:
        fields.append("dedupe_key=?")
        values.append(dedupe_key)
    values.append(event_id)
    conn.execute(f"UPDATE events SET {', '.join(fields)} WHERE id=?", values)


def enqueue_pending(conn: sqlite3.Connection, event: Mapping[str, Any], at: str) -> bool:
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO pending_writes(
            dedupe_key, event_id, tmdb_id, media_type, season, episode,
            watched_at, title, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event["dedupe_key"],
            event["id"],
            int(event["tmdb_id"]),
            "tv" if event["kind"] == "show" else "movie",
            event["season"],
            event["episode"],
            event["watched_at"],
            event["title"],
            at,
        ),
    )
    return bool(cur.rowcount)


def list_pending(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM pending_writes ORDER BY created_at, dedupe_key").fetchall()
    return [dict(row) for row in rows]


def remove_pending(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM pending_writes WHERE dedupe_key=?", (key,))


def fail_pending(conn: sqlite3.Connection, key: str, error: str, at: str) -> None:
    conn.execute(
        "UPDATE pending_writes SET attempts=attempts+1, last_error=?, last_attempt_at=? WHERE dedupe_key=?",
        (error[:500], at, key),
    )


def update_event_by_dedupe(conn: sqlite3.Connection, key: str, status: str, at: str, reason: str | None = None) -> None:
    if reason is None:
        conn.execute(
            "UPDATE events SET status=?, updated_at=? WHERE dedupe_key=?", (status, at, key)
        )
    else:
        conn.execute(
            "UPDATE events SET status=?, reason=?, updated_at=? WHERE dedupe_key=?",
            (status, reason, at, key),
        )


def start_poll(conn: sqlite3.Connection, started_at: str, trigger: str, dry_run: bool) -> int:
    cur = conn.execute(
        "INSERT INTO poll_runs(started_at, trigger, outcome, dry_run) VALUES (?, ?, 'running', ?)",
        (started_at, trigger, 1 if dry_run else 0),
    )
    return int(cur.lastrowid)


def finish_poll(
    conn: sqlite3.Connection,
    poll_id: int,
    *,
    finished_at: str,
    outcome: str,
    cards: int | None = None,
    events: int = 0,
    reviews: int = 0,
    message: str | None = None,
    snapshot_path: str | None = None,
) -> None:
    conn.execute(
        """
        UPDATE poll_runs SET finished_at=?, outcome=?, cards=?, events=?, reviews=?,
            message=?, snapshot_path=? WHERE id=?
        """,
        (finished_at, outcome, cards, events, reviews, message, snapshot_path, poll_id),
    )


def last_poll(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM poll_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def last_completed_poll(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM poll_runs WHERE outcome <> 'running' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def status_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    def count(sql: str, params: tuple[Any, ...] = ()) -> int:
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    return {
        "baseline_at": get_meta(conn, "baseline_at"),
        "last_accepted_snapshot": get_meta(conn, "last_accepted_snapshot"),
        "last_accepted_at": get_meta(conn, "last_accepted_at"),
        "paused_reason": pause_reason(conn),
        "paused_at": get_meta(conn, "paused_at"),
        "observed": count("SELECT COUNT(*) FROM observed"),
        "open_reviews": count("SELECT COUNT(*) FROM review_items WHERE status='open'"),
        "pending_writes": count("SELECT COUNT(*) FROM pending_writes"),
        "events_dry_run": count("SELECT COUNT(*) FROM events WHERE status='dry_run'"),
        "events_pending": count("SELECT COUNT(*) FROM events WHERE status='pending'"),
        "events_written": count("SELECT COUNT(*) FROM events WHERE status='written'"),
        "events_needs_match": count("SELECT COUNT(*) FROM events WHERE status='needs_match'"),
        "events_skipped": count("SELECT COUNT(*) FROM events WHERE status='skipped_existing'"),
        "last_poll": last_poll(conn),
    }
