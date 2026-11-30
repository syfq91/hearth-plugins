"""User-facing account-linking API for the Simkl plugin."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.core.deps import RequireUser
from app.core.errors import BadRequestError, ForbiddenError, NotFoundError
from app.core.plugins.base import PluginStatus
from app.db.models import User
from app.services.scrobbling.dispatch import enqueue_plugin_task
from hearth_simkl.client import SimklError, SimklPending
from hearth_simkl.store import SimklUserSettings, load_settings, save_settings

if TYPE_CHECKING:
    from simkl.plugin import SimklPlugin

PLUGIN_ID = "org.hearth.plugins.simkl"


class SimklStatusResponse(BaseModel):
    linked: bool


class SimklLinkStartResponse(BaseModel):
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    interval: int = Field(ge=1)
    expires_in: int = Field(ge=1)


class SimklLinkCompleteResponse(BaseModel):
    linked: bool
    pending: bool = False
    interval: int | None = Field(default=None, ge=1)


class SimklSyncResponse(BaseModel):
    queued: int


class SimklAccount(BaseModel):
    id: int | None = None
    name: str | None = None
    plan: str | None = None
    legacy: bool = False


class SimklSettings(BaseModel):
    scrobble_movies: bool = True
    scrobble_shows: bool = True
    sync_watched_marks: bool = True
    allow_rewatch: bool = False
    min_length_minutes: int = Field(default=5, ge=0, le=600)
    auto_import: bool = False
    auto_import_hours: int = Field(default=24, ge=1, le=168)


class SimklImportResponse(BaseModel):
    queued: bool
    reason: str | None = None


class SimklImportStatus(BaseModel):
    auto_import: bool
    auto_import_hours: int
    running: bool = False
    message: str | None = None
    last_import_at: str | None = None
    last_import_summary: str | None = None
    full_import_at: str | None = None
    synced_at: str | None = None
    last_auto_run_at: str | None = None


class SimklScrobbleRequest(BaseModel):
    item_id: str
    progress: float = Field(default=0.0, ge=0, le=100)


class SimklScrobbleResponse(BaseModel):
    status: str


def _plugin(request: Request) -> SimklPlugin:
    manager = getattr(request.app.state, "plugin_manager", None)
    plugin = manager.get_plugin(PLUGIN_ID) if manager is not None else None
    if plugin is None or plugin.status != PluginStatus.ACTIVE:
        raise NotFoundError("Simkl plugin is not available", code="simkl_unavailable")
    return cast("SimklPlugin", plugin)


async def _target_user(request: Request, user: RequireUser, user_id: str | None) -> str:
    """Let an administrator drive another user's Simkl account."""
    target = user_id or user.id
    if target == user.id:
        return target
    if getattr(user, "role", None) != "admin":
        raise ForbiddenError("Cannot manage another user's Simkl account")
    plugin = _plugin(request)
    async with plugin.context.sessionmaker() as session:
        if await session.get(User, target) is None:
            raise NotFoundError("User not found", code="user_not_found")
    return target


