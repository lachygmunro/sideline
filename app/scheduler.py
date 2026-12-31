from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app import autostop, capture, db, match, tsdb, xtream
from app.config import Settings

_stop: asyncio.Event | None = None
_last_pick: dict[int, int] = {}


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
    prune_unfollowed_events()


def _follows_for(sport: str) -> list[dict]:
    rows = db.q("SELECT * FROM follows WHERE sport = ?", (sport,))
    return rows


def nba_event_matches_follow(event: dict, follow: dict) -> bool:
    blob = " ".join(
        str(event.get(k) or "") for k in ("title", "home", "away")
    ).lower()
    name = (follow.get("team_name") or "").lower().replace("-", " ")
    last = name.split()[-1] if name else ""
    if last and len(last) > 2 and last in blob:
        return True
    tid = follow.get("team_id")
    if tid and str(tid) in (str(event.get("home_id") or ""), str(event.get("away_id") or "")):
        return True
    return False


def follow_for(event: dict) -> dict | None:
    follows = _follows_for(event["sport"])
    if event["sport"] == "nba":
        for f in follows:
            if nba_event_matches_follow(event, f):
                return f
        return None
    return follows[0] if follows else None


def prune_unfollowed_events() -> int:
    """Drop pending calendar rows whose team is no longer followed. Keep live/done jobs."""
    nba = _follows_for("nba")
    ufc = _follows_for("ufc")
    n = 0
    for e in db.q("SELECT * FROM events"):
        if str(e["id"]).startswith("test-"):
            continue
        keep = False
        if e["sport"] == "ufc":
            keep = bool(ufc)
        elif e["sport"] == "nba":
            keep = any(nba_event_matches_follow(e, f) for f in nba)
        else:
            keep = True
        if keep:
            continue
        st = db.q("SELECT status FROM jobs WHERE event_id = ?", (e["id"],))
        if st and st[0]["status"] in ("recording", "queued", "done"):
            continue
        db.execute("DELETE FROM jobs WHERE event_id = ?", (e["id"],))
        db.execute("DELETE FROM events WHERE id = ?", (e["id"],))
        n += 1
    if n:
        db.log("info", f"removed {n} unfollowed event(s) from the calendar")
    return n


def _group_label(gid: str, streams: list[dict]) -> str:
    rows = db.q("SELECT name FROM group_cache WHERE category_id = ?", (str(gid),))
    if rows and rows[0]["name"]:
        return rows[0]["name"]
    return str((streams[0] or {}).get("category_id") or gid) if streams else str(gid)


def rank_candidates(settings: Settings, event: dict, follow: dict | None, use_epg: bool = True) -> list[dict]:
    """Score name + EPG across all recording groups. Does not open a live stream."""
    title = event["title"]
    a, b = match.event_sides(title)
    start = int(event.get("start_utc") or 0)
    sport = event["sport"]
    preferred = db.loads(follow["preferred_json"], []) if follow else []
    preferred_ids = {int(p.get("stream_id") or 0) for p in preferred if p.get("stream_id")}
    groups = db.loads(follow["fallback_groups_json"], []) if follow else []
    pending: list[dict] = []
    for gid in groups:
        try:
            streams = xtream.streams_in_category(settings, str(gid))
        except Exception as e:
            db.log("warn", f"group {gid}: {e}")
            continue
        gname = _group_label(str(gid), streams)
        for s in streams:
            sid = int(s.get("stream_id") or 0)
            if not sid:
                continue
            name = s.get("name") or ""
            sc = match.score_blob(name, title, sport, a, b)
            pending.append(
                {
                    "stream_id": sid,
                    "name": name,
                    "group": gname,
                    "epg_channel_id": s.get("epg_channel_id") or "",
                    "score": sc,
                    "why": f"{gname} · name: {name[:100]}",
                    "need_epg": sc[0] <= 0,
                    "preferred": sid in preferred_ids,
                }
            )
    if use_epg:
        need = [x for x in pending if x["need_epg"]]
        need.sort(key=lambda x: (0 if x["epg_channel_id"] else 1, 0 if x["preferred"] else 1))
        need = need[:32]
        titles = xtream.epg_titles_at(settings, [x["stream_id"] for x in need], start)
        for x in need:
            extra = titles.get(x["stream_id"]) or ""
            if not extra:
                continue
            blob = f"{x['name']} {extra}"
            sc = match.score_blob(blob, title, sport, a, b)
            if sc[0] <= 0:
                continue
            x["score"] = sc
            x["need_epg"] = False
            x["why"] = f"{x['group']} · EPG: {extra[:100]}"
    hits = [x for x in pending if x["score"][0] > 0]
    hits.sort(key=lambda x: (x["score"], 1 if x["preferred"] else 0), reverse=True)
    out: list[dict] = []
    seen: set[int] = set()
    for i, x in enumerate(hits):
        if x["stream_id"] in seen:
            continue
        seen.add(x["stream_id"])
        out.append(
            {
                "kind": "preferred" if x["preferred"] else "group",
                "rank": len(out) + 1,
                "stream_id": x["stream_id"],
                "name": x["name"],
                "group": x["group"],
                "why": x["why"],
                "score": x["score"],
            }
        )
    return out


