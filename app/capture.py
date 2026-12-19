"""Fetch via httpx (Silk Surfer-safe) and record 8s TS segments, then concat."""

from __future__ import annotations

import asyncio
import shutil
import socket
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
_stops: dict[int, asyncio.Event] = {}
_tasks: dict[int, asyncio.Task] = {}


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


def registrable(host: str) -> str:
    host = (host or "").split(":")[0].lower()
    p = [x for x in host.split(".") if x]
    return ".".join(p[-2:]) if len(p) >= 2 else host


def align_url(url: str, origin_netloc: str) -> str:
    """Keep CDN 302 paths but pin host:port to the panel (Silk Surfer NXDOMAIN names)."""
    if not origin_netloc:
        return url
    u = urlparse(url)
    origin = urlparse("http://" + origin_netloc)
    origin_host = origin.hostname or origin_netloc.split(":")[0]
    if not u.hostname:
        return url
    if u.hostname.lower() == origin_host.lower():
        if not origin.port or u.port == origin.port:
            return url
    if registrable(u.hostname) != registrable(origin_host):
        return url
    return urlunparse((u.scheme, origin_netloc, u.path, u.params, u.query, u.fragment))


def to_http(url: str) -> str:
    u = urlparse(url)
    port = u.port
    if port in (None, 443):
        port = None
    netloc = u.hostname or ""
    if port and port != 80:
        netloc = f"{netloc}:{port}"
    return urlunparse(("http", netloc, u.path, u.params, u.query, u.fragment))


def next_cdn_url(cur: str, location: str, panel_host: str) -> str | None:
    """Follow live→stream on the Location host over HTTP. Do not bounce /stream back to the panel."""
    raw = urljoin(cur, location)
    cur_p, raw_p = urlparse(cur), urlparse(raw)
    if "/live/" in cur_p.path and "/stream" in (raw_p.path or ""):
        return to_http(raw)
    if (
        cur_p.scheme == "http"
        and raw_p.scheme == "https"
        and "/stream" in (cur_p.path or "")
    ):
        return None
    return raw


def _hop_headers() -> dict[str, str]:
    # DVarr preview client sends only a player UA (VLC). Extra Origin/Referer/identity
    # encodings made Silk Surfer /stream answer 503.
    return {"User-Agent": UA}


async def _open(
    client: httpx.AsyncClient,
    url: str,
    origin_netloc: str,
    stop: asyncio.Event | None = None,
) -> httpx.Response:
    # DVarr pins CDN 302s to the FIRST request host, not a separately stored panel host.
    origin_netloc = urlparse(url).netloc or origin_netloc
    url = align_url(url, origin_netloc)
    last: Exception | None = None
    cur = url
    referer: str | None = None
    for _ in range(16):
        if stop and stop.is_set():
            raise RuntimeError("stopped by user")
        req = client.build_request("GET", cur, headers=_hop_headers())
        try:
            r = await asyncio.wait_for(
                client.send(req, stream=True, follow_redirects=False),
                timeout=20,
            )
        except httpx.ConnectError as e:
            last = e
            db.log("warn", f"open connect {redact(cur)}: {e}")
            if cur.startswith("https://"):
                referer, cur = None, to_http(cur)
                continue
            break
        except Exception as e:
            last = e
            db.log("warn", f"open {type(e).__name__} {redact(cur)}")
            break
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            nxt = urljoin(cur, r.headers["location"])
            aligned = align_url(nxt, origin_netloc)
            db.log(
                "info",
                f"redirect {r.status_code} {redact(cur)} → {redact(aligned)} "
                f"(location host {urlparse(nxt).hostname})",
            )
            # DVarr Disposes the 302 (reads the body) so the login slot is released
            # before GET /stream. Closing without draining can leave the /live
            # connection counted as still watching.
            try:
                await r.aread()
            except Exception:
                pass
            await r.aclose()
            referer = cur
            cur = aligned
            continue
        if r.status_code == 503:
            await r.aclose()
            last = httpx.HTTPStatusError(f"503 {redact(cur)}", request=req, response=r)
            db.log(
                "warn",
                "open 503 on Silk Surfer /stream — login already in use (TV/DVarr) "
                f"or CDN not ready. Retrying {redact(cur)}",
            )
            if stop:
                await _wait(stop, 6)
            else:
                await asyncio.sleep(6)
            # Fresh token: go back to the Xtream live URL rather than reusing a spent /stream query.
            if "/stream" in urlparse(cur).path and urlparse(url).path.startswith("/live/"):
                referer, cur = None, url
            continue
        if r.status_code >= 400:
            snippet = b""
            try:
                snippet = (await r.aread())[:120]
            except Exception:
                pass
            await r.aclose()
            last = httpx.HTTPStatusError(f"{r.status_code} {redact(cur)}", request=req, response=r)
            db.log("warn", f"open {r.status_code} {redact(cur)} {snippet[:80]!r}")
            break
        return r
    raise last or RuntimeError("open failed")


