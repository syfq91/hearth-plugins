"""Live playback scrobbling for Simkl.

Hearth publishes playback checkpoints on its in-process event broadcaster.
This module turns those checkpoints, plus explicit API calls, into Simkl's
``/scrobble/start``, ``/scrobble/pause`` and ``/scrobble/stop`` calls. State is
kept in memory per user: a failed call never advances the state, so the next
checkpoint retries it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugins.base import ServerEvent
from app.db.models import MediaFile, MediaItem
from hearth_simkl.client import SimklAuthError, SimklClient, SimklError, SimklToken
from hearth_simkl.mapping import build_scrobble_request, build_scrobble_request_from_file
from hearth_simkl.store import (
    SimklUserSettings,
    delete_token,
    load_settings,
    load_token,
    save_settings,
    save_token,
)

WATCHED_THRESHOLD = 80.0
REFRESH_INTERVAL = timedelta(minutes=10)
SEEK_TOLERANCE = 3.0
SEEK_HOLD = timedelta(seconds=3)
MIN_CALL_INTERVAL = timedelta(seconds=1)
DEFAULT_COOLDOWN = timedelta(seconds=60)
ACCOUNT_LOCK_COOLDOWN = timedelta(seconds=21)
MAX_COOLDOWN = timedelta(minutes=15)
MAX_STOP_WAIT = timedelta(seconds=30)
FAILURE_BACKOFF = timedelta(seconds=60)
MAX_FAILURES = 3
STOP_ATTEMPTS = 3
STOP_RETRY_DELAY = 2
STALE_AFTER = timedelta(minutes=5)
RETENTION = timedelta(hours=6)


class ScrobbleState(StrEnum):
    NOT_STARTED = "not_started"
    STARTED = "started"
    PAUSED = "paused"
    STOPPED = "stopped"


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    SKIPPED = "skipped"
    TRANSIENT = "transient"
    PERMANENT = "permanent"


def _now() -> datetime:
    return datetime.now(UTC)


def _percent(position_ms: Any, duration_ms: Any) -> float | None:
    try:
        position = float(position_ms)
        duration = float(duration_ms)
    except (TypeError, ValueError):
        return None
    if duration <= 0 or position < 0:
        return None
    return min(100.0, position / duration * 100.0)


class RateLimiter:
    """Per-user call ceiling plus server-imposed cooldowns."""

    def __init__(self, interval: timedelta) -> None:
        self.interval = interval
        self._next: dict[str, datetime] = {}

    def get_next_allowed(self, user_id: str) -> datetime | None:
        return self._next.get(user_id)

    def can_execute(self, user_id: str, now: datetime) -> bool:
        next_allowed = self._next.get(user_id)
        return next_allowed is None or now >= next_allowed

    def mark_executed(self, user_id: str, now: datetime) -> None:
        self._next[user_id] = now + self.interval

    def defer(self, user_id: str, until: datetime) -> None:
        previous = self._next.get(user_id)
        if previous is None or until > previous:
            self._next[user_id] = until

    def prune(self, now: datetime) -> None:
        self._next = {user_id: until for user_id, until in self._next.items() if until > now}


@dataclass
class SessionTracker:
    """State of one user's current playback."""

    user_id: str
    item_id: str = ""
    gate: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: ScrobbleState = ScrobbleState.NOT_STARTED
    last_event: datetime = field(default_factory=_now)
    last_success: datetime | None = None
    last_sent_progress: float | None = None
    last_progress: float | None = None
    last_event_progress: float | None = None
    seek_pending: datetime | None = None
    resolved: dict[str, Any] | None = None
    unmatched: bool = False
    failures: int = 0
    abandoned: bool = False
    next_attempt: datetime | None = None
    stopped_item_id: str | None = None

    def reset_for(self, item_id: str) -> None:
        self.item_id = item_id
        self.state = ScrobbleState.NOT_STARTED
        self.last_success = None
        self.last_sent_progress = None
        self.last_progress = None
        self.last_event_progress = None
        self.seek_pending = None
        self.resolved = None
        self.unmatched = False
        self.failures = 0
        self.abandoned = False
        self.next_attempt = None


