# Sideline

Lightweight Docker DVR for **NBA** (Celtics) and **UFC** (full card including prelims). One Xtream login, one stream slot.

Python 3.12 + FastAPI + ffmpeg. Calendar from TheSportsDB. Capture fetches with **httpx** (HTTP/1.1, host rewrite for Silk Surfer-style CDNs) and pipes MPEG-TS into ffmpeg **8s segments**, then concatenates.

## Run

```bash
cp .env.example .env
# fill XTREAM_* , AUTH_* , TZ
docker compose up -d --build
```

UI: http://localhost:1876

Volumes: `./data/config` (SQLite) and `./data/media` (recordings). On Windows, point the media bind at your sports folder, e.g. `D:/Media/Sports:/media`.

## Behaviour

1. Follow Boston Celtics + UFC (defaults on first boot).
2. Pick **preferred channels** from an Xtream group, then **fallback groups** (NBA / NBA Teams / UFC, etc.).
3. Scheduler polls TheSportsDB every 20 minutes and starts a job at start minus pad.
4. At start: try preferred streams (need bytes in ~8s). If dead, scan fallback groups for titles that show **both teams** (or UFC event tokens).
5. Files: `NBA/Season 2026/2026-01-15 Boston Celtics vs Los Angeles Lakers/event.ts`

Overlapping games: the second job is **missed** (one slot).

## Out of scope (v1)

Live watch, second login, M3U, Plex/Jellyfin, catch-up.