def _panel_ip(host: str, port: int = 443) -> str:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return infos[0][4][0]


def _pin_dns(session, host: str, ip: str) -> None:
    from curl_cffi import CurlOpt

    if host and ip:
        session.curl_options = {
            CurlOpt.RESOLVE: [f"{host}:80:{ip}", f"{host}:443:{ip}"],
        }
    else:
        session.curl_options = {}


async def _cffi_get(session, url: str, referer: str | None = None):
    from curl_cffi import CurlHttpVersion

    headers = dict(_hop_headers())
    if referer:
        headers["Referer"] = referer
    db.log("info", f"cffi GET {redact(url)}")
    return await session.get(
        url,
        allow_redirects=False,
        stream=True,
        headers=headers,
        http_version=CurlHttpVersion.V1_1,
    )


async def _cffi_loop(
    url: str,
    origin_netloc: str,
    ffmpeg_in,
    get_end: Callable[[], int],
    stop: asyncio.Event,
) -> bool:
    """Chrome TLS on /live; /stream stays on Location host over HTTP (token + Host are sanc-N)."""
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return False

    origin_netloc = urlparse(url).netloc or origin_netloc
    funnel = urlparse("http://" + origin_netloc).hostname or urlparse(url).hostname or ""
    try:
        funnel_ip = _panel_ip(funnel)
    except OSError as e:
        db.log("warn", f"cffi resolve {funnel}: {e}")
        funnel_ip = ""
    db.log("info", f"capture via curl_cffi Chrome TLS; panel {funnel} ({funnel_ip or 'dns'})")
    cur0 = url
    session = None
    for name in ("chrome131", "chrome124", "chrome120", "chrome"):
        try:
            from curl_cffi import CurlHttpVersion

            session = AsyncSession(
                impersonate=name,
                verify=False,
                headers=_hop_headers(),
                curl_options={},
                http_version=CurlHttpVersion.V1_1,
                default_headers=False,
            )
            db.log("info", f"cffi impersonate {name}")
            break
        except Exception:
            continue
    if session is None:
        return False
    async with session as s:
        while time.time() < get_end() and not stop.is_set():
            cur = cur0
            got = 0
            try:
                for _ in range(10):
                    if stop.is_set() or time.time() >= get_end():
                        break
                    referer = cur0 if "/stream" in (urlparse(cur).path or "") else None
                    host = urlparse(cur).hostname or ""
                    if host.lower() != funnel.lower():
                        _pin_dns(s, host, funnel_ip)
                    else:
                        _pin_dns(s, "", "")
                    resp = await _cffi_get(s, cur, referer=referer)
                    code = resp.status_code
                    loc = resp.headers.get("location") or resp.headers.get("Location")
                    if code in (301, 302, 303, 307, 308) and loc:
                        nxt = next_cdn_url(cur, loc, funnel)
                        raw = urljoin(cur, loc)
                        db.log(
                            "info",
                            f"cffi redirect {code} {redact(cur)} → {redact(nxt or raw)} "
                            f"(location host {urlparse(raw).hostname})",
                        )
                        try:
                            await resp.acontent()
                        except Exception:
                            pass
                        try:
                            await resp.aclose()
                        except Exception:
                            pass
                        if nxt is None:
                            db.log("warn", "cffi stop: http /stream upgraded to https")
                            break
                        cur = nxt
                        continue
                    if code == 503 or code >= 400:
                        snippet = b""
                        try:
                            snippet = await resp.acontent()
                        except Exception:
                            pass
                        try:
                            await resp.aclose()
                        except Exception:
                            pass
                        db.log("warn", f"cffi {code} {redact(cur)} {snippet[:80]!r}")
                        break
                    aiter = getattr(resp, "aiter_content", None) or getattr(resp, "aiter_bytes", None)
                    if aiter is None:
                        body = await resp.acontent()
                        if body:
                            ffmpeg_in.write(body)
                            await ffmpeg_in.drain()
                            got += len(body)
                        await resp.aclose()
                        break
                    async for chunk in aiter():
                        if time.time() >= get_end() or stop.is_set():
                            break
                        if not chunk:
                            continue
                        if got == 0 and chunk.lstrip()[:1] == b"{":
                            db.log("warn", f"cffi JSON {chunk[:80]!r}")
                            break
                        ffmpeg_in.write(chunk)
                        await ffmpeg_in.drain()
                        got += len(chunk)
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                    break
            except Exception as e:
                db.log("warn", f"cffi {type(e).__name__}: {e}")
            if got:
                db.log("info", f"cffi wrote {got} bytes")
            else:
                await _wait(stop, 4)
    return True


