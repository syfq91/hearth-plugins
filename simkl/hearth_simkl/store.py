"""Per-user Simkl credentials stored in the application settings table.

Keys are intentionally outside the ``plugin.`` prefix so they never surface as
plugin configuration through the management API.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Setting

TOKEN_PREFIX = "simkl.token."
LINK_PREFIX = "simkl.link."
SETTINGS_PREFIX = "simkl.settings."
IMPORT_PREFIX = "simkl.import."

# Simkl grants seven-day access tokens; renew a day early so an offline server
# still has a usable token when it comes back.
DEFAULT_ACCESS_LIFETIME_SECONDS = 604800
REFRESH_SKEW_SECONDS = 24 * 3600


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


@dataclass(frozen=True)
class SimklToken:
    """A linked user's Simkl OAuth credentials."""

    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    scope: str | None = None

    @classmethod
    def from_response(cls, data: dict[str, Any]) -> SimklToken | None:
        """Build credentials from an OAuth token response."""
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            return None
        expires_at = _parse_time(data.get("expires_at"))
        expires_in = data.get("expires_in")
        if expires_at is None:
            lifetime = (
                float(expires_in)
                if isinstance(expires_in, (int, float))
                else float(DEFAULT_ACCESS_LIFETIME_SECONDS)
            )
            expires_at = datetime.now(UTC) + timedelta(seconds=lifetime)
        refresh_token = data.get("refresh_token")
        return cls(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            expires_at=expires_at,
            scope=data.get("scope") if isinstance(data.get("scope"), str) else None,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "scope": self.scope,
        }

    @property
    def needs_refresh(self) -> bool:
        """True when a refresh token exists and the access token is near expiry."""
        if not self.refresh_token or self.expires_at is None:
            return False
        return self.expires_at <= datetime.now(UTC) + timedelta(seconds=REFRESH_SKEW_SECONDS)


@dataclass(frozen=True)
class DeviceLink:
    """Pending AUTH V2 device authorization for one user."""

    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    expires_at: datetime
    interval: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "device_code": self.device_code,
            "user_code": self.user_code,
            "verification_uri": self.verification_uri,
            "verification_uri_complete": self.verification_uri_complete,
            "expires_at": self.expires_at.isoformat(),
            "interval": self.interval,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> DeviceLink | None:
        try:
            device_code = str(data["device_code"])
            user_code = str(data["user_code"])
            expires_at = _parse_time(data["expires_at"])
            if not device_code or not user_code or expires_at is None:
                return None
            interval = int(data.get("interval", 5))
        except (KeyError, TypeError, ValueError):
            return None
        complete = data.get("verification_uri_complete")
        return cls(
            device_code=device_code,
            user_code=user_code,
            verification_uri=str(data.get("verification_uri") or "https://simkl.com/pin"),
            verification_uri_complete=str(complete) if complete else None,
            expires_at=expires_at,
            interval=max(1, interval),
        )

    @property
    def expired(self) -> bool:
        return self.expires_at <= datetime.now(UTC)


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_minutes(value: Any, default: int) -> int:
    try:
        return max(0, min(600, int(value)))
    except (TypeError, ValueError):
        return default


