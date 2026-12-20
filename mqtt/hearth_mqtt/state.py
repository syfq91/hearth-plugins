from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Job, Library, MediaItem
from app.services.scanner.jobs import enqueue_scan

SESSION_IDLE_TIMEOUT = timedelta(seconds=95)

_TYPE_TO_KEY = {
    "movie": "movies",
    "series": "series",
    "episode": "episodes",
    "track": "tracks",
    "book": "books",
}


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_opt_int(value: Any, default: int | None) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(slots=True)
class TrackedSession:
    session_key: str
    user_id: str
    username: str
    item_id: str
    title: str
    subtitle: str | None
    item_type: str
    state: str
    play_method: str
    device_id: str
    device_name: str
    client_name: str
    position_ms: int
    duration_ms: int | None
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        progress_pct: float | None = None
        if self.duration_ms and self.duration_ms > 0:
            pct = self.position_ms / self.duration_ms * 100.0
            progress_pct = round(min(100.0, max(0.0, pct)), 1)
        return {
            "session_key": self.session_key,
            "user_id": self.user_id,
            "username": self.username,
            "item_id": self.item_id,
            "title": self.title,
            "subtitle": self.subtitle,
            "type": self.item_type,
            "state": self.state,
            "play_method": self.play_method,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "client_name": self.client_name,
            "position_ms": self.position_ms,
            "duration_ms": self.duration_ms,
            "progress_pct": progress_pct,
        }


class SessionTracker:
    """In-memory active playback tracker driven by Hearth playback events."""

    def __init__(self, idle_timeout: timedelta = SESSION_IDLE_TIMEOUT) -> None:
        self._idle_timeout = idle_timeout
        self._sessions: dict[str, TrackedSession] = {}

    def apply_event(
        self,
        event_type: str,
        data: dict[str, Any],
        now: datetime | None = None,
    ) -> None:
        if now is None:
            ts = datetime.now(UTC)
        elif now.tzinfo is None:
            ts = now.replace(tzinfo=UTC)
        else:
            ts = now.astimezone(UTC)
        session_key = str(data.get("session_key") or "").strip()
        if not session_key:
            user_id = str(data.get("user_id") or "")
            item_id = str(data.get("item_id") or "")
            device_id = str(data.get("device_id") or "")
            session_key = f"{user_id}:{item_id}:{device_id}"

        if event_type == "playback.stopped" or data.get("state") == "stopped":
            self._sessions.pop(session_key, None)
            return

        existing = self._sessions.get(session_key)
        state = str(data.get("state") or (existing.state if existing else "playing"))
        if event_type == "playback.active":
            state = "playing"
        elif event_type == "playback.paused":
            state = "paused"

        subtitle = (
            data.get("subtitle")
            if "subtitle" in data
            else (existing.subtitle if existing else None)
        )
        item_type = str(
            data.get("type") or data.get("item_type") or (existing.item_type if existing else "")
        )
        play_method = str(
            data.get("play_method") or (existing.play_method if existing else "direct_play")
        )
        position_ms = (
            _safe_int(data.get("position_ms"), existing.position_ms if existing else 0)
            if "position_ms" in data and data.get("position_ms") is not None
            else (existing.position_ms if existing else 0)
        )
        duration_ms = _safe_opt_int(
            data.get("duration_ms"),
            existing.duration_ms if existing else None,
        )

        self._sessions[session_key] = TrackedSession(
            session_key=session_key,
            user_id=str(data.get("user_id") or (existing.user_id if existing else "")),
            username=str(data.get("username") or (existing.username if existing else "")),
            item_id=str(data.get("item_id") or (existing.item_id if existing else "")),
            title=str(data.get("title") or (existing.title if existing else "")),
            subtitle=subtitle,
            item_type=item_type,
            state=state,
            play_method=play_method,
            device_id=str(data.get("device_id") or (existing.device_id if existing else "")),
            device_name=str(data.get("device_name") or (existing.device_name if existing else "")),
            client_name=str(data.get("client_name") or (existing.client_name if existing else "")),
            position_ms=position_ms,
            duration_ms=duration_ms,
            updated_at=ts,
        )

    def prune(self, now: datetime | None = None) -> None:
        cutoff = (now or datetime.now(UTC)) - self._idle_timeout
        stale = [key for key, item in self._sessions.items() if item.updated_at < cutoff]
        for key in stale:
            del self._sessions[key]

    def active_sessions(self, now: datetime | None = None) -> list[TrackedSession]:
        self.prune(now)
        return sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)

    def now_playing_payload(self, now: datetime | None = None) -> dict[str, Any]:
        sessions = self.active_sessions(now)
        if not sessions:
            return {"summary": "Idle", "active_streams": 0, "sessions": []}
        primary = sessions[0]
        summary = f"{primary.title} ({primary.state})"
        if len(sessions) > 1:
            summary = f"{summary} +{len(sessions) - 1}"
        return {
            "summary": summary[:255],
            "active_streams": len(sessions),
            **primary.to_dict(),
            "sessions": [s.to_dict() for s in sessions],
        }


