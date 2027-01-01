"""Environment-backed configuration. Secrets are read here and never logged."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    return default if value is None else value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc


def _secret(env: Mapping[str, str], name: str) -> str | None:
    """Read NAME or NAME_FILE. A file keeps the value out of the process env."""
    direct = env.get(name)
    if direct and direct.strip():
        return direct.strip()
    file_name = env.get(f"{name}_FILE")
    if file_name and file_name.strip():
        path = Path(file_name.strip())
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"cannot read {name}_FILE: {exc.strerror or exc}") from exc
        if value:
            return value
    return None


@dataclass(frozen=True)
class Config:
    data_dir: Path
    profile_dir: Path
    source: str = "paramountplus"
    profile_name: str = "SRIKANTH"
    poll_interval_seconds: int = 6 * 3600
    dry_run: bool = True
    near_end_minutes: int = 5
    binge_cap: int = 10
    collapse_ratio: float = 0.4
    collapse_min_previous: int = 4
    remote_view: bool = False
    base_url: str = "https://www.paramountplus.com/"
    page_timeout_ms: int = 45_000
    settle_seconds: float = 20.0
    pmdb_base_url: str = "https://publicmetadb.com"
    pmdb_api_key: str | None = None
    tmdb_base_url: str = "https://api.themoviedb.org/3"
    tmdb_api_key: str | None = None
    tmdb_bearer_token: str | None = None
    request_timeout_seconds: int = 30

    @property
    def db_path(self) -> Path:
        return self.data_dir / "watchbridge.db"

    @property
    def snapshot_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def socket_path(self) -> Path:
        return self.data_dir / "watchbridge.sock"

    @property
    def chromium_profile_dir(self) -> Path:
        return self.profile_dir / "chromium"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.chromium_profile_dir.mkdir(parents=True, exist_ok=True)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    values: Mapping[str, str] = os.environ if env is None else env
    data_dir = Path(_env(values, "WATCHBRIDGE_DATA_DIR", "/data"))
    profile_dir = Path(_env(values, "WATCHBRIDGE_PROFILE_DIR", "/profile"))
    interval_hours = _float(values, "WATCHBRIDGE_POLL_INTERVAL_HOURS", 6.0)
    if interval_hours <= 0:
        raise ValueError("WATCHBRIDGE_POLL_INTERVAL_HOURS must be greater than zero")
    profile_name = _env(values, "WATCHBRIDGE_PROFILE_NAME", "SRIKANTH").strip()
    if not profile_name:
        raise ValueError("WATCHBRIDGE_PROFILE_NAME must not be empty")
    near_end = _int(values, "WATCHBRIDGE_NEAR_END_MINUTES", 5)
    binge_cap = _int(values, "WATCHBRIDGE_BINGE_CAP", 10)
    collapse_min = _int(values, "WATCHBRIDGE_COLLAPSE_MIN_PREVIOUS", 4)
    if near_end < 0 or binge_cap < 1 or collapse_min < 1:
        raise ValueError("thresholds must be positive")
    collapse_ratio = _float(values, "WATCHBRIDGE_COLLAPSE_RATIO", 0.4)
    if not 0 < collapse_ratio <= 1:
        raise ValueError("WATCHBRIDGE_COLLAPSE_RATIO must be between 0 and 1")

    page_timeout_seconds = _int(values, "WATCHBRIDGE_PAGE_TIMEOUT_SECONDS", 45)
    settle_seconds = _float(values, "WATCHBRIDGE_SETTLE_SECONDS", 20.0)
    return Config(
        data_dir=data_dir,
        profile_dir=profile_dir,
        profile_name=profile_name,
        poll_interval_seconds=int(interval_hours * 3600),
        dry_run=_bool(values, "WATCHBRIDGE_DRY_RUN", True),
        near_end_minutes=near_end,
        binge_cap=binge_cap,
        collapse_ratio=collapse_ratio,
        collapse_min_previous=collapse_min,
        remote_view=_bool(values, "WATCHBRIDGE_REMOTE_VIEW", False),
        base_url=_env(values, "WATCHBRIDGE_BASE_URL", "https://www.paramountplus.com/"),
        page_timeout_ms=max(1, page_timeout_seconds) * 1000,
        settle_seconds=max(0.0, settle_seconds),
        pmdb_base_url=_env(values, "PMDB_BASE_URL", "https://publicmetadb.com").rstrip("/"),
        pmdb_api_key=_secret(values, "PMDB_API_KEY"),
        tmdb_base_url=_env(values, "TMDB_BASE_URL", "https://api.themoviedb.org/3").rstrip("/"),
        tmdb_api_key=_secret(values, "TMDB_API_KEY"),
        tmdb_bearer_token=_secret(values, "TMDB_BEARER_TOKEN"),
        request_timeout_seconds=max(1, _int(values, "WATCHBRIDGE_REQUEST_TIMEOUT_SECONDS", 30)),
    )
