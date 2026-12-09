"""Configuration, read from the environment.

Secrets never live in the repository. The real values come from an env file
*outside* the repository (on the server ``/etc/better-ride.env``, chmod 600);
locally a git-ignored ``.env``. The path can be redirected with
``BETTER_RIDE_ENV_FILE`` so tests never touch real secret or system files.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_FILE_VAR = "BETTER_RIDE_ENV_FILE"


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` env file. Missing file -> empty dict.

    Lines that are blank or start with ``#`` are ignored. Values are taken
    verbatim (no quote stripping beyond a single surrounding pair), so that
    hashes and keys are not mangled.
    """
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _read(file_values: dict[str, str], name: str, default: str | None = None) -> str | None:
    """Environment variable wins over the env file wins over the default."""
    if name in os.environ:
        return os.environ[name]
    if name in file_values:
        return file_values[name]
    return default


@dataclass(frozen=True, slots=True)
class Settings:
    """All runtime configuration in one immutable place."""

    database_url: str
    hapi_base_url: str
    hapi_access_id: str | None
    hapi_stop_ext_ids: tuple[str, ...]
    ev_report_url: str | None
    trip_day_retention_days: int
    app_password_hash: str | None
    session_secret: str
    login_max_attempts: int
    login_lockout_seconds: int
    log_level: str

    @property
    def hapi_configured(self) -> bool:
        return bool(self.hapi_access_id)

    @property
    def ev_report_configured(self) -> bool:
        return bool(self.ev_report_url)


def load_settings() -> Settings:
    """Build :class:`Settings` from the environment and the optional env file."""
    env_file = os.environ.get(ENV_FILE_VAR)
    file_values = load_env_file(Path(env_file)) if env_file else {}

    database_url = _read(
        file_values,
        "DATABASE_URL",
        "postgresql://better_ride:better_ride@localhost:5432/better_ride",
    )
    assert database_url is not None  # default provided above

    return Settings(
        database_url=database_url,
        hapi_base_url=_read(file_values, "RMV_HAPI_BASE_URL", "https://www.rmv.de/hapi") or "",
        hapi_access_id=_read(file_values, "RMV_HAPI_ACCESS_ID"),
        hapi_stop_ext_ids=tuple(
            part.strip()
            for part in (_read(file_values, "RMV_HAPI_STOP_EXT_IDS", "") or "").split(",")
            if part.strip()
        ),
        ev_report_url=_read(file_values, "EV_REPORT_URL") or None,
        trip_day_retention_days=int(_read(file_values, "TRIP_DAY_RETENTION_DAYS", "91") or "91"),
        app_password_hash=_read(file_values, "APP_PASSWORD_HASH"),
        session_secret=_read(file_values, "SESSION_SECRET", "dev-insecure-change-me") or "",
        login_max_attempts=int(_read(file_values, "LOGIN_MAX_ATTEMPTS", "5") or "5"),
        login_lockout_seconds=int(_read(file_values, "LOGIN_LOCKOUT_SECONDS", "300") or "300"),
        log_level=_read(file_values, "LOG_LEVEL", "INFO") or "INFO",
    )
