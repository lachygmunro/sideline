from __future__ import annotations

from datetime import datetime, timezone

import httpx

NBA_LEAGUE = "4387"
UFC_LEAGUE = "4443"
CELTICS_ID = "134860"
CELTICS_HINTS = ("celtics", "boston")

UA = "Mozilla/5.0 Sideline/1.0"


def _key(raw: str | None) -> str:
    k = (raw or "").strip()
    if not k or k == "3":
        return "123"
    return k


def _get(key: str, path: str) -> dict:
    url = f"https://www.thesportsdb.com/api/v1/json/{_key(key)}/{path}"
    with httpx.Client(timeout=30.0, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        if r.status_code == 429:
            raise RuntimeError("TheSportsDB rate-limited — wait a minute and refresh")
        if r.status_code in (401, 403):
            raise RuntimeError(r.text.strip()[:240] or f"TheSportsDB {r.status_code}")
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            return {}
        return data


def _parse_start(ev: dict) -> int | None:
    ts = (ev.get("strTimestamp") or "").strip()
    if ts:
        try:
            if ts.endswith("Z"):
                ts = ts[:-1] + "+00:00"
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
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


def _is_team(ev: dict, team_name: str, team_id: str | None) -> bool:
    if team_id:
        if str(ev.get("idHomeTeam") or "") == str(team_id) or str(ev.get("idAwayTeam") or "") == str(team_id):
            return True
    needles = {w.lower() for w in (team_name or "").replace("-", " ").split() if len(w) > 2}
    needles |= set(CELTICS_HINTS)
    blob = " ".join(
        str(ev.get(k) or "") for k in ("strEvent", "strHomeTeam", "strAwayTeam")
    ).lower()
    return any(x in blob for x in needles)


def fetch_nba(key: str, duration_min: int, team_name: str = "Celtics", team_id: str | None = None) -> list[dict]:
    dur = duration_min * 60
    tid = team_id or (CELTICS_ID if "celtic" in (team_name or "").lower() else None)
    events: list[dict] = []
    if tid:
        events = (_get(key, f"eventsnext.php?id={tid}").get("events") or [])
    if not events:
        events = (_get(key, f"eventsnextleague.php?id={NBA_LEAGUE}").get("events") or [])
        events = [e for e in events if _is_team(e, team_name, tid)]
    out = []
    for ev in events:
        n = _norm(ev, "nba", dur)
        if n:
            out.append(n)
    return out


def fetch_ufc(key: str, duration_min: int) -> list[dict]:
    dur = duration_min * 60
    events = (_get(key, f"eventsnextleague.php?id={UFC_LEAGUE}").get("events") or [])
    out = []
    for ev in events:
        n = _norm(ev, "ufc", dur)
        if n:
            out.append(n)
    return out
