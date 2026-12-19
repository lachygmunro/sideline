from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app import autostop, capture, db, match, tsdb, xtream
from app.config import Settings

_stop: asyncio.Event | None = None


def upsert_events(events: list[dict]) -> None:
    now = int(time.time())
    for e in events:
        if e["end_utc"] < now:
            continue
        db.execute(
            """INSERT INTO events (id, sport, title, start_utc, end_utc, home, away, home_id, away_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title=excluded.title, start_utc=excluded.start_utc, end_utc=excluded.end_utc,
                 home=excluded.home, away=excluded.away, status=excluded.status""",
            (
                e["id"], e["sport"], e["title"], e["start_utc"], e["end_utc"],
                e.get("home"), e.get("away"), e.get("home_id"), e.get("away_id"), e.get("status"),
            ),
        )
        existing = db.q("SELECT id, status FROM jobs WHERE event_id = ?", (e["id"],))
        if not existing:
            db.execute("INSERT INTO jobs (event_id, status) VALUES (?, 'pending')", (e["id"],))


async def refresh_calendar(settings: Settings) -> None:
    follows = db.q("SELECT * FROM follows")
    if not follows:
        follows = [{"sport": "nba", "team_name": "Celtics"}, {"sport": "ufc", "team_name": "UFC"}]
    seen_nba = seen_ufc = False
    for f in follows:
        try:
            if f["sport"] == "nba":
                seen_nba = True
                ev = tsdb.fetch_nba(
                    settings.tsdb_api_key,
                    settings.nba_duration_min,
                    f.get("team_name") or "Celtics",
                    f.get("team_id"),
                )
                src = "TheSportsDB v2" if ev and not str(ev[0]["id"]).startswith("espn-") else "ESPN/fallback"
                if src.startswith("TheSportsDB"):
                    db.execute(
                        "DELETE FROM jobs WHERE event_id IN (SELECT id FROM events WHERE sport='nba' AND id LIKE 'espn-%')"
                    )
                    db.execute("DELETE FROM events WHERE sport='nba' AND id LIKE 'espn-%'")
                upsert_events(ev)
                db.log("info", f"NBA calendar: {len(ev)} event(s) for {f.get('team_name')} ({src})")
            elif f["sport"] == "ufc" and not seen_ufc:
                seen_ufc = True
                ev = tsdb.fetch_ufc(settings.tsdb_api_key, settings.ufc_duration_min)
                upsert_events(ev)
                keep = {e["id"] for e in ev}
                for row in db.q("SELECT id FROM events WHERE sport = 'ufc'"):
                    if row["id"] in keep:
                        continue
                    st = db.q("SELECT status FROM jobs WHERE event_id = ?", (row["id"],))
                    if st and st[0]["status"] in ("recording", "queued", "done"):
                        continue
                    db.execute("DELETE FROM jobs WHERE event_id = ?", (row["id"],))
                    db.execute("DELETE FROM events WHERE id = ?", (row["id"],))
                db.log("info", f"UFC calendar: {len(ev)} event(s)")
        except Exception as e:
            db.log("error", f"calendar {f['sport']}: {e}")


def _follows_for(sport: str) -> list[dict]:
    rows = db.q("SELECT * FROM follows WHERE sport = ?", (sport,))
    return rows


def _probe(settings: Settings, stream_id: int) -> bool:
    import httpx

    origin = xtream.origin_netloc(settings)
    try:
        with httpx.Client(timeout=8.0, headers={"User-Agent": xtream.UA}, verify=False, follow_redirects=False) as c:
            for url in xtream.stream_url_candidates(settings, stream_id):
                cur = capture.align_url(url, origin)
                for _ in range(6):
                    r = c.get(cur)
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        cur = capture.align_url(str(r.headers["location"]), origin)
                        continue
                    if r.status_code < 400 and len(r.content) > 32:
                        return True
                    db.log("warn", f"probe {r.status_code} {capture.redact(cur)}")
                    break
    except Exception as e:
        db.log("warn", f"probe {type(e).__name__}")
        return False
    return False


def follow_for(event: dict) -> dict | None:
    follows = _follows_for(event["sport"])
    follow = follows[0] if follows else None
    if event["sport"] == "nba":
        for f in follows:
            name = (f.get("team_name") or "").lower()
            if name and name.split()[-1] in event["title"].lower():
                return f
    return follow


