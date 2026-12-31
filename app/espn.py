"""NBA team schedule from ESPN — TheSportsDB's free key only returns a handful of next games."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

UA = "Mozilla/5.0 Sideline/1.0"
BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"

# display-name fragments → ESPN team slug
_SLUGS = {
    "celtics": "bos",
    "lakers": "lal",
    "clippers": "lac",
    "warriors": "gs",
    "knicks": "ny",
    "nets": "bkn",
    "bucks": "mil",
    "heat": "mia",
    "76ers": "phi",
    "sixers": "phi",
    "nuggets": "den",
    "suns": "phx",
    "mavericks": "dal",
    "mavs": "dal",
    "thunder": "okc",
    "timberwolves": "min",
    "wolves": "min",
    "pelicans": "no",
    "kings": "sac",
    "spurs": "sa",
    "rockets": "hou",
    "grizzlies": "mem",
    "blazers": "por",
    "trail blazers": "por",
    "jazz": "utah",
    "hawks": "atl",
    "hornets": "cha",
    "bulls": "chi",
    "cavaliers": "cle",
    "cavs": "cle",
    "pistons": "det",
    "pacers": "ind",
    "magic": "orl",
    "raptors": "tor",
    "wizards": "wsh",
}


def _get(path: str) -> dict:
    url = f"{BASE}/{path.lstrip('/')}"
    with httpx.Client(timeout=30.0, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else {}


def event_status(event_id: str, sport: str = "nba") -> str | None:
    """Live ESPN state for an espn-… calendar id: Final, In Progress, Scheduled, …"""
    eid = str(event_id or "")
    if eid.startswith("espn-ufc-"):
        eid = eid[9:]
        url = f"https://site.api.espn.com/apis/site/v2/sports/mma/ufc/summary?event={eid}"
    elif eid.startswith("espn-"):
        eid = eid[5:]
        if sport == "ufc":
            url = f"https://site.api.espn.com/apis/site/v2/sports/mma/ufc/summary?event={eid}"
        else:
            url = f"{BASE}/summary?event={eid}"
    else:
        return None
    if not eid:
        return None
    try:
        data = _http_json(url)
    except Exception:
        return None
    header = data.get("header") if isinstance(data.get("header"), dict) else data
    comps = header.get("competitions") if isinstance(header, dict) else None
    if not comps:
        comps = data.get("competitions")
    if not isinstance(comps, list) or not comps:
        return None
    st = (comps[0].get("status") or {}).get("type") or {}
    desc = (st.get("description") or st.get("name") or st.get("state") or "").strip()
    if st.get("completed") or (st.get("state") or "").lower() == "post":
        return desc or "Final"
    return desc or None


def slug_for(team_name: str) -> str | None:
    n = (team_name or "").lower()
    for frag, slug in _SLUGS.items():
        if frag in n:
            return slug
    return None


def fetch_nba(team_name: str, duration_min: int) -> list[dict]:
    slug = slug_for(team_name)
    if not slug:
        return []
    data = _get(f"teams/{slug}/schedule")
    now = int(datetime.now(timezone.utc).timestamp())
    dur = duration_min * 60
    out = []
    for e in data.get("events") or []:
        raw = (e.get("date") or "").replace("Z", "+00:00")
        try:
            start = int(datetime.fromisoformat(raw).timestamp())
        except ValueError:
            continue
        if start + dur < now - 3600:
            continue
        title = (e.get("name") or e.get("shortName") or "").replace(" at ", " vs ").strip()
        eid = str(e.get("id") or "")
        if not title or not eid:
            continue
        home = away = None
        comps = (e.get("competitions") or [{}])[0]
        for t in comps.get("competitors") or []:
            name = ((t.get("team") or {}).get("displayName"))
            if t.get("homeAway") == "home":
                home = name
            elif t.get("homeAway") == "away":
                away = name
        if home and away:
            title = f"{home} vs {away}"
        out.append(
            {
                "id": f"espn-{eid}",
                "sport": "nba",
                "title": title,
                "start_utc": start,
                "end_utc": start + dur,
                "home": home,
                "away": away,
                "home_id": None,
                "away_id": None,
                "status": ((e.get("status") or {}).get("type") or {}).get("description") or "",
            }
        )
    return out


def fetch_ufc(duration_min: int) -> list[dict]:
    """Monthly ESPN UFC scoreboards — cards, not every fight on the poster."""
    now = datetime.now(timezone.utc)
    dur = duration_min * 60
    now_ts = int(now.timestamp())
    y, m = now.year, now.month
    out: dict[str, dict] = {}
    for _ in range(6):
        dates = f"{y}{m:02d}"
        try:
            data = _http_json(f"https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard?dates={dates}")
        except Exception:
            data = {}
        for e in data.get("events") or []:
            raw = (e.get("date") or "").replace("Z", "+00:00")
            try:
                start = int(datetime.fromisoformat(raw).timestamp())
            except ValueError:
                continue
            if start + dur < now_ts - 3600:
                continue
            title = (e.get("name") or e.get("shortName") or "").replace(" vs. ", " vs ").strip()
            eid = str(e.get("id") or "")
            if not title or not eid:
                continue
            out[eid] = {
                "id": f"espn-ufc-{eid}",
                "sport": "ufc",
                "title": title,
                "start_utc": start,
                "end_utc": start + dur,
                "home": None,
                "away": None,
                "home_id": None,
                "away_id": None,
                "status": ((e.get("status") or {}).get("type") or {}).get("description") or "",
            }
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return sorted(out.values(), key=lambda e: e["start_utc"])


def _http_json(url: str) -> dict:
    with httpx.Client(timeout=30.0, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, dict) else {}
