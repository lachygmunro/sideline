from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import db, scheduler, xtream
from app.config import get_settings

security = HTTPBasic(auto_error=False)
settings = get_settings()


def require_user(creds: HTTPBasicCredentials | None = Depends(security)) -> str:
    if creds is None:
        raise HTTPException(status_code=401, detail="login required")
    u = secrets.compare_digest(creds.username, settings.auth_user)
    p = secrets.compare_digest(creds.password, settings.auth_pass)
    if not (u and p):
        raise HTTPException(status_code=401, detail="bad username or password")
    return creds.username


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    db.connect(settings.config_dir)
    db.apply_overlay(settings)
    db.log("info", "sideline started")
    from app import capture

    capture.reap_orphans()
    if not db.q("SELECT id FROM follows"):
        db.execute(
            "INSERT INTO follows (sport, team_id, team_name) VALUES (?, ?, ?)",
            ("nba", "134860", "Boston Celtics"),
        )
        db.execute(
            "INSERT INTO follows (sport, team_id, team_name) VALUES (?, ?, ?)",
            ("ufc", None, "UFC"),
        )
    task = asyncio.create_task(scheduler.loop(settings))
    yield
    scheduler.stop()
    task.cancel()


app = FastAPI(title="Sideline", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse("static/index.html")


class SettingsIn(BaseModel):
    xtream_base_url: str | None = None
    xtream_username: str | None = None
    xtream_password: str | None = None
    xtream_stream_ext: str | None = None
    tsdb_api_key: str | None = None
    nba_pre_min: int | None = None
    nba_post_min: int | None = None
    nba_duration_min: int | None = None
    ufc_pre_min: int | None = None
    ufc_post_min: int | None = None
    ufc_duration_min: int | None = None
    tz: str | None = None
    auto_stop_enabled: int | None = None
    auto_stop_early: int | None = None
    auto_stop_cap_min: int | None = None
    channel_failover: int | None = None
    max_channel_tries: int | None = None


def _public_settings() -> dict:
    return {
        "xtream_base_url": settings.xtream_base_url,
        "xtream_username": settings.xtream_username,
        "has_password": bool(settings.xtream_password),
        "xtream_stream_ext": settings.xtream_stream_ext,
        "tsdb_api_key_set": bool(settings.tsdb_api_key),
        "nba_pre_min": settings.nba_pre_min,
        "nba_post_min": settings.nba_post_min,
        "nba_duration_min": settings.nba_duration_min,
        "ufc_pre_min": settings.ufc_pre_min,
        "ufc_post_min": settings.ufc_post_min,
        "ufc_duration_min": settings.ufc_duration_min,
        "tz": settings.tz,
        "media_dir": str(settings.media_dir),
        "auto_stop_enabled": bool(settings.auto_stop_enabled),
        "auto_stop_early": bool(settings.auto_stop_early),
        "auto_stop_cap_min": settings.auto_stop_cap_min,
        "channel_failover": bool(settings.channel_failover),
        "max_channel_tries": settings.max_channel_tries,
    }


@app.get("/api/settings")
def get_cfg(_: str = Depends(require_user)):
    return _public_settings()


@app.put("/api/settings")
def put_cfg(body: SettingsIn, _: str = Depends(require_user)):
    data = body.model_dump(exclude_unset=True)
    if data.get("xtream_password") == "":
        data.pop("xtream_password")
    if data.get("tsdb_api_key") == "":
        data.pop("tsdb_api_key")
    xtream_changed = any(k.startswith("xtream_") for k in data)
    for k, v in data.items():
        if v is None:
            continue
        db.kv_set(k, str(v))
    db.apply_overlay(settings)
    if xtream_changed:
        db.execute("DELETE FROM categories_cache")
        db.execute("DELETE FROM group_cache")
    db.log("info", "settings saved")
    return _public_settings()


@app.get("/api/xtream/ping")
def xtream_ping(_: str = Depends(require_user)):
    try:
        info = xtream.auth(settings)
        ui = (info or {}).get("user_info") or {}
        allowed = ui.get("allowed_output_formats") or []
        if isinstance(allowed, str):
            allowed = [allowed]
        return {
            "ok": True,
            "status": ui.get("status"),
            "exp": ui.get("exp_date"),
            "allowed_output_formats": allowed,
        }
    except Exception as e:
        raise HTTPException(502, str(e)) from e


@app.get("/api/xtream/categories")
def xtream_cats(refresh: bool = False, _: str = Depends(require_user)):
    try:
        cats = xtream.categories(settings, force=refresh)
        return [
            {"id": str(c.get("category_id")), "name": c.get("category_name") or ""}
            for c in cats
        ]
    except Exception as e:
        raise HTTPException(502, str(e)) from e


@app.get("/api/xtream/categories/{cid}/streams")
def xtream_streams(cid: str, refresh: bool = False, _: str = Depends(require_user)):
    try:
        return xtream.streams_in_category(settings, cid, force=refresh)
    except Exception as e:
        raise HTTPException(502, str(e)) from e


@app.get("/api/guide")
def guide(stream_id: int, _: str = Depends(require_user)):
    try:
        return xtream.guide_for_stream(settings, stream_id)
    except Exception as e:
        raise HTTPException(502, str(e)) from e


class FollowIn(BaseModel):
    sport: str
    team_name: str
    team_id: str | None = None
    preferred: list[dict] = Field(default_factory=list)
    fallback_groups: list[str] = Field(default_factory=list)


@app.get("/api/follows")
def list_follows(_: str = Depends(require_user)):
    rows = db.q("SELECT * FROM follows ORDER BY id")
    out = []
    for r in rows:
        out.append(
            {
                **r,
                "preferred": db.loads(r["preferred_json"], []),
                "fallback_groups": db.loads(r["fallback_groups_json"], []),
            }
        )
    return out


@app.post("/api/follows")
def add_follow(body: FollowIn, _: str = Depends(require_user)):
    import json

    fid = db.execute(
        "INSERT INTO follows (sport, team_id, team_name, preferred_json, fallback_groups_json) VALUES (?, ?, ?, ?, ?)",
        (
            body.sport,
            body.team_id,
            body.team_name,
            json.dumps(body.preferred),
            json.dumps(body.fallback_groups),
        ),
    )
    return {"id": fid}


@app.put("/api/follows/{fid}")
def put_follow(fid: int, body: FollowIn, _: str = Depends(require_user)):
    import json

    db.execute(
        "UPDATE follows SET sport=?, team_id=?, team_name=?, preferred_json=?, fallback_groups_json=? WHERE id=?",
        (
            body.sport,
            body.team_id,
            body.team_name,
            json.dumps(body.preferred),
            json.dumps(body.fallback_groups),
            fid,
        ),
    )
    return {"ok": True}


@app.delete("/api/follows/{fid}")
def del_follow(fid: int, _: str = Depends(require_user)):
    db.execute("DELETE FROM follows WHERE id=?", (fid,))
    n = scheduler.prune_unfollowed_events()
    return {"ok": True, "removed_events": n}


@app.post("/api/calendar/refresh")
async def cal_refresh(_: str = Depends(require_user)):
    await scheduler.refresh_calendar(settings)
    rows = db.q("SELECT id FROM events")
    err = db.q("SELECT msg FROM logs WHERE level = 'error' AND msg LIKE 'calendar%' ORDER BY id DESC LIMIT 1")
    return {"ok": True, "events": len(rows), "error": err[0]["msg"] if err else None}


@app.get("/api/upcoming")
def upcoming(_: str = Depends(require_user)):
    import time

    now = int(time.time())
    rows = db.q(
        """SELECT e.id, e.sport, e.title, e.start_utc, e.end_utc, e.home, e.away,
                  j.id AS job_id, j.status, j.channel_name, j.error, j.path
           FROM events e LEFT JOIN jobs j ON j.event_id = e.id
           WHERE e.end_utc >= ?
             AND IFNULL(j.status, 'pending') NOT IN ('missed', 'done', 'failed', 'stopped')
           ORDER BY e.start_utc""",
        (now,),
    )
    out = []
    for r in rows:
        if str(r["id"]).startswith("test-"):
            out.append(r)
            continue
        if scheduler.follow_for(r):
            out.append(r)
    return out


@app.get("/api/upcoming/{eid}/match")
def preview_match(eid: str, epg: bool = True, _: str = Depends(require_user)):
    rows = db.q("SELECT * FROM events WHERE id = ?", (eid,))
    if not rows:
        raise HTTPException(404, "event not found")
    event = rows[0]
    follow = scheduler.follow_for(event)
    groups = db.loads(follow["fallback_groups_json"], []) if follow else []
    try:
        hits = scheduler.rank_candidates(settings, event, follow, use_epg=epg)
    except Exception as e:
        raise HTTPException(502, f"match preview failed: {e}") from e
    return {
        "event": event["title"],
        "follow": (follow or {}).get("team_name"),
        "epg": epg,
        "groups": len(groups),
        "start_utc": event["start_utc"],
        "candidates": hits[:25],
    }


class RecordNowIn(BaseModel):
    title: str = "Buffalo Bills at Green Bay Packers"
    duration_min: int = 5
    sport: str = "nfl"
    stream_id: int | None = None
    category_id: str | None = None
    group_name: str = "Sports | NFL"
    channel_name: str = "NFL Network"


@app.post("/api/record-now")
async def record_now(body: RecordNowIn, _: str = Depends(require_user)):
    from pathlib import Path

    from app import capture

    try:
        out = scheduler.start_now(
            settings,
            title=body.title,
            duration_min=body.duration_min,
            sport=body.sport,
            stream_id=body.stream_id,
            category_id=body.category_id,
            group_name=body.group_name,
            channel_name=body.channel_name,
        )
    except RuntimeError as e:
        raise HTTPException(409 if "slot" in str(e).lower() else 400, str(e)) from e
    asyncio.create_task(
        capture.run_job(settings, out["job_id"], out["targets"], Path(out["dest"]), out["duration_s"])
    )
    return {k: v for k, v in out.items() if k not in ("url", "targets")}


@app.post("/api/recordings/{job_id}/stop")
async def stop_recording(job_id: int, _: str = Depends(require_user)):
    from app import capture

    try:
        return await capture.request_stop(job_id)
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/recordings")
def recordings(_: str = Depends(require_user)):
    return db.q(
        """SELECT j.*, e.title, e.sport, e.start_utc
           FROM jobs j JOIN events e ON e.id = j.event_id
           WHERE j.status IN ('done', 'failed', 'missed', 'recording', 'queued', 'stopped')
           ORDER BY j.id DESC LIMIT 100"""
    )


@app.get("/api/logs")
def logs(_: str = Depends(require_user)):
    return db.q("SELECT ts, level, msg FROM logs ORDER BY id DESC LIMIT 200")


@app.exception_handler(Exception)
async def _unhandled(_req: Request, exc: Exception):
    return JSONResponse({"error": str(exc)}, status_code=500)