def _connect_to_args(origin_netloc: str) -> list[str]:
    """TCP to the panel host; keep the Location hostname as Host/SNI (sanc-12 → 761)."""
    o = urlparse("http://" + origin_netloc)
    host = o.hostname
    if not host:
        return []
    https = str(o.port or 443)
    http = str(80 if not o.port or o.port in (80, 443) else o.port)
    return [
        "--connect-to", f":443:{host}:{https}",
        "--connect-to", f":80:{host}:{http}",
    ]


async def _curl_loop(
    url: str,
    candidates: list[str],
    origin_netloc: str,
    ffmpeg_in,
    get_end: Callable[[], int],
    stop: asyncio.Event,
) -> None:
    curl = shutil.which("curl")
    if not curl:
        return
    i = 0
    while time.time() < get_end() and not stop.is_set():
        cand = candidates[i % len(candidates)]
        i += 1
        cmd = [
            curl, "-sS", "-L", "--http1.1", "-k", "--max-redirs", "10",
            "-A", UA, "-H", "Accept: */*",
            "--connect-timeout", "15", "-N",
            *(_connect_to_args(origin_netloc)),
            cand,
        ]
        db.log("info", f"curl {redact(cand)} {_connect_to_args(origin_netloc)}")
        p = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        assert p.stdout

        async def _kill():
            await stop.wait()
            if p.returncode is None:
                p.kill()

        killer = asyncio.create_task(_kill())
        got = 0
        try:
            while time.time() < get_end() and not stop.is_set():
                chunk = await asyncio.wait_for(p.stdout.read(64 * 1024), timeout=15)
                if not chunk:
                    break
                head = chunk.lstrip()[:80]
                if got == 0 and (head.startswith(b"{") or head.startswith(b"<html") or head.startswith(b"#EXT")):
                    if head.startswith(b"#EXT"):
                        db.log("warn", "curl got HLS playlist; httpx path handles HLS better")
                    else:
                        db.log("warn", f"curl non-video {head!r}")
                    p.kill()
                    break
                got += len(chunk)
                ffmpeg_in.write(chunk)
                await ffmpeg_in.drain()
        except TimeoutError:
            db.log("warn", "curl read timeout")
        except Exception as e:
            db.log("warn", f"curl pipe {type(e).__name__}")
        finally:
            killer.cancel()
            if p.returncode is None:
                p.kill()
            try:
                _, err = await asyncio.wait_for(p.communicate(), timeout=3)
            except Exception:
                err = b""
            if err:
                db.log("warn", f"curl stderr {err[-240:].decode('utf-8', 'replace').strip()}")
        if got:
            db.log("info", f"curl wrote {got} bytes")
        await _wait(stop, 4)


def _looks_hls(buf: bytes) -> bool:
    t = buf.lstrip().lstrip(b"\xef\xbb\xbf")
    return t.startswith(b"#EXT")


