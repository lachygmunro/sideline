from __future__ import annotations

import base64
import json
import time
from urllib.parse import quote, urlparse

import httpx

from app import db
from app.config import Settings

UA = "VLC/3.0.18 LibVLC/3.0.18"
CACHE_TTL = 6 * 3600


def _base(s: Settings) -> str:
    raw = (s.xtream_base_url or "").strip().rstrip("/")
    if not raw:
        raise RuntimeError("Xtream URL is not set")
    if not raw.startswith("http"):
        raw = "http://" + raw
    return raw


def _enc(s: str) -> str:
    # Same as DVarr Uri.EscapeDataString: encode / and other reserved chars in user/pass.
    return quote(s or "", safe="")


def _api(s: Settings, extra: str = "") -> str:
    return f"{_base(s)}/player_api.php?username={_enc(s.xtream_username)}&password={_enc(s.xtream_password)}{extra}"


def stream_url(s: Settings, stream_id: int, ext: str | None = None) -> str:
    u, p = _enc(s.xtream_username), _enc(s.xtream_password)
    if ext is None:
        ext = s.xtream_stream_ext or ""
    use = ext.lstrip(".").lower()
    if use in ("auto", "default"):
        use = ""
    if use:
        return f"{_base(s)}/live/{u}/{p}/{stream_id}.{use}"
    return f"{_base(s)}/live/{u}/{p}/{stream_id}"


def stream_url_candidates(s: Settings, stream_id: int) -> list[str]:
    pref = (s.xtream_stream_ext or "").lstrip(".").lower()
    if pref in ("auto", "default"):
        pref = ""
    order = [pref] if pref else []
    for ext in ("ts", "m3u8", ""):
        if ext not in order:
            order.append(ext)
    seen: list[str] = []
    for ext in order:
        url = stream_url(s, stream_id, ext)
        if url not in seen:
            seen.append(url)
    return seen


def origin_host(s: Settings) -> str:
    return urlparse(_base(s)).hostname or ""


def origin_netloc(s: Settings) -> str:
    return urlparse(_base(s)).netloc


def _client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        headers={"User-Agent": UA},
        follow_redirects=True,
        verify=False,
    )


def auth(s: Settings) -> dict:
    with _client() as c:
        r = c.get(_api(s))
        r.raise_for_status()
        return r.json()


def categories(s: Settings, force: bool = False) -> list[dict]:
    now = int(time.time())
    rows = db.q("SELECT json, fetched_utc FROM categories_cache WHERE id = 1")
    if rows and not force and now - rows[0]["fetched_utc"] < CACHE_TTL:
        return db.loads(rows[0]["json"], [])
    with _client() as c:
        r = c.get(_api(s, "&action=get_live_categories"))
        r.raise_for_status()
        data = r.json()
    if not isinstance(data, list):
        data = []
    db.execute(
        "INSERT INTO categories_cache (id, json, fetched_utc) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET json=excluded.json, fetched_utc=excluded.fetched_utc",
        (__import__("json").dumps(data), now),
    )
    return data


def streams_in_category(s: Settings, category_id: str, force: bool = False) -> list[dict]:
    now = int(time.time())
    rows = db.q("SELECT streams_json, fetched_utc FROM group_cache WHERE category_id = ?", (str(category_id),))
    if rows and not force and now - rows[0]["fetched_utc"] < CACHE_TTL:
        return db.loads(rows[0]["streams_json"], [])
    with _client() as c:
        r = c.get(_api(s, f"&action=get_live_streams&category_id={quote(str(category_id))}"))
        r.raise_for_status()
        data = r.json()
    if not isinstance(data, list):
        data = []
    slim = [
        {
            "stream_id": int(x.get("stream_id") or 0),
            "name": x.get("name") or "",
            "epg_channel_id": x.get("epg_channel_id") or "",
            "category_id": str(x.get("category_id") or category_id),
        }
        for x in data
        if x.get("stream_id")
    ]
    name = next((c["category_name"] for c in categories(s) if str(c.get("category_id")) == str(category_id)), str(category_id))
    db.execute(
        "INSERT INTO group_cache (category_id, name, streams_json, fetched_utc) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(category_id) DO UPDATE SET name=excluded.name, streams_json=excluded.streams_json, fetched_utc=excluded.fetched_utc",
        (str(category_id), name, __import__("json").dumps(slim), now),
    )
    return slim


