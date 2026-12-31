"""Capture live Xtream with ffmpeg opening the URL (DVarr-style), 8s TS segments, concat."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from app import db, xtream
from app.config import Settings

UA = xtream.UA
_slot = asyncio.Lock()
_stops: dict[int, asyncio.Event] = {}
_tasks: dict[int, asyncio.Task] = {}

STALL_S = 25
LADDER_RETRY_S = 60


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


def _mark_stopped(job_id: int, why: str) -> None:
    db.execute(
        "UPDATE jobs SET status=?, error=?, rec_end_utc=?, ended_utc=? WHERE id=?",
        ("stopped", why[:400], int(time.time()), int(time.time()), job_id),
    )


def reap_orphans() -> None:
    """Jobs left 'recording' after a container restart are not actually capturing."""
    now = int(time.time())
    rows = db.q("SELECT id, status FROM jobs WHERE status IN ('recording', 'queued')")
    for row in rows:
        db.execute(
            "UPDATE jobs SET status=?, error=?, ended_utc=? WHERE id=?",
            ("stopped", "interrupted by restart", now, row["id"]),
        )
        db.log("warn", f"job {row['id']} stopped — leftover {row['status']} after restart")


async def request_stop(job_id: int) -> dict:
    rows = db.q("SELECT id, status FROM jobs WHERE id = ?", (job_id,))
    if not rows:
        raise RuntimeError("job not found")
    st = rows[0]["status"]
    if st not in ("recording", "queued", "pending"):
        raise RuntimeError(f"job is {st}, not recording")
    now = int(time.time())
    db.execute("UPDATE jobs SET rec_end_utc=? WHERE id=?", (now, job_id))
    ev = _stops.get(job_id)
    task = _tasks.get(job_id)
    if ev:
        ev.set()
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=8)
        except (TimeoutError, asyncio.CancelledError):
            pass
        except Exception:
            pass
    still = db.q("SELECT status FROM jobs WHERE id = ?", (job_id,))
    if still and still[0]["status"] in ("recording", "queued", "pending"):
        _mark_stopped(job_id, "stopped by user")
    db.log("info", f"job {job_id} stopped")
    return {"ok": True, "job_id": job_id}


def redact(url: str) -> str:
    u = urlparse(url)
    parts = u.path.split("/")
    if len(parts) >= 4 and parts[1] == "live":
        parts[2] = parts[3] = "***"
    q = "…" if u.query else ""
    return urlunparse((u.scheme, u.netloc, "/".join(parts), "", q, ""))


def redact_text(s: str) -> str:
    """Strip Xtream user/pass out of ffmpeg stderr and other blobs."""
    return re.sub(r"(/live/)[^/\s]+/[^/\s]+/", r"\1***/***/", s or "")


def ffmpeg_cmd(ffmpeg: str, url: str, pattern: str) -> list[str]:
    """Same live-TS input flags as DVarr RecorderSupervisor (no content-verify)."""
    is_hls = ".m3u8" in url.lower()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
        "-user_agent", UA,
    ]
    if not is_hls:
        cmd += [
            "-reconnect", "1", "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1", "-reconnect_delay_max", "10",
        ]
    cmd += ["-rw_timeout", "15000000"]
    if not is_hls:
        cmd += ["-reconnect_at_eof", "1"]
    cmd += [
        "-fflags", "+genpts", "-analyzeduration", "10M", "-probesize", "10M",
        "-i", url,
        "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-max_muxing_queue_size", "4096",
        "-copyts",
        "-f", "segment", "-segment_time", "8", "-segment_atclocktime", "1",
        "-segment_format", "mpegts", "-strftime", "1",
        pattern,
    ]
    return cmd


async def _ffmpeg_pass(
    url: str,
    scratch: Path,
    launch: int,
    get_end: Callable[[], int],
    stop: asyncio.Event,
    ffmpeg: str,
) -> int:
    """One ffmpeg until window/stop/exit/stall. Returns new segment count."""
    before = set(scratch.glob("seg-*.ts"))
    pattern = str(scratch / f"seg-%Y%m%d-%H%M%S-L{launch:03d}.ts")
    cmd = ffmpeg_cmd(ffmpeg, url, pattern)
    db.log("info", f"ffmpeg -i {redact(url)} launch {launch}")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    err_tail = bytearray()

    async def _stderr() -> None:
        assert proc.stderr
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                err_tail.extend(chunk)
                if len(err_tail) > 4000:
                    del err_tail[:-2000]
        except Exception:
            pass

    reader = asyncio.create_task(_stderr())
    last_growth = time.time()
    last_n = 0
    try:
        while True:
            if stop.is_set() or time.time() >= get_end():
                break
            rc = proc.returncode
            if rc is not None:
                snippet = redact_text(bytes(err_tail[-400:]).decode("utf-8", "replace").strip())
                db.log("info" if rc == 0 else "warn", f"ffmpeg exit {rc} {snippet[:240]}")
                break
            n = len(set(scratch.glob("seg-*.ts")) - before)
            if n > last_n:
                last_n = n
                last_growth = time.time()
            elif time.time() - last_growth >= STALL_S:
                db.log("warn", f"ffmpeg stall — no new segment in {STALL_S}s")
                break
            await _wait(stop, 1)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=8)
            except Exception:
                proc.kill()
                try:
                    await proc.wait()
                except Exception:
                    pass
        if not reader.done():
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
    return len(set(scratch.glob("seg-*.ts")) - before)


async def record_url(
    settings: Settings,
    targets: list[tuple[int, str, str]],
    dest_dir: Path,
    get_end: Callable[[], int],
    stop: asyncio.Event,
    job_id: int | None = None,
    file_stem: str | None = None,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    scratch = dest_dir / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    if not targets:
        raise RuntimeError("no channels to try")
    launch = 0
    captured = False
    round_n = 0
    try:
        n = len(targets)
        while time.time() < get_end() and not stop.is_set():
            round_n += 1
            if round_n > 1:
                db.log("info", f"retrying {n} channel(s) — round {round_n}")
            for i, (sid, name, url) in enumerate(targets):
                if stop.is_set() or time.time() >= get_end():
                    break
                if job_id:
                    db.execute(
                        "UPDATE jobs SET stream_id=?, channel_name=? WHERE id=?",
                        (sid, name, job_id),
                    )
                db.log("info", f"channel {i + 1}/{n} {name} ({sid})")
                empty = 0
                while time.time() < get_end() and not stop.is_set():
                    launch += 1
                    wrote = await _ffmpeg_pass(url, scratch, launch, get_end, stop, ffmpeg)
                    if wrote:
                        captured = True
                        empty = 0
                        continue
                    empty += 1
                    if empty >= 2:
                        db.log("warn", f"channel {name} produced no video")
                        break
                    await _wait(stop, 2)
                if stop.is_set() or time.time() >= get_end():
                    break
            if captured or stop.is_set() or time.time() >= get_end():
                break
            left = max(0, get_end() - int(time.time()))
            wait = min(LADDER_RETRY_S, left)
            if wait <= 0:
                break
            db.log("warn", f"no video this round — trying again in {wait}s (window still open)")
            await _wait(stop, wait)
    except asyncio.CancelledError:
        stop.set()
    segs = sorted(scratch.glob("seg-*.ts"))
    stem = (file_stem or dest_dir.name).strip() or "recording"
    stem = "".join(c if c.isalnum() or c in " -_" else " " for c in stem).strip()
    stem = " ".join(stem.split())[:120] or "recording"
    out = dest_dir / f"{stem}.ts"
    if not segs:
        if stop.is_set():
            raise RuntimeError("stopped by user")
        raise RuntimeError("no segments captured")
    if len(segs) == 1:
        shutil.move(segs[0], out)
    else:
        lst = scratch / "concat.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in segs))
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(lst), "-c", "copy", str(out)],
            cwd=scratch, check=True,
        )
    shutil.rmtree(scratch, ignore_errors=True)
    return out


async def run_job(
    settings: Settings,
    job_id: int,
    targets: list[tuple[int, str, str]],
    dest: Path,
    duration_s: int,
) -> None:
    me = asyncio.current_task()
    if me:
        _tasks[job_id] = me
    try:
        if _slot.locked():
            db.execute("UPDATE jobs SET status=?, error=? WHERE id=?", ("missed", "slot busy", job_id))
            db.log("warn", f"job {job_id} missed — slot busy")
            return
        async with _slot:
            stop = asyncio.Event()
            _stops[job_id] = stop
            cur = db.q("SELECT id, status, rec_end_utc FROM jobs WHERE id = ?", (job_id,))
            if cur and cur[0]["status"] in ("stopped", "missed", "failed", "done"):
                db.log("info", f"job {job_id} not started — already {cur[0]['status']}")
                return
            if cur and cur[0]["rec_end_utc"] and int(cur[0]["rec_end_utc"]) <= int(time.time()):
                stop.set()
            db.execute(
                "UPDATE jobs SET status=?, started_utc=? WHERE id=?",
                ("recording", int(time.time()), job_id),
            )
            names = ", ".join(t[1] for t in targets)
            db.log("info", f"job {job_id} recording {names}")
            try:
                def get_end() -> int:
                    rows = db.q("SELECT rec_end_utc FROM jobs WHERE id = ?", (job_id,))
                    if rows and rows[0]["rec_end_utc"]:
                        return int(rows[0]["rec_end_utc"])
                    return int(time.time()) + duration_s

                ev = db.q(
                    """SELECT e.title, j.channel_name FROM jobs j
                       JOIN events e ON e.id = j.event_id WHERE j.id = ?""",
                    (job_id,),
                )
                stem = ""
                if ev:
                    stem = (ev[0]["title"] or ev[0]["channel_name"] or "").strip()
                path = await record_url(
                    settings, targets, dest, get_end, stop, job_id=job_id, file_stem=stem,
                )
                db.execute(
                    "UPDATE jobs SET status=?, path=?, ended_utc=? WHERE id=?",
                    ("done", str(path), int(time.time()), job_id),
                )
                db.log("info", f"job {job_id} done → {path}")
            except asyncio.CancelledError:
                _mark_stopped(job_id, "stopped by user")
                db.log("info", f"job {job_id} stopped")
            except Exception as e:
                stopped = stop.is_set() or "stopped" in str(e).lower()
                db.execute(
                    "UPDATE jobs SET status=?, error=?, ended_utc=? WHERE id=?",
                    ("stopped" if stopped else "failed", str(e)[:400], int(time.time()), job_id),
                )
                db.log(
                    "info" if stopped else "error",
                    f"job {job_id} {'stopped' if stopped else 'failed'}: {redact_text(str(e))}",
                )
    finally:
        _stops.pop(job_id, None)
        _tasks.pop(job_id, None)