def _as_hours(value: Any, default: int) -> int:
    try:
        return max(1, min(168, int(value)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class SimklUserSettings:
    """Per-user mirroring preferences, stored outside plugin config."""

    scrobble_movies: bool = True
    scrobble_shows: bool = True
    sync_watched_marks: bool = True
    allow_rewatch: bool = False
    min_length_minutes: int = 5
    auto_import: bool = False
    auto_import_hours: int = 24

    @classmethod
    def from_payload(cls, data: dict[str, Any] | None) -> SimklUserSettings:
        data = data or {}
        return cls(
            scrobble_movies=_as_bool(data.get("scrobble_movies"), True),
            scrobble_shows=_as_bool(data.get("scrobble_shows"), True),
            sync_watched_marks=_as_bool(data.get("sync_watched_marks"), True),
            allow_rewatch=_as_bool(data.get("allow_rewatch"), False),
            min_length_minutes=_as_minutes(data.get("min_length_minutes"), 5),
            auto_import=_as_bool(data.get("auto_import"), False),
            auto_import_hours=_as_hours(data.get("auto_import_hours"), 24),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "scrobble_movies": self.scrobble_movies,
            "scrobble_shows": self.scrobble_shows,
            "sync_watched_marks": self.sync_watched_marks,
            "allow_rewatch": self.allow_rewatch,
            "min_length_minutes": self.min_length_minutes,
            "auto_import": self.auto_import,
            "auto_import_hours": self.auto_import_hours,
        }


async def _read(sessionmaker: async_sessionmaker[AsyncSession], key: str) -> dict[str, Any] | None:
    async with sessionmaker() as session:
        row = await session.get(Setting, key)
        if row is None:
            return None
        try:
            data = json.loads(row.value)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None


async def _write(
    sessionmaker: async_sessionmaker[AsyncSession], key: str, data: dict[str, Any]
) -> None:
    async with sessionmaker() as session:
        row = await session.get(Setting, key)
        encoded = json.dumps(data)
        if row is None:
            session.add(Setting(key=key, value=encoded))
        else:
            row.value = encoded
        await session.commit()


async def _delete(sessionmaker: async_sessionmaker[AsyncSession], key: str) -> None:
    async with sessionmaker() as session:
        row = await session.get(Setting, key)
        if row is not None:
            await session.delete(row)
            await session.commit()


async def load_token(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str
) -> SimklToken | None:
    data = await _read(sessionmaker, f"{TOKEN_PREFIX}{user_id}")
    if not data:
        return None
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return None
    return SimklToken(
        access_token=access_token,
        refresh_token=data.get("refresh_token")
        if isinstance(data.get("refresh_token"), str)
        else None,
        expires_at=_parse_time(data.get("expires_at")),
        scope=data.get("scope") if isinstance(data.get("scope"), str) else None,
    )


async def save_token(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str, token: SimklToken
) -> None:
    await _write(sessionmaker, f"{TOKEN_PREFIX}{user_id}", token.to_payload())


async def delete_token(sessionmaker: async_sessionmaker[AsyncSession], user_id: str) -> None:
    await _delete(sessionmaker, f"{TOKEN_PREFIX}{user_id}")


async def load_link(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str
) -> DeviceLink | None:
    data = await _read(sessionmaker, f"{LINK_PREFIX}{user_id}")
    return DeviceLink.from_payload(data) if data else None


async def save_link(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str, link: DeviceLink
) -> None:
    await _write(sessionmaker, f"{LINK_PREFIX}{user_id}", link.to_payload())


async def delete_link(sessionmaker: async_sessionmaker[AsyncSession], user_id: str) -> None:
    await _delete(sessionmaker, f"{LINK_PREFIX}{user_id}")


async def load_settings(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str
) -> SimklUserSettings:
    return SimklUserSettings.from_payload(await _read(sessionmaker, f"{SETTINGS_PREFIX}{user_id}"))


async def save_settings(
    sessionmaker: async_sessionmaker[AsyncSession],
    user_id: str,
    settings: SimklUserSettings,
) -> None:
    await _write(sessionmaker, f"{SETTINGS_PREFIX}{user_id}", settings.to_payload())


async def delete_settings(sessionmaker: async_sessionmaker[AsyncSession], user_id: str) -> None:
    await _delete(sessionmaker, f"{SETTINGS_PREFIX}{user_id}")


@dataclass(frozen=True)
class ImportState:
    """Per-user import cursors and last result, stored outside plugin config."""

    last_import_at: str = ""
    last_import_summary: str = ""
    full_import_at: str = ""
    synced_at: str = ""
    last_auto_run_at: str = ""
    cursor_shows: str = ""
    cursor_anime: str = ""
    cursor_movies: str = ""
    cursor_account: str = ""
    running: str = ""
    message: str = ""

    @classmethod
    def from_payload(cls, data: dict[str, Any] | None) -> ImportState:
        data = data or {}
        fields = (
            "last_import_at",
            "last_import_summary",
            "full_import_at",
            "synced_at",
            "last_auto_run_at",
            "cursor_shows",
            "cursor_anime",
            "cursor_movies",
            "cursor_account",
            "running",
            "message",
        )
        return cls(**{key: str(data.get(key) or "") for key in fields})

    def to_payload(self) -> dict[str, Any]:
        return {
            "last_import_at": self.last_import_at,
            "last_import_summary": self.last_import_summary,
            "full_import_at": self.full_import_at,
            "synced_at": self.synced_at,
            "last_auto_run_at": self.last_auto_run_at,
            "cursor_shows": self.cursor_shows,
            "cursor_anime": self.cursor_anime,
            "cursor_movies": self.cursor_movies,
            "cursor_account": self.cursor_account,
            "running": self.running,
            "message": self.message,
        }


async def load_import_state(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str
) -> ImportState:
    return ImportState.from_payload(await _read(sessionmaker, f"{IMPORT_PREFIX}{user_id}"))


async def save_import_state(
    sessionmaker: async_sessionmaker[AsyncSession], user_id: str, state: ImportState
) -> None:
    await _write(sessionmaker, f"{IMPORT_PREFIX}{user_id}", state.to_payload())


async def delete_import_state(sessionmaker: async_sessionmaker[AsyncSession], user_id: str) -> None:
    await _delete(sessionmaker, f"{IMPORT_PREFIX}{user_id}")