class LiveScrobbler:
    """Translate playback checkpoints into Simkl scrobble calls."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        client: SimklClient,
        logger: logging.Logger,
        user_lock: Callable[[str], asyncio.Lock] | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.client = client
        self.logger = logger
        self._user_lock = user_lock
        self._local_locks: dict[str, asyncio.Lock] = {}
        self._trackers: dict[str, SessionTracker] = {}
        self.min_call_interval = MIN_CALL_INTERVAL
        self._limiter = RateLimiter(self.min_call_interval)
        self._stop = asyncio.Event()
        self._refresh_task: asyncio.Task[None] | None = None

    def _lock_for_user(self, user_id: str) -> asyncio.Lock:
        if self._user_lock is not None:
            return self._user_lock(user_id)
        lock = self._local_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._local_locks[user_id] = lock
        return lock

    async def start(self) -> None:
        if self._refresh_task is None:
            self._refresh_task = asyncio.create_task(self._refresh_loop())

    async def close(self) -> None:
        self._stop.set()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task
            self._refresh_task = None

    async def on_event(self, event: ServerEvent) -> None:
        """Consume a Hearth playback broadcast."""
        payload = event.payload
        user_id = str(payload.get("user_id") or "")
        item_id = str(payload.get("item_id") or "")
        if not user_id or not item_id:
            return
        state = {
            "playback.active": "playing",
            "playback.paused": "paused",
            "playback.stopped": "stopped",
        }.get(event.event_type, payload.get("state"))
        progress = _percent(payload.get("position_ms"), payload.get("duration_ms"))
        await self.handle(user_id, item_id, progress, state)

    async def handle(
        self,
        user_id: str,
        item_id: str,
        progress: float | None,
        state: str | None,
    ) -> None:
        """Process one checkpoint. ``progress`` is a percentage, 0 to 100."""
        if not user_id or not item_id:
            return
        tracker = self._tracker(user_id)
        async with tracker.gate:
            now = _now()
            if state == "stopped" and tracker.item_id != item_id:
                # A late stop can arrive after the next item started. Report it
                # on its own tracker so the new playback keeps its slot.
                if tracker.stopped_item_id == item_id:
                    return
                late = SessionTracker(user_id=user_id, item_id=item_id, last_progress=progress)
                await self._handle_stop(late, now)
                if late.state == ScrobbleState.STOPPED:
                    tracker.stopped_item_id = item_id
                self._prune()
                return
            if tracker.item_id != item_id or now - tracker.last_event > STALE_AFTER:
                if tracker.state in (ScrobbleState.STARTED, ScrobbleState.PAUSED):
                    self.logger.debug(
                        "Resetting Simkl scrobble state for user %s; playback ended without a stop",
                        user_id,
                    )
                tracker.reset_for(item_id)
            tracker.last_event = now
            if progress is not None:
                tracker.last_progress = progress

            if state == "stopped":
                await self._handle_stop(tracker, now)
                self._prune()
                return
            if state not in ("playing", "paused", None):
                return

            desired = ScrobbleState.PAUSED if state == "paused" else ScrobbleState.STARTED
            if progress is None:
                progress = tracker.last_progress
            if progress is None:
                return
            tracker.last_event_progress = progress
            if (
                tracker.state == desired
                and desired == ScrobbleState.STARTED
                and self._jumped(tracker, progress)
            ):
                if tracker.seek_pending is None:
                    tracker.seek_pending = now
            elif tracker.state == desired and desired == ScrobbleState.STARTED:
                tracker.seek_pending = None

            if tracker.state == desired:
                due_refresh = (
                    desired == ScrobbleState.STARTED
                    and tracker.last_success is not None
                    and now - tracker.last_success >= REFRESH_INTERVAL
                )
                jumped = (
                    desired == ScrobbleState.STARTED
                    and tracker.seek_pending is not None
                    and now - tracker.seek_pending >= SEEK_HOLD
                    and self._jumped(tracker, progress)
                )
                if not due_refresh and not jumped:
                    return

            if tracker.abandoned or tracker.state == ScrobbleState.STOPPED:
                return
            if tracker.next_attempt is not None and now < tracker.next_attempt:
                return
            if not self._limiter.can_execute(user_id, now):
                return
            self._limiter.mark_executed(user_id, now)

            action = "pause" if desired == ScrobbleState.PAUSED else "start"
            outcome = await self._send(tracker, action, progress)
            self._record(tracker, outcome, desired, now)

    def _tracker(self, user_id: str) -> SessionTracker:
        tracker = self._trackers.get(user_id)
        if tracker is None:
            tracker = SessionTracker(user_id=user_id)
            self._trackers[user_id] = tracker
        return tracker

    @staticmethod
    def _jumped(tracker: SessionTracker, progress: float) -> bool:
        if tracker.last_sent_progress is None:
            return False
        return abs(progress - tracker.last_sent_progress) > SEEK_TOLERANCE

    async def _handle_stop(self, tracker: SessionTracker, now: datetime) -> None:
        if tracker.state == ScrobbleState.STOPPED:
            return
        progress = tracker.last_progress or 0.0
        if progress < WATCHED_THRESHOLD:
            self.logger.info(
                "Simkl stop at %.1f%% is below the %.0f%% watched threshold; "
                "position saved instead",
                progress,
                WATCHED_THRESHOLD,
            )
        terminal = False
        for attempt in range(1, STOP_ATTEMPTS + 1):
            next_allowed = self._limiter.get_next_allowed(tracker.user_id)
            if next_allowed is not None and next_allowed > now:
                remaining = (next_allowed - now).total_seconds()
                if remaining > MAX_STOP_WAIT.total_seconds():
                    self.logger.warning(
                        "Simkl is rate-limiting user %s; stop for item %s was dropped",
                        tracker.user_id,
                        tracker.item_id,
                    )
                    break
                await asyncio.sleep(remaining)
                now = _now()
            self._limiter.mark_executed(tracker.user_id, now)
            outcome = await self._send(tracker, "stop", progress, stop=True)
            if outcome in (Outcome.SUCCEEDED, Outcome.SKIPPED, Outcome.PERMANENT):
                terminal = True
                if outcome == Outcome.PERMANENT:
                    self.logger.warning(
                        "Could not record completed Simkl playback of item %s after %d attempt(s)",
                        tracker.item_id,
                        attempt,
                    )
                break
            if attempt == STOP_ATTEMPTS:
                self.logger.warning(
                    "Could not record completed Simkl playback of item %s after %d attempt(s)",
                    tracker.item_id,
                    attempt,
                )
                break
            await asyncio.sleep(STOP_RETRY_DELAY * attempt)
            now = _now()
        if terminal:
            tracker.state = ScrobbleState.STOPPED
            tracker.stopped_item_id = tracker.item_id

    def _record(
        self, tracker: SessionTracker, outcome: Outcome, desired: ScrobbleState, now: datetime
    ) -> None:
        if outcome == Outcome.SUCCEEDED:
            tracker.state = desired
            tracker.failures = 0
            tracker.last_success = now
            tracker.last_sent_progress = tracker.last_progress
            tracker.seek_pending = None
            tracker.next_attempt = now + self.min_call_interval
        elif outcome == Outcome.TRANSIENT:
            tracker.failures += 1
            tracker.next_attempt = now + FAILURE_BACKOFF
            if tracker.failures >= MAX_FAILURES:
                tracker.abandoned = True
                self.logger.warning(
                    "Giving up on Simkl scrobbling for user %s after %d failures",
                    tracker.user_id,
                    tracker.failures,
                )
        elif outcome == Outcome.PERMANENT:
            tracker.abandoned = True

    async def _load_item(
        self, item_id: str
    ) -> tuple[MediaItem | None, MediaItem | None, str]:
        async with self.sessionmaker() as session:
            item = await session.get(MediaItem, item_id)
            if item is None:
                return None, None, ""
            series_item: MediaItem | None = None
            if item.type == "episode" and item.episode is not None:
                series_item = await session.get(MediaItem, item.episode.series_id)
            path_row = await session.scalar(
                select(MediaFile.path).where(MediaFile.item_id == item_id).limit(1)
            )
            return item, series_item, os.path.basename(path_row or "")

    async def _send(
        self,
        tracker: SessionTracker,
        action: str,
        progress: float,
        *,
        stop: bool = False,
    ) -> Outcome:
        async with self._lock_for_user(tracker.user_id):
            token = await load_token(self.sessionmaker, tracker.user_id)
            if token is None:
                return Outcome.SKIPPED
            settings = await load_settings(self.sessionmaker, tracker.user_id)
            item, series_item, file_name = await self._load_item(tracker.item_id)
            if item is None or item.type not in ("movie", "episode"):
                return Outcome.SKIPPED
            if not self._eligible(settings, item):
                return Outcome.SKIPPED

            if tracker.resolved is not None:
                request = {**tracker.resolved, "progress": min(100.0, max(0.0, float(progress)))}
            else:
                request = build_scrobble_request(item, series_item, progress)
            if request is None or tracker.unmatched:
                return Outcome.SKIPPED

            allow_rewatch = stop and settings.allow_rewatch
            current_token = token

            async def on_refresh(refreshed: SimklToken) -> None:
                nonlocal current_token
                current_token = refreshed
                await save_token(self.sessionmaker, tracker.user_id, refreshed)

            try:
                status, data, retry_after = await self.client.scrobble(
                    current_token,
                    request,
                    action,
                    allow_rewatch=allow_rewatch,
                    on_token_refreshed=on_refresh,
                )
                if status == 404:
                    found = await self.client.search_file(current_token, file_name, on_refresh)
                    resolved = build_scrobble_request_from_file(found, item.type, progress)
                    if resolved is None:
                        tracker.unmatched = True
                        return Outcome.PERMANENT
                    tracker.resolved = {k: v for k, v in resolved.items() if k != "progress"}
                    status, data, retry_after = await self.client.scrobble(
                        current_token,
                        resolved,
                        action,
                        allow_rewatch=allow_rewatch,
                        on_token_refreshed=on_refresh,
                    )
            except SimklAuthError:
                await delete_token(self.sessionmaker, tracker.user_id)
                return Outcome.PERMANENT
            except SimklError as exc:
                self.logger.warning("Simkl scrobble failed: %s", exc)
                return Outcome.TRANSIENT

        if status == 409:
            return Outcome.SUCCEEDED
        if status in (400, 429):
            cooldown = self._cooldown(status, retry_after)
            self._limiter.defer(tracker.user_id, _now() + cooldown)
            return Outcome.TRANSIENT
        if status >= 500:
            return Outcome.TRANSIENT
        if status >= 400:
            return Outcome.PERMANENT
        if data and data.get("error"):
            error = str(data["error"]).lower()
            if error == "invalid_token":
                await delete_token(self.sessionmaker, tracker.user_id)
                return Outcome.PERMANENT
            if error == "rate_limit":
                self._limiter.defer(tracker.user_id, _now() + DEFAULT_COOLDOWN)
                return Outcome.TRANSIENT
            return Outcome.PERMANENT
        if data and str(data.get("rewatch_status") or "") == "pro_required":
            await save_settings(
                self.sessionmaker,
                tracker.user_id,
                SimklUserSettings(**{**settings.to_payload(), "allow_rewatch": False}),
            )
        return Outcome.SUCCEEDED

    @staticmethod
    def _eligible(settings: SimklUserSettings, item: MediaItem) -> bool:
        if item.type == "movie" and not settings.scrobble_movies:
            return False
        if item.type == "episode" and not settings.scrobble_shows:
            return False
        if item.runtime_seconds is not None:
            return item.runtime_seconds >= settings.min_length_minutes * 60
        return True

    @staticmethod
    def _cooldown(status: int, retry_after: str | None) -> timedelta:
        if retry_after:
            try:
                return min(timedelta(seconds=float(retry_after)), MAX_COOLDOWN)
            except ValueError:
                pass
        return ACCOUNT_LOCK_COOLDOWN if status == 400 else DEFAULT_COOLDOWN

    async def account(self, user_id: str) -> dict[str, Any] | None:
        """Read the linked Simkl account for the Profile page."""
        async with self._lock_for_user(user_id):
            token = await load_token(self.sessionmaker, user_id)
            if token is None:
                return None

            async def on_refresh(refreshed: SimklToken) -> None:
                await save_token(self.sessionmaker, user_id, refreshed)

            try:
                data = await self.client.get_user_settings(token, on_refresh)
            except SimklError:
                return None
            if not data:
                return None
            account = data.get("account") if isinstance(data.get("account"), dict) else {}
            user = data.get("user") if isinstance(data.get("user"), dict) else {}
            return {
                "id": account.get("id"),
                "name": user.get("name"),
                "plan": account.get("type"),
                "legacy": False,
            }

    async def _refresh_loop(self) -> None:
        """Re-send an active start so Simkl's "now watching" does not expire."""
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
                return
            except TimeoutError:
                pass
            for tracker in list(self._trackers.values()):
                if tracker.state != ScrobbleState.STARTED or tracker.abandoned:
                    continue
                async with tracker.gate:
                    now = _now()
                    if (
                        tracker.state != ScrobbleState.STARTED
                        or tracker.abandoned
                        or tracker.last_success is None
                        or now - tracker.last_success < REFRESH_INTERVAL
                        or (tracker.next_attempt is not None and now < tracker.next_attempt)
                    ):
                        continue
                    if not self._limiter.can_execute(tracker.user_id, now):
                        continue
                    self._limiter.mark_executed(tracker.user_id, now)
                    progress = tracker.last_sent_progress or 0.0
                    try:
                        outcome = await self._send(tracker, "start", progress)
                        self._record(tracker, outcome, ScrobbleState.STARTED, now)
                    except Exception:
                        self.logger.exception(
                            "Unexpected error refreshing Simkl scrobble for user %s",
                            tracker.user_id,
                        )

    def _prune(self) -> None:
        now = _now()
        cutoff = now - RETENTION
        self._limiter.prune(now)
        self._trackers = {
            user_id: tracker
            for user_id, tracker in self._trackers.items()
            if tracker.last_event >= cutoff or tracker.gate.locked()
        }
