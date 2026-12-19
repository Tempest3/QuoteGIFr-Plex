"""Runtime settings, read from environment variables (Unraid template fields)."""

from __future__ import annotations

import secrets
from functools import cached_property
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .pathmap import PathMap


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Storage
    config_dir: Path = Path("/config")  # appdata: database, extracted subtitles, session key
    # Disposable render/thumbnail cache. On Unraid, map to a cache-pool-only share
    # (e.g. /mnt/cache/quotegifr-cache, mover disabled). Defaults to /config/cache.
    cache_dir: Path | None = None
    tmp_dir: Path = Path("/tmp/quotegifr")  # mount a tmpfs here in Docker

    # Plex
    plex_url: str = ""
    plex_token: SecretStr = SecretStr("")
    # "plexprefix:containerprefix", semicolon-separated, e.g. "/data:/media"
    path_map: str = ""

    # Web
    public_url: str = "http://localhost:8080"
    session_secret: SecretStr = SecretStr("")
    # Skips sign-in entirely (every visitor is an admin). Local development only.
    dev_auth_bypass: bool = False
    # Only Plex accounts that own or were shared this Plex server may request access.
    require_server_access: bool = True
    # Limited users (not admins) are asked to sign in again after this many days, so changes to
    # what's shared with them in Plex (including revoked shares) reach QuoteGIFr.
    access_max_age_days: float = Field(7, gt=0)
    render_rate_per_hour: int = Field(30, ge=1)
    interactive_rate_per_min: int = Field(90, ge=1)  # frame grabs + quick previews

    # Rendering limits
    max_clip_ms: int = Field(10_000, ge=1_000, le=30_000)
    render_concurrency: int = Field(1, ge=1, le=8)
    render_timeout_s: int = Field(90, ge=10)
    # GPU decode/scale: auto (use /dev/dri if present) | vaapi | none
    hwaccel: str = Field("auto", pattern="^(auto|vaapi|none)$")
    vaapi_device: str = "/dev/dri/renderD128"
    ffmpeg_threads: int = Field(4, ge=1, le=32)  # leave cores for Plex on small CPUs

    # Cloudflare R2 publishing (optional). With all of these set, finished clips are uploaded and
    # share links point at R2_PUBLIC_BASE_URL (a custom domain on the bucket, e.g. https://gifs.example.com).
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: SecretStr = SecretStr("")
    r2_bucket: str = ""
    r2_public_base_url: str = ""
    # Stop publishing new clips past this much (the R2 free tier is 10 GB); they're served locally instead.
    r2_max_gb: float = Field(9.0, gt=0)
    # Shared secret the gifs.<domain> Worker sends with view counts (POST /api/hits/{id}). Empty = off.
    hit_key: SecretStr = SecretStr("")

    # Disk budget (local caches only; published GIFs live in R2)
    render_cache_max_mb: int = 2048
    render_cache_ttl_hours: int = 48
    thumb_cache_max_mb: int = 256
    janitor_interval_s: int = 600

    # Subtitles
    sub_langs: str = "en"  # preference order, comma-separated ISO 639-1 or 639-2 codes
    index_window: str = "02:00-06:00"  # when bulk embedded-sub extraction may run (local time)
    sync_interval_min: int = Field(30, ge=0)  # 0 disables the background Plex sync
    plex_timeout_s: int = 60

    @field_validator("r2_account_id", "r2_access_key_id", "r2_bucket", "r2_public_base_url", "r2_secret_access_key",
                     "hit_key",
                     mode="before")
    @classmethod
    def _strip(cls, v):
        # Pasted credentials often carry stray spaces; Docker/Podman env files keep them verbatim.
        return v.strip() if isinstance(v, str) else v

    @property
    def r2_enabled(self) -> bool:
        return bool(self.r2_account_id and self.r2_access_key_id and self.r2_secret_access_key.get_secret_value()
                    and self.r2_bucket and self.r2_public_base_url)

    @property
    def db_path(self) -> Path:
        return self.config_dir / "quotegifr.db"

    @property
    def cache_root(self) -> Path:
        return self.cache_dir or self.config_dir / "cache"

    @property
    def renders_dir(self) -> Path:
        return self.cache_root / "renders"

    @property
    def thumbs_dir(self) -> Path:
        return self.cache_root / "thumbs"

    @property
    def subs_dir(self) -> Path:
        return self.config_dir / "subs"

    @property
    def fonts_dir(self) -> Path:
        return Path(__file__).parent / "fonts"

    @cached_property
    def paths(self) -> PathMap:
        return PathMap.parse(self.path_map)

    @property
    def sub_lang_list(self) -> list[str]:
        return [x.strip().lower() for x in self.sub_langs.split(",") if x.strip()]

    def ensure_dirs(self) -> None:
        for d in (self.config_dir, self.renders_dir, self.thumbs_dir, self.subs_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)

    def resolved_session_secret(self) -> str:
        """Use SESSION_SECRET if set, otherwise a random key persisted in /config."""
        if self.session_secret.get_secret_value():
            return self.session_secret.get_secret_value()
        key_file = self.config_dir / "session.key"
        if key_file.exists():
            return key_file.read_text().strip()
        key = secrets.token_urlsafe(48)
        key_file.write_text(key)
        key_file.chmod(0o600)
        return key