def rank_candidates(settings: Settings, event: dict, follow: dict | None, use_epg: bool = True) -> list[dict]:
    """Score preferred + fallback names (and optional EPG). Does not open a live stream."""
    title = event["title"]
    a, b = match.event_sides(title)
    start = int(event.get("start_utc") or 0)
    out: list[dict] = []
    preferred = db.loads(follow["preferred_json"], []) if follow else []
    for i, p in enumerate(preferred):
        out.append(
            {
                "kind": "preferred",
                "rank": i + 1,
                "stream_id": int(p.get("stream_id") or 0),
                "name": p.get("name") or str(p.get("stream_id")),
                "why": "preferred — tried first, no title match required",
                "score": (2, 0, 0),
            }
        )
    groups = db.loads(follow["fallback_groups_json"], []) if follow else []
    for gid in groups:
        try:
            streams = xtream.streams_in_category(settings, str(gid))
        except Exception as e:
            db.log("warn", f"group {gid}: {e}")
            continue
        epg_left = 30 if use_epg else 0
        for s in streams:
            name = s.get("name") or ""
            blob = name
            sc = match.score_blob(blob, title, event["sport"], a, b)
            used_epg = False
            if sc[0] == 0 and epg_left > 0:
                epg_left -= 1
                extra = xtream.epg_title_at(settings, int(s["stream_id"]), start)
                if extra:
                    blob = f"{name} {extra}"
                    sc = match.score_blob(blob, title, event["sport"], a, b)
                    used_epg = True
            if sc[0] <= 0:
                continue
            out.append(
                {
                    "kind": "fallback",
                    "rank": 0,
                    "stream_id": int(s["stream_id"]),
                    "name": name,
                    "why": ("EPG: " if used_epg else "name: ") + blob[:120],
                    "score": sc,
                }
            )
    fb = [x for x in out if x["kind"] == "fallback"]
    fb.sort(key=lambda x: x["score"], reverse=True)
    for i, x in enumerate(fb):
        x["rank"] = i + 1
    return [x for x in out if x["kind"] == "preferred"] + fb


def pick_stream(settings: Settings, event: dict, follow: dict | None) -> tuple[int, str] | None:
    for c in rank_candidates(settings, event, follow, use_epg=True):
        if c["stream_id"] and _probe(settings, c["stream_id"]):
            db.log("info", f"matched {event['title']} → {c['name']} ({c['why'][:80]})")
            return c["stream_id"], c["name"]
    return None


def _dest(settings: Settings, event: dict) -> Path:
    try:
        tz = ZoneInfo(settings.tz or "UTC")
    except Exception:
        tz = timezone.utc
    start = datetime.fromtimestamp(event["start_utc"], tz=timezone.utc).astimezone(tz)
    day = start.strftime("%Y-%m-%d")
    season = str(start.year)
    sport = {"nba": "NBA", "ufc": "UFC", "nfl": "NFL"}.get(event["sport"], (event["sport"] or "Test").upper())
    safe = "".join(c if c.isalnum() or c in " -_" else " " for c in event["title"]).strip()
    folder = settings.media_dir / sport / f"Season {season}" / f"{day} {safe}"
    return folder


def _norm(s: str) -> str:
    return " ".join((s or "").lower().replace("|", " ").split())


def resolve_channel(
    settings: Settings,
    stream_id: int | None = None,
    category_id: str | None = None,
    group_name: str | None = None,
    channel_name: str | None = None,
) -> tuple[int, str]:
    if stream_id:
        return int(stream_id), (channel_name or str(stream_id)).strip()
    cats = xtream.categories(settings)
    cid = str(category_id or "")
    ghint = _norm(group_name or "")
    if not cid:
        ranked = []
        for c in cats:
            name = c.get("category_name") or ""
            n = _norm(name)
            score = 0
            if ghint and n == ghint:
                score = 100
            elif ghint and ghint in n:
                score = 80
            elif "nfl" in n and "sport" in n:
                score = 50
            elif "nfl" in n:
                score = 30
            if score:
                ranked.append((score, -len(n), str(c.get("category_id")), name))
        ranked.sort(reverse=True)
        if not ranked:
            raise RuntimeError("no matching Xtream group — pick Sports | NFL")
        cid = ranked[0][2]
        db.log("info", f"test record group {ranked[0][3]} ({cid})")
    streams = xtream.streams_in_category(settings, cid, force=True)
    chint = _norm(channel_name or "nfl network")
    hits = []
    for s in streams:
        name = s.get("name") or ""
        n = _norm(name)
        sid = int(s.get("stream_id") or 0)
        if not sid:
            continue
        score = 0
        if n == chint:
            score = 100
        elif n.startswith(chint):
            score = 80
        elif chint in n:
            score = 60
        if score:
            hits.append((score, -len(n), sid, name))
    hits.sort(reverse=True)
    if not hits:
        raise RuntimeError(f"no channel matching {channel_name or 'NFL Network'} in that group")
    sid, name = hits[0][2], hits[0][3]
    db.log("info", f"test record channel {name} ({sid})")
    return sid, name


