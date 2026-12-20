import base64
import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    auth_user: str = "user"
    auth_pass: str = "password"
    config_dir: Path = Path("/config")
    media_dir: Path = Path("/media")

    xtream_base_url: str = ""
    xtream_username: str = ""
    xtream_password: str = ""
    xtream_stream_ext: str = ""

    tsdb_api_key: str = "123"

    nba_pre_min: int = 10
    nba_post_min: int = 20
    nba_duration_min: int = 180
    ufc_pre_min: int = 15
    ufc_post_min: int = 30
    ufc_duration_min: int = 360

    tz: str = "UTC"

    auto_stop_enabled: int = 1
    auto_stop_early: int = 0
    auto_stop_cap_min: int = 60

    channel_failover: int = 1
    max_channel_tries: int = 4


def get_settings() -> Settings:
    return Settings()


def bundled_tsdb_key() -> str:
    """Same fallback DVarr uses: DVARR_TSDB_API_KEY, then a base64 tsdb.key file."""
    env = (os.environ.get("DVARR_TSDB_API_KEY") or "").strip()
    if env:
        return env
    for p in (Path("/config/tsdb.key"), Path("/app/tsdb.key"), Path("tsdb.key")):
        try:
            raw = p.read_text().strip()
        except OSError:
            continue
        if not raw:
            continue
        try:
            decoded = base64.b64decode(raw, validate=False).decode("utf-8").strip()
            if decoded:
                return decoded
        except Exception:
            return raw
    return ""
