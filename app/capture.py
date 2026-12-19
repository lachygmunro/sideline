"""Fetch via httpx (Silk Surfer-safe) and record 8s TS segments, then concat."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

from app import db, xtream
from app.config import Settings

UA = xtream.UA
_slot = asyncio.Lock()


def registrable(host: str) -> str:
    p = [x for x in host.lower().split(".") if x]
    return ".".join(p[-2:]) if len(p) >= 2 else host.lower()


def align_url(url: str, origin_host: str) -> str:
    if not origin_host:
        return url
    u = urlparse(url)
    if not u.hostname:
        return url
    if u.hostname.lower() == origin_host.lower():
        return url
    if registrable(u.hostname) != registrable(origin_host):
        return url
    netloc = origin_host
    if u.port and u.port not in (80, 443):
        netloc = f"{origin_host}:{u.port}"
    return urlunparse((u.scheme, netloc, u.path, u.params, u.query, u.fragment))


def to_http(url: str) -> str:
    u = urlparse(url)
    port = "" if u.port in (None, 443, 80) else f":{u.port}"
    netloc = (u.hostname or "") + port
    return urlunparse(("http", netloc, u.path, u.params, u.query, u.fragment))


async def _open(client: httpx.AsyncClient, url: str, origin_host: str) -> httpx.Response:
    url = align_url(url, origin_host)
    last = None
    for attempt in (url, to_http(url) if url.startswith("https://") else None):
        if not attempt:
            continue
        cur = attempt
        for _ in range(8):
            try:
                r = await client.get(cur, follow_redirects=False)
            except httpx.ConnectError as e:
                last = e
                break
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                nxt = urljoin(cur, r.headers["location"])
                cur = align_url(nxt, origin_host)
                continue
            r.raise_for_status()
            return r
        last = last or RuntimeError("too many redirects")
    raise last or RuntimeError("open failed")


def _looks_hls(buf: bytes) -> bool:
    t = buf.lstrip().lstrip(b"\xef\xbb\xbf")
    return t.startswith(b"#EXT")


async def _hls_segments(client: httpx.AsyncClient, body: str, playlist_url: str, origin_host: str):
    base = playlist_url.rsplit("/", 1)[0] + "/"
    urls = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(align_url(urljoin(base, line), origin_host))
    for u in urls:
        r = await _open(client, u, origin_host)
        yield r.content
        await r.aclose()


async def record_url(
    settings: Settings, url: str, dest_dir: Path, get_end: Callable[[], int], stop: asyncio.Event,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    scratch = dest_dir / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    origin = xtream.origin_host(settings)
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    seg_pat = str(scratch / "seg%05d.ts")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-fflags", "+genpts+discardcorrupt",
        "-f", "mpegts", "-i", "pipe:0",
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", "8", "-segment_format", "mpegts",
        "-reset_timestamps", "1",
        seg_pat,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdin
    headers = {"User-Agent": UA}
    try:
        async with httpx.AsyncClient(timeout=None, headers=headers, verify=False, http2=False) as client:
            while time.time() < get_end() and not stop.is_set():
                try:
                    resp = await _open(client, url, origin)
                except Exception as e:
                    db.log("warn", f"open failed: {type(e).__name__}")
                    await asyncio.sleep(2)
                    continue
                first = await resp.aread()
                try:
                    if _looks_hls(first[:64]):
                        text = first.decode("utf-8", "replace")
                        leftover = b""
                        async for chunk in resp.aiter_bytes():
                            leftover += chunk
                        text += leftover.decode("utf-8", "replace")
                        await resp.aclose()
                        async for seg in _hls_segments(client, text, str(resp.url), origin):
                            if time.time() >= get_end() or stop.is_set():
                                break
                            proc.stdin.write(seg)
                            await proc.stdin.drain()
                    else:
                        proc.stdin.write(first)
                        await proc.stdin.drain()
                        async for chunk in resp.aiter_bytes():
                            if time.time() >= get_end() or stop.is_set():
                                break
                            proc.stdin.write(chunk)
                            await proc.stdin.drain()
                        await resp.aclose()
                except Exception as e:
                    db.log("warn", f"pipe stalled: {type(e).__name__}; relaunching")
                    await asyncio.sleep(2)
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=15)
        except Exception:
            proc.kill()
    segs = sorted(scratch.glob("seg*.ts"))
    out = dest_dir / "event.ts"
    if not segs:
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


async def run_job(settings: Settings, job_id: int, url: str, dest: Path, duration_s: int) -> None:
    if _slot.locked():
        db.execute("UPDATE jobs SET status=?, error=? WHERE id=?", ("missed", "slot busy", job_id))
        db.log("warn", f"job {job_id} missed — slot busy")
        return
    async with _slot:
        stop = asyncio.Event()
        db.execute(
            "UPDATE jobs SET status=?, started_utc=? WHERE id=?",
            ("recording", int(time.time()), job_id),
        )
        db.log("info", f"job {job_id} recording")
        try:
            def get_end() -> int:
                rows = db.q("SELECT rec_end_utc FROM jobs WHERE id = ?", (job_id,))
                if rows and rows[0]["rec_end_utc"]:
                    return int(rows[0]["rec_end_utc"])
                return int(time.time()) + duration_s

            path = await record_url(settings, url, dest, get_end, stop)
            db.execute(
                "UPDATE jobs SET status=?, path=?, ended_utc=? WHERE id=?",
                ("done", str(path), int(time.time()), job_id),
            )
            db.log("info", f"job {job_id} done → {path}")
        except Exception as e:
            db.execute(
                "UPDATE jobs SET status=?, error=?, ended_utc=? WHERE id=?",
                ("failed", str(e)[:400], int(time.time()), job_id),
            )
            db.log("error", f"job {job_id} failed: {e}")