def start_now(
    settings: Settings,
    *,
    title: str,
    duration_min: int,
    sport: str = "nfl",
    stream_id: int | None = None,
    category_id: str | None = None,
    group_name: str | None = None,
    channel_name: str | None = None,
) -> dict:
    if capture._slot.locked():
        raise RuntimeError("slot busy — a recording is already running")
    minutes = max(1, min(int(duration_min or 5), 20))
    sid, name = resolve_channel(settings, stream_id, category_id, group_name, channel_name)
    now = int(time.time())
    eid = f"test-{now}"
    end = now + minutes * 60
    title = (title or "Test capture").strip()
    db.execute(
        """INSERT INTO events (id, sport, title, start_utc, end_utc, home, away, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (eid, sport or "nfl", title, now, end, None, None, "test"),
    )
    jid = db.execute("INSERT INTO jobs (event_id, status) VALUES (?, 'queued')", (eid,))
    db.execute(
        "UPDATE jobs SET stream_id=?, channel_name=?, rec_end_utc=?, scheduled_end_utc=? WHERE id=?",
        (sid, name, end, end, jid),
    )
    dest = _dest(settings, {"sport": sport or "nfl", "title": title, "start_utc": now})
    url = xtream.stream_url(settings, sid)
    db.log("info", f"test record {title} on {name} for {minutes} min → {dest}")
    return {
        "ok": True,
        "job_id": jid,
        "event_id": eid,
        "stream_id": sid,
        "channel_name": name,
        "minutes": minutes,
        "url": url,
        "dest": str(dest),
        "duration_s": minutes * 60,
        "path": str(dest / "event.ts"),
    }


def _pad(settings: Settings, event: dict) -> tuple[int, int]:
    if event["sport"] == "ufc":
        return settings.ufc_pre_min * 60, settings.ufc_post_min * 60
    return settings.nba_pre_min * 60, settings.nba_post_min * 60


async def tick(settings: Settings) -> None:
    now = int(time.time())
    jobs = db.q(
        """SELECT j.id, j.status, j.event_id, e.sport, e.title, e.start_utc, e.end_utc
           FROM jobs j JOIN events e ON e.id = j.event_id
           WHERE j.status IN ('pending', 'recording')"""
    )
    for j in jobs:
        pre, post = _pad(settings, j)
        start, end = j["start_utc"] - pre, j["end_utc"] + post
        if j["status"] == "pending" and now > end:
            db.execute("UPDATE jobs SET status=?, error=? WHERE id=?", ("missed", "window closed", j["id"]))
            continue
        if j["status"] == "pending" and start <= now <= end:
            follow = follow_for(j)
            pick = pick_stream(settings, j, follow)
            if not pick:
                db.execute(
                    "UPDATE jobs SET status=?, error=? WHERE id=?",
                    ("failed", "no working stream", j["id"]),
                )
                db.log("error", f"no stream for {j['title']}")
                continue
            sid, name = pick
            db.execute(
                "UPDATE jobs SET status=?, stream_id=?, channel_name=? WHERE id=?",
                ("queued", sid, name, j["id"]),
            )
            dest = _dest(settings, j)
            url = xtream.stream_url(settings, sid)
            db.execute(
                "UPDATE jobs SET rec_end_utc=?, scheduled_end_utc=? WHERE id=?",
                (end, end, j["id"]),
            )
            dur = max(60, end - now)
            asyncio.create_task(capture.run_job(settings, j["id"], url, dest, dur))


async def loop(settings: Settings) -> None:
    global _stop
    _stop = asyncio.Event()
    last_cal = 0
    while not _stop.is_set():
        try:
            if time.time() - last_cal > 20 * 60:
                await refresh_calendar(settings)
                last_cal = time.time()
            await tick(settings)
            autostop.tick(settings)
        except Exception as e:
            db.log("error", f"scheduler: {e}")
        try:
            await asyncio.wait_for(_stop.wait(), timeout=20)
        except TimeoutError:
            pass


def stop() -> None:
    if _stop:
        _stop.set()
