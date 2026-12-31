"""DVarr-style smart auto-stop: extend while the guide says still in play."""

from __future__ import annotations

import time

from app import db, espn, tsdb
from app.config import Settings

TERMINAL = {
    "ft", "aet", "ap", "match finished", "finished", "full time", "race finished",
    "cancelled", "postponed", "abandoned", "aw", "wo", "final", "game finished",
    "ended", "complete", "completed", "after over time", "aot",
}
IN_PLAY = {
    "1h", "2h", "ht", "et", "break", "p", "pt", "pen", "live", "ot", "bt",
    "1st half", "2nd half", "first half", "second half", "half time", "halftime",
    "extra time", "penalties", "penalty shootout", "q1", "q2", "q3", "q4",
    "in progress", "halftime", "end of 1st", "end of 2nd", "end of 3rd",
}
NOT_STARTED = {"ns", "not started", "tbd", "time to be defined", "scheduled"}

DECIDE_AHEAD_S = 120
EXTEND_STEP_S = 900
CONFIRM_S = 150
STALE_NS_S = 1800
POLL_S = 120

_last_poll: dict[int, int] = {}
_first_terminal: dict[int, int] = {}


def classify(status: str | None, live: bool) -> str:
    s = (status or "").strip()
    low = s.lower()
    if low in TERMINAL or low.startswith("final") or "final" in low:
        return "terminal"
    if live:
        return "in_play"
    if not s:
        return "unknown"
    if low in IN_PLAY or (len(s) >= 2 and s[0] in "QPqpinIN" and s[-1].isdigit()):
        return "in_play"
    if low in NOT_STARTED:
        return "not_started"
    return "unknown"


def tick(settings: Settings) -> None:
    if not settings.auto_stop_enabled:
        return
    now = int(time.time())
    rows = db.q(
        """SELECT j.id, j.event_id, j.rec_end_utc, j.scheduled_end_utc, e.sport, e.start_utc, e.end_utc, e.title
           FROM jobs j JOIN events e ON e.id = j.event_id
           WHERE j.status = 'recording'"""
    )
    for j in rows:
        jid = j["id"]
        rec_end = int(j["rec_end_utc"] or 0)
        scheduled = int(j["scheduled_end_utc"] or rec_end)
        if rec_end <= 0:
            continue
        if str(j["event_id"]).startswith("test-"):
            continue
        if now - _last_poll.get(jid, 0) < POLL_S:
            continue
        _last_poll[jid] = now
        try:
            eid = str(j["event_id"])
            if eid.startswith("espn-"):
                status = espn.event_status(eid, j["sport"])
                live = False
            else:
                status = tsdb.lookup_status(settings.tsdb_api_key, eid)
                live = tsdb.in_livescore(settings.tsdb_api_key, eid, j["sport"])
        except Exception as e:
            db.log("warn", f"auto-stop poll failed: {e}")
            continue
        cls = classify(status, live)
        db.log("info", f"auto-stop {j['title']}: {status or '—'} ({cls})")

        if cls == "terminal":
            _first_terminal.setdefault(jid, now)
            if now - _first_terminal[jid] < CONFIRM_S:
                continue
            new_end = now
            if new_end < rec_end:
                db.execute("UPDATE jobs SET rec_end_utc=? WHERE id=?", (new_end, jid))
                db.log("info", f"auto-stop closing {j['title']} after ESPN/guide final")
            continue
        _first_terminal.pop(jid, None)

        if now < rec_end - DECIDE_AHEAD_S:
            continue
        if cls == "not_started" and now >= int(j["start_utc"]) + STALE_NS_S:
            db.log("warn", f"auto-stop holding {j['title']} — feed still says not started")
            continue
        if cls != "in_play":
            db.log("info", f"auto-stop leaving {j['title']} on the scheduled end ({cls})")
            continue
        cap = scheduled + max(0, int(settings.auto_stop_cap_min)) * 60
        new_end = min(max(rec_end, now) + EXTEND_STEP_S, cap)
        if new_end > rec_end:
            db.execute("UPDATE jobs SET rec_end_utc=? WHERE id=?", (new_end, jid))
            db.log("info", f"auto-stop extended {j['title']} by 15 min (still {cls})")
        elif rec_end >= cap:
            db.log("warn", f"auto-stop cap reached for {j['title']}")