async def _hls_segments(
    client: httpx.AsyncClient, body: str, playlist_url: str, origin_netloc: str, stop: asyncio.Event,
):
    base = playlist_url.rsplit("/", 1)[0] + "/"
    urls = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(align_url(urljoin(base, line), origin_netloc))
    for u in urls:
        r = await _open(client, u, origin_netloc, stop)
        data = await r.aread()
        await r.aclose()
        yield data


async def record_url(
    settings: Settings, url: str, dest_dir: Path, get_end: Callable[[], int], stop: asyncio.Event,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    scratch = dest_dir / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    origin = xtream.origin_netloc(settings)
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
    sid = 0
    try:
        path = urlparse(url).path.rstrip("/")
        sid = int(path.rsplit("/", 1)[-1].split(".")[0])
    except ValueError:
        pass
    candidates = xtream.stream_url_candidates(settings, sid) if sid else [url]
    if url not in candidates:
        candidates = [url] + candidates
    working = url
    try:
        used_cffi = await _cffi_loop(working, origin, proc.stdin, get_end, stop)
        if not used_cffi:
            timeout = httpx.Timeout(connect=10.0, read=None, write=20.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout, headers=_hop_headers(), verify=False, http2=False) as client:
                while time.time() < get_end() and not stop.is_set():
                    resp = None
                    for cand in [working] + [c for c in candidates if c != working]:
                        try:
                            resp = await _open(client, cand, origin, stop)
                            if cand != working:
                                db.log("info", f"stream opened {redact(cand)}")
                                working = cand
                            break
                        except Exception as e:
                            db.log("warn", f"open failed: {e}")
                            continue
                    if resp is None:
                        await _wait(stop, 2)
                        continue
                    chunks = resp.aiter_bytes()
                    try:
                        first = await anext(chunks, b"")
                        if not first:
                            await resp.aclose()
                            await _wait(stop, 1)
                            continue
                        if _looks_hls(first[:64]):
                            parts = [first]
                            async for chunk in chunks:
                                parts.append(chunk)
                            await resp.aclose()
                            text = b"".join(parts).decode("utf-8", "replace")
                            async for seg in _hls_segments(client, text, str(resp.request.url), origin, stop):
                                if time.time() >= get_end() or stop.is_set():
                                    break
                                proc.stdin.write(seg)
                                await proc.stdin.drain()
                        else:
                            proc.stdin.write(first)
                            await proc.stdin.drain()
                            async for chunk in chunks:
                                if time.time() >= get_end() or stop.is_set():
                                    break
                                proc.stdin.write(chunk)
                                await proc.stdin.drain()
                            await resp.aclose()
                    except Exception as e:
                        db.log("warn", f"pipe stalled: {type(e).__name__}; relaunching")
                        try:
                            await resp.aclose()
                        except Exception:
                            pass
                        await _wait(stop, 2)
    except asyncio.CancelledError:
        stop.set()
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


async def run_job(settings: Settings, job_id: int, url: str, dest: Path, duration_s: int) -> None:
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
            cur = db.q("SELECT status, rec_end_utc FROM jobs WHERE id = ?", (job_id,))
            if cur and cur[0]["status"] in ("stopped", "missed", "failed", "done"):
                db.log("info", f"job {job_id} not started — already {cur[0]['status']}")
                return
            if cur and cur[0]["rec_end_utc"] and int(cur[0]["rec_end_utc"]) <= int(time.time()):
                stop.set()
            db.execute(
                "UPDATE jobs SET status=?, started_utc=? WHERE id=?",
                ("recording", int(time.time()), job_id),
            )
            db.log("info", f"job {job_id} recording {redact(url)}")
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
            except asyncio.CancelledError:
                _mark_stopped(job_id, "stopped by user")
                db.log("info", f"job {job_id} stopped")
            except Exception as e:
                stopped = stop.is_set() or "stopped" in str(e).lower()
                db.execute(
                    "UPDATE jobs SET status=?, error=?, ended_utc=? WHERE id=?",
                    ("stopped" if stopped else "failed", str(e)[:400], int(time.time()), job_id),
                )
                db.log("info" if stopped else "error", f"job {job_id} {'stopped' if stopped else 'failed'}: {e}")
    finally:
        _stops.pop(job_id, None)
        _tasks.pop(job_id, None)