def limit_plan(ranked: list[dict], failover: bool = True, max_tries: int = 4) -> list[dict]:
    """Ranked matches; unique stream ids; cap so we do not walk the whole bouquet."""
    n = 1 if not failover else max(1, min(int(max_tries or 4), 8))
    out: list[dict] = []
    seen: set[int] = set()
    for c in ranked:
        sid = int(c.get("stream_id") or 0)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(c)
        if len(out) >= n:
            break
    return out


def recording_plan(settings: Settings, event: dict, follow: dict | None) -> list[dict]:
    groups = db.loads(follow["fallback_groups_json"], []) if follow else []
    if not groups:
        db.log("error", f"no channel groups on follow for {event['title']}")
        return []
    ranked = rank_candidates(settings, event, follow, use_epg=True)
    plan = limit_plan(ranked, bool(settings.channel_failover), int(settings.max_channel_tries or 4))
    if plan:
        names = ", ".join(c["name"] for c in plan)
        db.log("info", f"matched {event['title']} → {names}")
    else:
        db.log("error", f"no name/EPG match in channel groups for {event['title']}")
    return plan


def safe_filename(s: str, fallback: str = "recording") -> str:
    t = "".join(c if c.isalnum() or c in " -_" else " " for c in (s or "")).strip()
    t = " ".join(t.split())
    return (t[:120] if t else fallback)


def sport_from_hints(sport: str, group_name: str | None = None, channel_name: str | None = None) -> str:
    blob = f"{sport or ''} {group_name or ''} {channel_name or ''}".lower()
    if "ufc" in blob or "mma" in blob:
        return "ufc"
    if "nba" in blob or "basket" in blob:
        return "nba"
    if "nfl" in blob:
        return "nfl"
    s = (sport or "test").strip().lower()
    return s or "test"


def _dest(settings: Settings, event: dict) -> Path:
    try:
        tz = ZoneInfo(settings.tz or "UTC")
    except Exception:
        tz = timezone.utc
    start = datetime.fromtimestamp(event["start_utc"], tz=timezone.utc).astimezone(tz)
    day = start.strftime("%Y-%m-%d")
    season = str(start.year)
    sport = {"nba": "NBA", "ufc": "UFC", "nfl": "NFL"}.get(event["sport"], (event["sport"] or "Test").upper())
    safe = safe_filename(event.get("title") or "", "recording")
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
    sport = sport_from_hints(sport, group_name, name or channel_name)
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
        "targets": [(sid, name, url)],
        "dest": str(dest),
        "duration_s": minutes * 60,
        "path": str(dest / f"{safe_filename(title)}.ts"),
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
            groups = db.loads(follow["fallback_groups_json"], []) if follow else []
            if not groups:
                db.execute(
                    "UPDATE jobs SET status=?, error=? WHERE id=?",
                    ("failed", "no channel groups on follow", j["id"]),
                )
                db.log("error", f"no channel groups for {j['title']}")
                continue
            if now - _last_pick.get(j["id"], 0) < 60:
                continue
            _last_pick[j["id"]] = now
            plan = recording_plan(settings, j, follow)
            if not plan:
                db.log("warn", f"no match yet for {j['title']} — retrying until window ends")
                continue
            sid, name = plan[0]["stream_id"], plan[0]["name"]
            db.execute(
                "UPDATE jobs SET status=?, stream_id=?, channel_name=? WHERE id=?",
                ("queued", sid, name, j["id"]),
            )
            dest = _dest(settings, j)
            db.execute(
                "UPDATE jobs SET rec_end_utc=?, scheduled_end_utc=? WHERE id=?",
                (end, end, j["id"]),
            )
            dur = max(60, end - now)
            targets = [
                (int(c["stream_id"]), c["name"], xtream.stream_url(settings, int(c["stream_id"])))
                for c in plan
            ]
            asyncio.create_task(capture.run_job(settings, j["id"], targets, dest, dur))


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
