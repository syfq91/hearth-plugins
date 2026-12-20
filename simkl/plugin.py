"""Simkl plugin: per-user device linking and watch-status synchronization."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from urllib.parse import urlencode

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.errors import ConflictError, ValidationError
from app.core.plugins.base import (
    ApiAdapterPlugin,
    ExternalUrlPlugin,
    NotificationPlugin,
    PluginContext,
    ScheduledPlugin,
    ScrobblerPlugin,
    ServerEvent,
    TaskPlugin,
)
from app.core.plugins.manifest import PluginManifest
from app.db.models import Episode, Job, MediaItem, Season, Setting, UserItemState
from app.services.scrobbling.dispatch import (
    SCROBBLE_PLUGIN_JOB_TYPE,
    enqueue_plugin_task,
)
from hearth_simkl.client import (
    SimklAuthError,
    SimklClient,
    SimklError,
    SimklExpired,
)
from hearth_simkl.importer import apply_import, parse_date
from hearth_simkl.mapping import build_history_payload
from hearth_simkl.router import create_simkl_router
from hearth_simkl.scrobble import LiveScrobbler
from hearth_simkl.store import (
    IMPORT_PREFIX,
    SETTINGS_PREFIX,
    DeviceLink,
    ImportState,
    SimklToken,
    SimklUserSettings,
    delete_link,
    delete_token,
    load_import_state,
    load_link,
    load_settings,
    load_token,
    save_import_state,
    save_link,
    save_token,
)

logger = logging.getLogger("hearth.plugins.simkl")

SYNCABLE_TYPES = ("movie", "series", "season", "episode")


class _ScrobbleItem(NamedTuple):
    media_type: str
    runtime_seconds: int | None
    body: dict[str, Any]


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SimklConfig(BaseModel):
    """Administrator-owned Simkl application settings."""

    client_id: str = Field(default="", description="Simkl AUTH V2 client ID")
    client_secret: str = Field(default="", description="Simkl client secret for server apps")
    base_url: str = Field(default="https://api.simkl.com", description="Simkl API base URL")
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)


class SimklPlugin(
    ScrobblerPlugin[SimklConfig],
    ApiAdapterPlugin[SimklConfig],
    TaskPlugin[SimklConfig],
    ScheduledPlugin[SimklConfig],
    NotificationPlugin[SimklConfig],
    ExternalUrlPlugin[SimklConfig],
):
    """Sync Hearth watch state with each linked user's Simkl account."""

    poll_seconds = 300

    def __init__(self, context: PluginContext, manifest: PluginManifest) -> None:
        super().__init__(context, manifest)
        self.config = SimklConfig()
        self._client: SimklClient | None = None
        self._router: APIRouter | None = None
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._live: LiveScrobbler | None = None

    def _user_lock(self, user_id: str) -> asyncio.Lock:
        """Serialize one user's token refresh across concurrent worker jobs."""
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def apply_configuration(self, config_data: dict[str, Any]) -> None:
        self.config = SimklConfig(**config_data)
        if self._client is not None:
            self.context.logger.debug("Simkl configuration updated; client will be rebuilt")
            old_client = self._client
            self._client = None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                loop.create_task(old_client.close())
            if self._live is not None:
                self._live.client = self._get_client()

    def _get_client(self) -> SimklClient:
        if self._client is None:
            config = self.config or SimklConfig()
            self._client = SimklClient(
                client_id=config.client_id,
                client_secret=config.client_secret,
                base_url=config.base_url,
                timeout_seconds=config.timeout_seconds,
            )
        return self._client

    async def initialize(self) -> None:
        if self.config is None:
            self.apply_configuration({})
        client = self._get_client()
        if self._live is None:
            self._live = LiveScrobbler(
                self.context.sessionmaker,
                client,
                self.context.logger,
                user_lock=self._user_lock,
            )
            await self._live.start()
        else:
            self._live.client = client

    async def dispose(self) -> None:
        if self._live is not None:
            await self._live.close()
            self._live = None
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def on_event(self, event: ServerEvent) -> None:
        """Forward Hearth playback events to the live scrobbler."""
        if self._live is not None:
            await self._live.on_event(event)

    async def live_scrobble(
        self, user_id: str, item_id: str, progress: float, action: str
    ) -> None:
        """Send an explicit play/pause/stop update from an API client."""
        if self._live is None:
            await self.initialize()
        assert self._live is not None
        await self._live.handle(user_id, item_id, progress, action)

    async def account(self, user_id: str) -> dict[str, Any] | None:
        """Read the user's linked Simkl account for the Profile page."""
        if self._live is None:
            await self.initialize()
        assert self._live is not None
        return await self._live.account(user_id)

    def get_external_urls(self, item: Any) -> list[dict[str, str]]:
        """Return a Simkl deep link when the item carries a usable provider id."""
        if not self.config.client_id:
            return []
        ids = item.provider_ids if isinstance(getattr(item, "provider_ids", None), dict) else {}
        if getattr(item, "type", None) not in ("movie", "series"):
            return []
        base = self.config.base_url.rstrip("/")
        for key in ("imdb", "tmdb", "tvdb", "anidb", "anilist"):
            value = ids.get(key)
            if value not in (None, ""):
                query = urlencode(
                    {
                        "to": "Simkl",
                        "client_id": self.config.client_id,
                        key: str(value),
                    }
                )
                return [{"name": "Simkl", "url": f"{base}/redirect?{query}"}]
        return []

    def get_router(self) -> APIRouter:
        if self._router is None:
            self._router = create_simkl_router(self)
        return self._router

    async def is_linked(self, user_id: str) -> bool:
        """Return whether the user has a stored Simkl token."""
        return await load_token(self.context.sessionmaker, user_id) is not None

    async def start_link(self, user_id: str) -> DeviceLink:
        """Start a device link and persist its pending code."""
        link = await self._get_client().start_device_link()
        await save_link(self.context.sessionmaker, user_id, link)
        return link

    async def complete_link(self, user_id: str) -> bool:
        """Poll Simkl once and store the token when the user approves."""
        async with self._user_lock(user_id):
            link = await load_link(self.context.sessionmaker, user_id)
            if link is None:
                raise ValidationError("No pending Simkl link", code="simkl_link_missing")
            if link.expired:
                await delete_link(self.context.sessionmaker, user_id)
                raise ConflictError("Simkl link expired; start again", code="simkl_link_expired")

            try:
                token = await self._get_client().exchange_device(link.device_code)
            except SimklExpired as exc:
                await delete_link(self.context.sessionmaker, user_id)
                raise ConflictError(
                    "Simkl link expired; start again", code="simkl_link_expired"
                ) from exc

            await save_token(self.context.sessionmaker, user_id, token)
            await delete_link(self.context.sessionmaker, user_id)
            return True

    async def cancel_link(self, user_id: str) -> None:
        """Discard a pending device code when the user cancels login."""
        await delete_link(self.context.sessionmaker, user_id)

    async def unlink(self, user_id: str) -> None:
        """Forget all stored credentials for a user."""
        async with self._user_lock(user_id):
            token = await load_token(self.context.sessionmaker, user_id)
            if token is not None:
                try:
                    await self._get_client().revoke(token)
                except SimklError as exc:
                    self.context.logger.warning("Simkl revoke failed: %s", exc)
            await delete_token(self.context.sessionmaker, user_id)
            await delete_link(self.context.sessionmaker, user_id)

    async def now_playing(self, user_id: str, item_id: str, position_seconds: float) -> None:
        """No-op: this plugin syncs watch status, not live playback position."""
        return None

    async def scrobble(
        self,
        user_id: str,
        item_id: str,
        completed_at: datetime,
        *,
        watched: bool = True,
        source: str = "manual",
    ) -> None:
        """Add or remove one watch event on Simkl."""
        # Simkl refresh tokens rotate on use. Serializing per user keeps two
        # concurrent jobs from saving competing refreshed credentials.
        async with self._user_lock(user_id):
            token = await load_token(self.context.sessionmaker, user_id)
            if token is None:
                return

            settings = await load_settings(self.context.sessionmaker, user_id)

            item = await self._build_payload(item_id, completed_at)
            if item is None:
                self.context.logger.debug(
                    "Skipping Simkl sync for unsupported item",
                    extra={"item_id": item_id},
                )
                return

            if item.media_type == "movie" and not settings.scrobble_movies:
                return
            if item.media_type in ("series", "season", "episode") and not settings.scrobble_shows:
                return
            if source == "manual" and not settings.sync_watched_marks:
                return
            # A season or series unmark is a bulk change in Hearth. Mirroring it
            # would wipe a whole show from Simkl, so only single-item unmarks
            # are sent.
            if not watched and source == "manual" and item.media_type in ("series", "season"):
                return
            if (
                item.runtime_seconds is not None
                and item.runtime_seconds < settings.min_length_minutes * 60
            ):
                return

            try:
                await self._get_client().sync_history(
                    token,
                    item.body,
                    remove=not watched,
                    on_token_refreshed=lambda refreshed: save_token(
                        self.context.sessionmaker, user_id, refreshed
                    ),
                )
            except SimklAuthError:
                # Retrying a revoked token cannot help. Drop it so /status asks
                # the user to link again.
                await delete_token(self.context.sessionmaker, user_id)
                self.context.logger.warning(
                    "Simkl rejected stored credentials; token cleared",
                    extra={"user_id": user_id},
                )
            except SimklError as exc:
                self.context.logger.warning(
                    "Simkl sync failed: %s",
                    exc,
                    extra={"user_id": user_id, "item_id": item_id},
                )
                # Let the job worker retry transient HTTP and network failures.
                raise

    async def _build_payload(self, item_id: str, completed_at: datetime) -> _ScrobbleItem | None:
        async with self.context.sessionmaker() as session:
            item = await session.get(MediaItem, item_id)
            if item is None:
                return None
            series_item: MediaItem | None = None
            if item.type == "episode":
                episode = await session.get(Episode, item_id)
                if episode is not None:
                    series_item = await session.get(MediaItem, episode.series_id)
            elif item.type == "season":
                season = await session.get(Season, item_id)
                if season is not None:
                    series_item = await session.get(MediaItem, season.series_id)
            body = build_history_payload(item, series_item, completed_at)
            if body is None:
                return None
            return _ScrobbleItem(item.type, item.runtime_seconds, body)

    async def queue_full_sync(self, user_id: str) -> int:
        """Queue one job for every watched movie/TV item belonging to a user."""
        async with self.context.sessionmaker() as session:
            rows = (
                await session.execute(
                    select(
                        UserItemState.item_id,
                        UserItemState.last_played_at,
                        UserItemState.updated_at,
                    )
                    .join(MediaItem, MediaItem.id == UserItemState.item_id)
                    .where(
                        UserItemState.user_id == user_id,
                        UserItemState.played.is_(True),
                        MediaItem.type.in_(SYNCABLE_TYPES),
                    )
                )
            ).all()
            jobs = [
                Job(
                    type=SCROBBLE_PLUGIN_JOB_TYPE,
                    payload={
                        "plugin_id": self.manifest.id,
                        "user_id": user_id,
                        "item_id": item_id,
                        "watched": True,
                        "watched_at": (played_at or updated_at or datetime.now(UTC)).isoformat(),
                    },
                    max_attempts=3,
                )
                for item_id, played_at, updated_at in rows
            ]
            session.add_all(jobs)
            await session.commit()
            return len(jobs)

    async def run_task(
        self,
        name: str,
        user_id: str,
        options: dict[str, Any] | None = None,
    ) -> None:
        if name != "import":
            return
        options = options or {}
        await self.import_history(
            user_id,
            full=bool(options.get("full")),
            reset=bool(options.get("reset")),
            scheduled=bool(options.get("scheduled")),
        )

    async def tick(self) -> None:
        """Queue an import for users whose automatic interval has elapsed."""
        async with self.context.sessionmaker() as session:
            settings_rows = (
                await session.scalars(
                    select(Setting).where(Setting.key.startswith(SETTINGS_PREFIX))
                )
            ).all()
            import_rows = (
                await session.scalars(
                    select(Setting).where(Setting.key.startswith(IMPORT_PREFIX))
                )
            ).all()
            import_map: dict[str, ImportState] = {}
            for row in import_rows:
                uid = row.key[len(IMPORT_PREFIX) :]
                try:
                    data = json.loads(row.value)
                except (TypeError, ValueError):
                    data = None
                import_map[uid] = ImportState.from_payload(data if isinstance(data, dict) else None)

            for row in settings_rows:
                user_id = row.key[len(SETTINGS_PREFIX) :]
                try:
                    data = json.loads(row.value)
                except (TypeError, ValueError):
                    data = None
                settings = SimklUserSettings.from_payload(data if isinstance(data, dict) else None)
                if not settings.auto_import:
                    continue
                state = import_map.get(user_id, ImportState())
                last = parse_date(state.last_auto_run_at)
                interval = timedelta(hours=settings.auto_import_hours) - timedelta(minutes=5)
                if last is not None and datetime.now(UTC) - last < interval:
                    continue
                await enqueue_plugin_task(
                    session,
                    plugin_id=self.manifest.id,
                    task="import",
                    user_id=user_id,
                    options={"scheduled": True},
                )
            await session.commit()

    async def import_status(self, user_id: str) -> dict[str, Any]:
        state = await load_import_state(self.context.sessionmaker, user_id)
        settings = await load_settings(self.context.sessionmaker, user_id)
        return {
            "auto_import": settings.auto_import,
            "auto_import_hours": settings.auto_import_hours,
            "running": bool(state.running),
            "message": state.message or None,
            "last_import_at": state.last_import_at or None,
            "last_import_summary": state.last_import_summary or None,
            "full_import_at": state.full_import_at or None,
            "synced_at": state.synced_at or None,
            "last_auto_run_at": state.last_auto_run_at or None,
        }

    async def import_history(
        self,
        user_id: str,
        *,
        full: bool = False,
        reset: bool = False,
        scheduled: bool = False,
    ) -> dict[str, Any]:
        """Pull a user's Simkl history into Jellyfin-style watch state."""
        async with self._user_lock(user_id):
            token = await load_token(self.context.sessionmaker, user_id)
            if token is None:
                return {"status": "skipped", "reason": "not_linked"}

            state = await load_import_state(self.context.sessionmaker, user_id)
            if not full and not reset and not scheduled:
                last = parse_date(state.last_import_at)
                if last is not None and datetime.now(UTC) - last < timedelta(minutes=2):
                    return {"status": "skipped", "reason": "cooldown"}

            current_token = token

            async def on_refresh(refreshed: SimklToken) -> None:
                nonlocal current_token
                current_token = refreshed
                await save_token(self.context.sessionmaker, user_id, refreshed)

            api = self._get_client()
            account = state.cursor_account
            get_user_settings = getattr(api, "get_user_settings", None)
            if get_user_settings is not None:
                try:
                    user_data = await get_user_settings(current_token, on_refresh)
                    acct = user_data.get("account") if isinstance(user_data, dict) else None
                    acct_id = acct.get("id") if isinstance(acct, dict) else None
                    if acct_id not in (None, ""):
                        account = hashlib.sha256(f"simkl:{acct_id}".encode()).hexdigest()
                except SimklAuthError:
                    await delete_token(self.context.sessionmaker, user_id)
                    state = replace(
                        state,
                        last_import_summary="Simkl login expired; link again",
                        running="",
                        message="Simkl login expired; link again",
                    )
                    await save_import_state(self.context.sessionmaker, user_id, state)
                    return {"status": "unlinked"}
                except SimklError:
                    pass

            if state.cursor_account and account and state.cursor_account != account:
                full = True
            if reset or (state.cursor_account and account and state.cursor_account != account):
                state = ImportState()

            now = _iso(datetime.now(UTC))
            state = replace(
                state,
                cursor_account=account,
                running="1",
                message="Importing Simkl history...",
            )
            if scheduled:
                state = replace(state, last_auto_run_at=now)
            await save_import_state(self.context.sessionmaker, user_id, state)

            try:
                activities = await api.get_activities(current_token, on_token_refreshed=on_refresh)
                changed = full
                for field, latest in (
                    ("cursor_shows", activities.tv_shows),
                    ("cursor_anime", activities.anime),
                    ("cursor_movies", activities.movies),
                ):
                    if latest and (not getattr(state, field) or latest > getattr(state, field)):
                        changed = True

                counts: dict[str, int] = {"marked": 0, "already_played": 0}
                if changed:
                    date_from = None
                    if not full and state.synced_at:
                        watermark = parse_date(state.synced_at)
                        if watermark is not None:
                            date_from = _iso(watermark - timedelta(seconds=60))
                    items = await api.get_all_items(
                        current_token, date_from=date_from, on_token_refreshed=on_refresh
                    )
                    counts = await apply_import(self.context.sessionmaker, user_id, items)

                state = replace(
                    state,
                    synced_at=activities.all or state.synced_at,
                    full_import_at=now if full else state.full_import_at,
                    cursor_shows=activities.tv_shows or state.cursor_shows,
                    cursor_anime=activities.anime or state.cursor_anime,
                    cursor_movies=activities.movies or state.cursor_movies,
                    last_import_at=now,
                    last_import_summary=(
                        f"Marked {counts['marked']} items as played; "
                        f"{counts['already_played']} already played"
                    ),
                    running="",
                    message="",
                )
                await save_import_state(self.context.sessionmaker, user_id, state)
                return {"status": "ok", **counts}
            except SimklAuthError:
                await delete_token(self.context.sessionmaker, user_id)
                state = replace(
                    state,
                    last_import_summary="Simkl login expired; link again",
                    running="",
                    message="Simkl login expired; link again",
                )
                await save_import_state(self.context.sessionmaker, user_id, state)
                return {"status": "unlinked"}
            except SimklError as exc:
                state = replace(
                    state,
                    last_import_summary=f"Import failed: {exc}",
                    running="",
                    message=f"Import failed: {exc}",
                )
                await save_import_state(self.context.sessionmaker, user_id, state)
                raise
            except Exception:
                state = replace(
                    state,
                    running="",
                    message="Import stopped before it finished; run it again",
                )
                await save_import_state(self.context.sessionmaker, user_id, state)
                raise
