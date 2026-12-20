import json
import sqlite3
import threading
from pathlib import Path

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def connect(config_dir: Path) -> sqlite3.Connection:
    global _conn
    config_dir.mkdir(parents=True, exist_ok=True)
    db = config_dir / "sideline.db"
    _conn = sqlite3.connect(db, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA foreign_keys=ON")
    _migrate(_conn)
    return _conn


def db() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("database not opened")
    return _conn


def _migrate(c: sqlite3.Connection) -> None:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS follows (
            id INTEGER PRIMARY KEY,
            sport TEXT NOT NULL,
            team_id TEXT,
            team_name TEXT NOT NULL,
            preferred_json TEXT NOT NULL DEFAULT '[]',
            fallback_groups_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            sport TEXT NOT NULL,
            title TEXT NOT NULL,
            start_utc INTEGER NOT NULL,
            end_utc INTEGER NOT NULL,
            home TEXT,
            away TEXT,
            home_id TEXT,
            away_id TEXT,
            status TEXT
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY,
            event_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            stream_id INTEGER,
            channel_name TEXT,
            path TEXT,
            error TEXT,
            started_utc INTEGER,
            ended_utc INTEGER,
            UNIQUE(event_id)
        );
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY,
            ts INTEGER NOT NULL,
            level TEXT NOT NULL,
            msg TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS group_cache (
            category_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            streams_json TEXT NOT NULL,
            fetched_utc INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS categories_cache (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            json TEXT NOT NULL,
            fetched_utc INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kv (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS epg_cache (
            stream_id INTEGER PRIMARY KEY,
            listings_json TEXT NOT NULL,
            fetched_utc INTEGER NOT NULL
        );
        """
    )
    cols = {row[1] for row in c.execute("PRAGMA table_info(jobs)").fetchall()}
    if "rec_end_utc" not in cols:
        c.execute("ALTER TABLE jobs ADD COLUMN rec_end_utc INTEGER")
    if "scheduled_end_utc" not in cols:
        c.execute("ALTER TABLE jobs ADD COLUMN scheduled_end_utc INTEGER")
    c.commit()


KV_KEYS = (
    "xtream_base_url",
    "xtream_username",
    "xtream_password",
    "xtream_stream_ext",
    "tsdb_api_key",
    "nba_pre_min",
    "nba_post_min",
    "nba_duration_min",
    "ufc_pre_min",
    "ufc_post_min",
    "ufc_duration_min",
    "tz",
    "auto_stop_enabled",
    "auto_stop_early",
    "auto_stop_cap_min",
    "channel_failover",
    "max_channel_tries",
)


def kv_get(k: str) -> str | None:
    rows = q("SELECT v FROM kv WHERE k = ?", (k,))
    return rows[0]["v"] if rows else None


def kv_set(k: str, v: str) -> None:
    execute(
        "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (k, v),
    )


def apply_overlay(settings) -> None:
    """SQLite values win over .env so the UI can change Xtream without a restart."""
    for k in KV_KEYS:
        v = kv_get(k)
        if v is None or v == "":
            continue
        cur = getattr(settings, k, None)
        if isinstance(cur, int):
            try:
                setattr(settings, k, int(v))
            except ValueError:
                continue
        else:
            setattr(settings, k, v)


def log(level: str, msg: str) -> None:
    import time

    with _lock:
        d = db()
        d.execute(
            "INSERT INTO logs (ts, level, msg) VALUES (?, ?, ?)",
            (int(time.time()), level, msg),
        )
        d.execute("DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 500)")
        d.commit()


def q(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        rows = db().execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def execute(sql: str, args: tuple = ()) -> int:
    with _lock:
        cur = db().execute(sql, args)
        db().commit()
        return cur.lastrowid


def loads(s: str | None, default):
    if not s:
        return default
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return default