async def collect_library_snapshot(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> tuple[dict[str, Any], bool, list[dict[str, Any]]]:
    """Return (library_payload, is_scanning, libraries_list)."""
    async with sessionmaker() as session:
        type_rows = (
            await session.execute(
                select(MediaItem.type, func.count(MediaItem.id)).group_by(MediaItem.type)
            )
        ).all()
        counts: dict[str, int] = {
            "movies": 0,
            "series": 0,
            "episodes": 0,
            "tracks": 0,
            "books": 0,
            "total_items": 0,
        }
        for item_type, count in type_rows:
            counts["total_items"] += int(count)
            key = _TYPE_TO_KEY.get(str(item_type))
            if key is not None:
                counts[key] += int(count)

        lib_rows = (await session.execute(select(Library).order_by(Library.name))).scalars().all()
        lib_counts_rows = (
            await session.execute(
                select(MediaItem.library_id, func.count(MediaItem.id)).group_by(
                    MediaItem.library_id
                )
            )
        ).all()
        lib_counts = {str(lib_id): int(cnt) for lib_id, cnt in lib_counts_rows}

        libraries = [
            {
                "id": lib.id,
                "name": lib.name,
                "type": lib.type,
                "item_count": lib_counts.get(lib.id, 0),
                "last_scan_at": lib.last_scan_at.isoformat() if lib.last_scan_at else None,
            }
            for lib in lib_rows
        ]

        active_scan_count = (
            await session.scalar(
                select(func.count(Job.id)).where(
                    Job.type == "scan.library",
                    Job.status.in_(("pending", "running")),
                )
            )
            or 0
        )

    payload: dict[str, Any] = {
        **counts,
        "libraries": libraries,
    }
    return payload, active_scan_count > 0, libraries


async def handle_command(
    topic: str,
    base_topic: str,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> int:
    """Handle an incoming MQTT command topic and return number of scan jobs queued."""
    prefix = f"{base_topic}/command/"
    if not topic.startswith(prefix):
        return 0
    action = topic[len(prefix) :]
    queued = 0
    async with sessionmaker() as session:
        if action == "scan_all":
            libs = (await session.execute(select(Library.id))).scalars().all()
            for lib_id in libs:
                _, created = await enqueue_scan(session, lib_id)
                if created:
                    queued += 1
        elif action.startswith("scan/"):
            lib_id = action[len("scan/") :].strip()
            if not lib_id or "/" in lib_id:
                return 0
            lib = await session.get(Library, lib_id)
            if lib is None:
                return 0
            _, created = await enqueue_scan(session, lib.id)
            if created:
                queued += 1
        if queued > 0:
            await session.commit()
    return queued