def create_simkl_router(plugin: SimklPlugin) -> APIRouter:
    """Create the router mounted by the plugin manager at app startup."""
    router = APIRouter(prefix="/api/v1/simkl", tags=["simkl"])

    @router.get("/status", response_model=SimklStatusResponse)
    async def get_status(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklStatusResponse:
        target = await _target_user(request, user, user_id)
        return SimklStatusResponse(linked=await _plugin(request).is_linked(target))

    @router.get("/account", response_model=SimklAccount)
    async def get_account(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklAccount:
        target = await _target_user(request, user, user_id)
        account = await _plugin(request).account(target)
        return SimklAccount(**(account or {}))

    @router.post("/link/start", response_model=SimklLinkStartResponse)
    async def start_link(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklLinkStartResponse:
        target = await _target_user(request, user, user_id)
        try:
            link = await _plugin(request).start_link(target)
        except SimklError as exc:
            raise BadRequestError(f"Simkl link failed: {exc}", code="simkl_link_failed") from exc
        remaining = max(1, int((link.expires_at - datetime.now(UTC)).total_seconds()))
        return SimklLinkStartResponse(
            user_code=link.user_code,
            verification_uri=link.verification_uri,
            verification_uri_complete=link.verification_uri_complete,
            interval=link.interval,
            expires_in=remaining,
        )

    @router.post("/link/complete", response_model=SimklLinkCompleteResponse)
    async def complete_link(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklLinkCompleteResponse:
        target = await _target_user(request, user, user_id)
        try:
            linked = await _plugin(request).complete_link(target)
        except SimklPending as exc:
            return SimklLinkCompleteResponse(linked=False, pending=True, interval=exc.interval)
        except SimklError as exc:
            raise BadRequestError(f"Simkl link failed: {exc}", code="simkl_link_failed") from exc
        return SimklLinkCompleteResponse(linked=linked)

    @router.post("/link/cancel", status_code=status.HTTP_204_NO_CONTENT)
    async def cancel_link(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> Response:
        target = await _target_user(request, user, user_id)
        await _plugin(request).cancel_link(target)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/link", status_code=status.HTTP_204_NO_CONTENT)
    async def unlink(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> Response:
        target = await _target_user(request, user, user_id)
        await _plugin(request).unlink(target)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/settings", response_model=SimklSettings)
    async def get_settings(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklSettings:
        target = await _target_user(request, user, user_id)
        current = await load_settings(_plugin(request).context.sessionmaker, target)
        return SimklSettings(**current.to_payload())

    @router.put("/settings", response_model=SimklSettings)
    async def put_settings(
        request: Request,
        user: RequireUser,
        body: SimklSettings,
        user_id: str | None = Query(default=None),
    ) -> SimklSettings:
        target = await _target_user(request, user, user_id)
        settings = SimklUserSettings(**body.model_dump())
        await save_settings(_plugin(request).context.sessionmaker, target, settings)
        return SimklSettings(**settings.to_payload())

    async def _queue_import(
        request: Request, user_id: str, options: dict[str, object]
    ) -> SimklImportResponse:
        plugin = _plugin(request)
        if not await plugin.is_linked(user_id):
            raise BadRequestError("Link a Simkl account first", code="simkl_not_linked")
        async with plugin.context.sessionmaker() as session:
            job = await enqueue_plugin_task(
                session,
                plugin_id=PLUGIN_ID,
                task="import",
                user_id=user_id,
                options=options,
            )
            await session.commit()
        return SimklImportResponse(
            queued=job is not None,
            reason=None if job is not None else "An import is already queued",
        )

    @router.post("/import", response_model=SimklImportResponse)
    async def import_full(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklImportResponse:
        target = await _target_user(request, user, user_id)
        return await _queue_import(request, target, {"full": True})

    @router.post("/import/reset", response_model=SimklImportResponse)
    async def import_reset(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklImportResponse:
        target = await _target_user(request, user, user_id)
        return await _queue_import(request, target, {"full": True, "reset": True})

    @router.post("/import/check", response_model=SimklImportResponse)
    async def import_check(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklImportResponse:
        target = await _target_user(request, user, user_id)
        return await _queue_import(request, target, {})

    @router.get("/import/status", response_model=SimklImportStatus)
    async def import_status(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklImportStatus:
        target = await _target_user(request, user, user_id)
        return SimklImportStatus(**await _plugin(request).import_status(target))

    @router.post("/sync", response_model=SimklSyncResponse)
    async def sync_now(
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklSyncResponse:
        target = await _target_user(request, user, user_id)
        if not await _plugin(request).is_linked(target):
            raise BadRequestError("Link a Simkl account first", code="simkl_not_linked")
        queued = await _plugin(request).queue_full_sync(target)
        return SimklSyncResponse(queued=queued)

    @router.post("/scrobble/{action}", response_model=SimklScrobbleResponse)
    async def scrobble(
        action: str,
        body: SimklScrobbleRequest,
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklScrobbleResponse:
        if action not in ("start", "pause", "stop"):
            raise NotFoundError("Unknown scrobble action", code="simkl_scrobble_action")
        target = await _target_user(request, user, user_id)
        await _plugin(request).live_scrobble(target, body.item_id, body.progress, action)
        return SimklScrobbleResponse(status=action)

    @router.post("/sync/playback", response_model=SimklScrobbleResponse)
    async def sync_playback(
        body: SimklScrobbleRequest,
        request: Request,
        user: RequireUser,
        user_id: str | None = Query(default=None),
    ) -> SimklScrobbleResponse:
        """Deprecated client route: treated as a scrobble start at 0%."""
        target = await _target_user(request, user, user_id)
        await _plugin(request).live_scrobble(target, body.item_id, 0.0, "start")
        return SimklScrobbleResponse(status="start")

    return router
