from __future__ import annotations

from datetime import datetime, timezone

import httpx

NBA_LEAGUE = "4387"
UFC_LEAGUE = "4443"
CELTICS_HINTS = ("celtics", "boston")

UA = "Sideline/1.0"


def _get(key: str, path: str) -> dict:
    url = f"https://www.thesportsdb.com/api/v1/json/{key}/{path}"
    with httpx.Client(timeout=30.0, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        r.raise_for_status()
        return r.json()


def _parse_start(ev: dict) -> int | None:
    date = (ev.get("dateEvent") or "").strip()
    t = (ev.get("strTime") or "").strip()
    if not date:
        return None
    if not t:
        t = "00:00:00"
    if t.count(":") == 1:
        t = t + ":00"
    try:
        dt = datetime.strptime(f"{date} {t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _norm(ev: dict, sport: str, duration_s: int) -> dict | None:
    start = _parse_start(ev)
    if not start:
        return None
    title = ev.get("strEvent") or f"{ev.get('strHomeTeam') or ''} vs {ev.get('strAwayTeam') or ''}".strip()
    eid = str(ev.get("idEvent") or "")
    if not eid or not title:
        return None
    return {
        "id": eid,
        "sport": sport,
        "title": title.strip(),
        "start_utc": start,
        "end_utc": start + duration_s,
        "home": ev.get("strHomeTeam"),
        "away": ev.get("strAwayTeam"),
        "home_id": str(ev.get("idHomeTeam") or "") or None,
        "away_id": str(ev.get("idAwayTeam") or "") or None,
        "status": ev.get("strStatus") or ev.get("strProgress") or "",
    }


def fetch_nba(key: str, duration_min: int, team_name: str = "Celtics") -> list[dict]:
    data = _get(key, f"eventsnextleague.php?id={NBA_LEAGUE}")
    events = data.get("events") or []
    out = []
    needles = {w.lower() for w in team_name.replace("-", " ").split() if w} | set(CELTICS_HINTS)
    for ev in events:
        n = _norm(ev, "nba", duration_min * 60)
        if not n:
            continue
        blob = f"{n['title']} {n.get('home') or ''} {n.get('away') or ''}".lower()
        if any(x in blob for x in needles):
            out.append(n)
    return out


def fetch_ufc(key: str, duration_min: int) -> list[dict]:
    data = _get(key, f"eventsnextleague.php?id={UFC_LEAGUE}")
    events = data.get("events") or []
    out = []
    for ev in events:
        n = _norm(ev, "ufc", duration_min * 60)
        if n:
            out.append(n)
    return out
