from __future__ import annotations

from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel

from app.core.deps import RequireAdmin
from app.core.errors import NotFoundError
from app.core.plugins.base import PluginStatus
from hearth_mqtt.mqtt_client import MqttError

if TYPE_CHECKING:
    from mqtt.plugin import MqttPlugin

PLUGIN_ID = "org.hearth.plugins.mqtt"


class MqttStatusResponse(BaseModel):
    connected: bool
    configured: bool
    broker_host: str
    broker_port: int
    base_topic: str
    ha_discovery_enabled: bool
    active_streams: int
    last_published_at: str | None = None
    last_error: str | None = None


class MqttRediscoverResponse(BaseModel):
    published: int


def _plugin(request: Request) -> MqttPlugin:
    manager = getattr(request.app.state, "plugin_manager", None)
    plugin = manager.get_plugin(PLUGIN_ID) if manager is not None else None
    if plugin is None or plugin.status != PluginStatus.ACTIVE:
        raise NotFoundError("MQTT plugin is not available", code="mqtt_unavailable")
    return cast("MqttPlugin", plugin)


def create_mqtt_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/mqtt", tags=["mqtt"])

    @router.get("/status", response_model=MqttStatusResponse)
    async def get_status(request: Request, _admin: RequireAdmin) -> MqttStatusResponse:
        plugin = _plugin(request)
        return MqttStatusResponse(**plugin.get_status_snapshot())

    @router.post("/rediscover", response_model=MqttRediscoverResponse)
    async def rediscover(request: Request, _admin: RequireAdmin) -> MqttRediscoverResponse:
        plugin = _plugin(request)
        if not plugin.get_status_snapshot()["connected"]:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="MQTT client is not connected",
            )
        try:
            count = await plugin.publish_discovery_and_state()
        except (MqttError, TimeoutError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Failed to publish MQTT discovery: {exc}",
            ) from exc
        return MqttRediscoverResponse(published=count)

    return router