def _b64(s: str | None) -> str:
    if not s:
        return ""
    try:
        return base64.b64decode(s).decode("utf-8", "replace").strip()
    except Exception:
        return s.strip()


def short_epg(s: Settings, stream_id: int, limit: int = 6, ttl: int = 90 * 60) -> list[dict]:
    now = int(time.time())
    rows = db.q("SELECT listings_json, fetched_utc FROM epg_cache WHERE stream_id = ?", (stream_id,))
    if rows and now - rows[0]["fetched_utc"] < ttl:
        return db.loads(rows[0]["listings_json"], [])
    with _client(timeout=8.0) as c:
        r = c.get(_api(s, f"&action=get_short_epg&stream_id={int(stream_id)}&limit={int(limit)}"))
        r.raise_for_status()
        data = r.json()
    listings = []
    if isinstance(data, dict):
        raw = data.get("epg_listings") or []
        if isinstance(raw, list):
            for x in raw:
                start = x.get("start_timestamp")
                stop = x.get("stop_timestamp")
                try:
                    start_i = int(start)
                    stop_i = int(stop) if stop is not None else start_i + 3600
                except (TypeError, ValueError):
                    continue
                listings.append({"title": _b64(x.get("title")), "start": start_i, "stop": stop_i})
    db.execute(
        "INSERT INTO epg_cache (stream_id, listings_json, fetched_utc) VALUES (?, ?, ?) "
        "ON CONFLICT(stream_id) DO UPDATE SET listings_json=excluded.listings_json, fetched_utc=excluded.fetched_utc",
        (stream_id, json.dumps(listings), now),
    )
    return listings


def _listing_at(listings: list[dict], when_utc: int) -> dict | None:
    for x in listings:
        if x["start"] <= when_utc < x["stop"]:
            return x
    return None


def _listing_next(listings: list[dict], when_utc: int) -> dict | None:
    later = [x for x in listings if x["start"] > when_utc]
    later.sort(key=lambda x: x["start"])
    return later[0] if later else None


def guide_for_category(s: Settings, category_id: str) -> dict:
    """Channel names + now/next EPG. player_api only — does not open a live stream."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    streams = streams_in_category(s, str(category_id))
    now = int(time.time())
    epg_ids = [int(x["stream_id"]) for x in streams if x.get("epg_channel_id")]
    if len(epg_ids) < 8:
        epg_ids = [int(x["stream_id"]) for x in streams]
    listings_by: dict[int, list] = {}

    def fetch(sid: int) -> tuple[int, list]:
        try:
            return sid, short_epg(s, sid, limit=4, ttl=20 * 60)
        except Exception:
            return sid, []

    if epg_ids:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(fetch, sid) for sid in epg_ids]
            for fut in as_completed(futs):
                sid, listings = fut.result()
                listings_by[sid] = listings
    rows = []
    for ch in streams:
        sid = int(ch["stream_id"])
        listings = listings_by.get(sid) or []
        cur = _listing_at(listings, now)
        nxt = _listing_next(listings, now)
        rows.append(
            {
                "stream_id": sid,
                "name": ch.get("name") or str(sid),
                "now": cur,
                "next": nxt,
            }
        )
    name = next(
        (c.get("category_name") for c in categories(s) if str(c.get("category_id")) == str(category_id)),
        str(category_id),
    )
    return {"category_id": str(category_id), "name": name or str(category_id), "now_utc": now, "channels": rows}


def epg_titles_at(s: Settings, stream_ids: list[int], when_utc: int) -> dict[int, str]:
    """Fetch current/near titles for many streams in parallel. Never opens a live URL."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    out: dict[int, str] = {}
    ids = list(dict.fromkeys(int(i) for i in stream_ids if i))
    if not ids:
        return out

    def one(sid: int) -> tuple[int, str]:
        return sid, epg_title_at(s, sid, when_utc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(one, sid) for sid in ids]
        for fut in as_completed(futs):
            try:
                sid, title = fut.result()
            except Exception:
                continue
            if title:
                out[sid] = title
    return out


def epg_title_at(s: Settings, stream_id: int, when_utc: int) -> str:
    try:
        listings = short_epg(s, stream_id)
    except Exception:
        return ""
    for x in listings:
        if x["start"] <= when_utc < x["stop"]:
            return x["title"]
    near = [x for x in listings if abs(x["start"] - when_utc) < 3 * 3600]
    return near[0]["title"] if near else (listings[0]["title"] if listings else "")
