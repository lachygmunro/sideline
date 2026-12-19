from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx

NBA_LEAGUE = "4387"
UFC_LEAGUE = "4443"
CELTICS_ID = "134860"
CELTICS_HINTS = ("celtics", "boston")

UA = "Mozilla/5.0 Sideline/1.0"


def _key(raw: str | None) -> str:
    k = (raw or "").strip()
    if k and k not in ("3", "123"):
        return k
    from app.config import bundled_tsdb_key

    bundled = bundled_tsdb_key()
    if bundled:
        return bundled
    return k or "123"


def _is_test(key: str) -> bool:
    return _key(key) in ("123", "3")


def _client() -> httpx.Client:
    return httpx.Client(timeout=30.0, headers={"User-Agent": UA})


def _get(key: str, path: str) -> dict:
    url = f"https://www.thesportsdb.com/api/v1/json/{_key(key)}/{path}"
    with _client() as c:
        r = c.get(url)
        if r.status_code == 429:
            raise RuntimeError("TheSportsDB rate-limited — wait a minute and refresh")
        if r.status_code in (401, 403):
            raise RuntimeError(r.text.strip()[:240] or f"TheSportsDB {r.status_code}")
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else {}


def _v2_arrays(key: str, path: str) -> list[dict]:
    url = f"https://www.thesportsdb.com/api/v2/json/{path}"
    with _client() as c:
        r = c.get(url, headers={"X-API-KEY": _key(key)})
        if r.status_code == 429:
            raise RuntimeError("TheSportsDB rate-limited — wait a minute and refresh")
        if r.status_code in (400, 401, 403):
            raise RuntimeError(r.text.strip()[:240] or f"TheSportsDB v2 {r.status_code}")
        r.raise_for_status()
        data = r.json()
    if not isinstance(data, dict):
        return []
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:240])
    for v in data.values():
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    return []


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
    blob = " ".join(str(ev.get(k) or "") for k in ("strEvent", "strHomeTeam", "strAwayTeam")).lower()
    return any(x in blob for x in needles)


def _collect(raw: list, sport: str, duration_s: int, team_name: str | None, team_id: str | None, into: dict) -> None:
    now = int(time.time())
    for ev in raw or []:
        if not isinstance(ev, dict):
            continue
        if team_name and not _is_team(ev, team_name, team_id):
            continue
        n = _norm(ev, sport, duration_s)
        if n and n["end_utc"] >= now - 3600:
            into[n["id"]] = n


def _v2_league_schedule(key: str, league_id: str) -> list[dict]:
    year = datetime.now(timezone.utc).year
    candidates = [f"{year}-{year + 1}", f"{year - 1}-{year}", str(year), str(year + 1)]
    merged: list[dict] = []
    hit = None
    for season in candidates:
        rows = _v2_arrays(key, f"schedule/league/{league_id}/{season}")
        if not rows:
            continue
        merged.extend(rows)
        hit = season
        break
    if hit:
        if "-" in hit:
            end = int(hit.split("-")[1])
            nxt = f"{end}-{end + 1}"
        else:
            nxt = str(int(hit) + 1)
        try:
            merged.extend(_v2_arrays(key, f"schedule/league/{league_id}/{nxt}"))
        except Exception:
            pass
    return merged


def fetch_nba(key: str, duration_min: int, team_name: str = "Celtics", team_id: str | None = None) -> list[dict]:
    dur = duration_min * 60
    tid = team_id or (CELTICS_ID if "celtic" in (team_name or "").lower() else None)
    into: dict[str, dict] = {}
    if not _is_test(key):
        _collect(_v2_league_schedule(key, NBA_LEAGUE), "nba", dur, team_name, tid, into)
        if into:
            return sorted(into.values(), key=lambda e: e["start_utc"])
    from app import espn

    try:
        for n in espn.fetch_nba(team_name, duration_min):
            into[n["id"]] = n
    except Exception:
        pass
    if not into:
        try:
            _collect(_get(key, f"eventsnextleague.php?id={NBA_LEAGUE}").get("events") or [], "nba", dur, team_name, tid, into)
        except Exception:
            pass
    return sorted(into.values(), key=lambda e: e["start_utc"])


def fetch_ufc(key: str, duration_min: int) -> list[dict]:
    from app import espn

    dur = duration_min * 60
    into: dict[str, dict] = {}
    if not _is_test(key):
        try:
            _collect(_v2_league_schedule(key, UFC_LEAGUE), "ufc", dur, None, None, into)
        except Exception:
            pass
    try:
        _collect(_get(key, f"eventsnextleague.php?id={UFC_LEAGUE}").get("events") or [], "ufc", dur, None, None, into)
    except Exception:
        pass
    try:
        for n in espn.fetch_ufc(duration_min):
            into[n["id"]] = n
    except Exception:
        pass
    return _dedupe_ufc(sorted(into.values(), key=lambda e: e["start_utc"]))


def _dedupe_ufc(events: list[dict]) -> list[dict]:
    from app import match

    groups: list[dict] = []
    for e in events:
        fp = match.ufc_fingerprint(e["title"])
        placed = False
        if fp:
            for g in groups:
                if g["fp"] and (fp <= g["fp"] or g["fp"] <= fp):
                    g["items"].append(e)
                    g["fp"] = g["fp"] | fp
                    placed = True
                    break
        if not placed:
            groups.append({"fp": fp or frozenset(), "items": [e]})
    out = []
    for g in groups:
        items = g["items"]
        if len(items) == 1:
            out.append(items[0])
            continue
        primary = next((x for x in items if not str(x["id"]).startswith("espn-")), items[0])
        timed = [x for x in items if x["start_utc"] % 86400]
        chosen = timed[0] if timed else max(items, key=lambda x: x["start_utc"])
        dur = primary["end_utc"] - primary["start_utc"]
        merged = dict(primary)
        merged["start_utc"] = chosen["start_utc"]
        merged["end_utc"] = chosen["start_utc"] + dur
        merged["title"] = max((x["title"] for x in items), key=len)
        out.append(merged)
    return sorted(out, key=lambda e: e["start_utc"])


def lookup_status(key: str, event_id: str) -> str | None:
    eid = str(event_id)
    if eid.startswith("espn-"):
        return None
    if not _is_test(key):
        try:
            rows = _v2_arrays(key, f"lookup/event/{eid}")
            if rows:
                ev = rows[0]
                return (ev.get("strStatus") or ev.get("strProgress") or "").strip() or None
        except Exception:
            pass
    try:
        data = _get(key, f"lookupevent.php?id={eid}")
    except Exception:
        return None
    evs = data.get("events") or []
    if not evs:
        return None
    ev = evs[0]
    return (ev.get("strStatus") or ev.get("strProgress") or "").strip() or None


def in_livescore(key: str, event_id: str, sport: str) -> bool:
    if _is_test(key):
        return False
    names = ("basketball",) if sport == "nba" else ("fighting", "mma", "combat")
    eid = str(event_id)
    if eid.startswith("espn-"):
        eid = eid[5:]
    for name in names:
        try:
            rows = _v2_arrays(key, f"livescore/{name}")
        except Exception:
            continue
        for row in rows:
            if str(row.get("idEvent") or "") == eid:
                return True
    return False
