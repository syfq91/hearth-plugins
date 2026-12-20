from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter

from app import __version__ as HEARTH_VERSION
from app.core.plugins.base import (
    ApiAdapterPlugin,
    NotificationPlugin,
    PluginContext,
    ServerEvent,
)
from app.core.plugins.manifest import PluginManifest
from app.services.events import get_broadcaster
from hearth_mqtt.config import MqttConfig, sanitize_object_id
from hearth_mqtt.discovery import build_discovery_messages
from hearth_mqtt.mqtt_client import AsyncMqttClient, MqttClientOptions, MqttError
from hearth_mqtt.router import create_mqtt_router
from hearth_mqtt.state import SessionTracker, collect_library_snapshot, handle_command


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), default=str)


class MqttPlugin(
    NotificationPlugin[MqttConfig],
    ApiAdapterPlugin[MqttConfig],
):
    """Publishes Hearth events and telemetry to MQTT with Home Assistant auto-discovery."""

    def __init__(self, context: PluginContext, manifest: PluginManifest) -> None:
        super().__init__(context, manifest)
        self.config: MqttConfig = MqttConfig()
        self._client: AsyncMqttClient | None = None
        self._router: APIRouter | None = None
        self._node_id: str = "hearth"
        self._sessions = SessionTracker()
        self._last_scan: dict[str, Any] | None = None
        self._last_published_at: str | None = None
        self._is_scanning: bool = False
        self._published_discovery_topics: set[str] = set()
        self._poll_task: asyncio.Task[None] | None = None
        self._broadcaster_task: asyncio.Task[None] | None = None
        self._reconfigure_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._progress_sent_at: dict[str, float] = {}
        self._initialized = False

    def _derive_node_id(self) -> str:
        return sanitize_object_id(self.config.base_topic or self.config.client_id or "hearth")

    def _discovery_state_file(self):
        return self.context.data_dir / "discovery_topics.json"

    def _load_published_discovery_topics(self) -> set[str]:
        state_file = self._discovery_state_file()
        try:
            if state_file.is_file():
                raw = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return {item for item in raw if isinstance(item, str) and item}
        except (OSError, ValueError) as exc:
            self.context.logger.warning(
                "Failed to read MQTT discovery state file: %s", exc
            )
        return set()

    def _save_published_discovery_topics(self, topics: set[str]) -> None:
        state_file = self._discovery_state_file()
        try:
            self.context.data_dir.mkdir(parents=True, exist_ok=True)
            state_file.write_text(
                json.dumps(sorted(topics), separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError as exc:
            self.context.logger.warning(
                "Failed to persist MQTT discovery state file: %s", exc
            )

    def apply_configuration(self, config_data: dict[str, Any]) -> None:
        prev = self.config
        self.config = MqttConfig(**config_data)
        if not self._initialized:
            return
        if prev != self.config:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.context.logger.debug("No running event loop for MQTT reconfiguration")
                return
            if self._reconfigure_task is not None and not self._reconfigure_task.done():
                self._reconfigure_task.cancel()
            task = loop.create_task(
                self._restart_runtime(prev.availability_topic, prev.qos),
                name="mqtt-reconfigure",
            )
            self._reconfigure_task = task

            def _on_done(t: asyncio.Task[None]) -> None:
                if t.cancelled():
                    return
                exc = t.exception()
                if exc is not None:
                    self.context.logger.exception("MQTT reconfiguration failed", exc_info=exc)

            task.add_done_callback(_on_done)

    async def initialize(self) -> None:
        async with self._lifecycle_lock:
            self._node_id = self._derive_node_id()
            self._published_discovery_topics = self._load_published_discovery_topics()
            self._initialized = True
            await self._start_runtime()

    async def dispose(self) -> None:
        self._initialized = False
        reconf = self._reconfigure_task
        if reconf is not None and not reconf.done():
            reconf.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reconf
        self._reconfigure_task = None
        async with self._lifecycle_lock:
            await self._stop_runtime()

    async def _restart_runtime(
        self,
        offline_topic: str | None = None,
        offline_qos: int | None = None,
    ) -> None:
        async with self._lifecycle_lock:
            await self._stop_runtime(offline_topic=offline_topic, offline_qos=offline_qos)
            if self._initialized:
                await self._start_runtime()

    async def _start_runtime(self) -> None:
        if not self.config.is_configured:
            return
        self._node_id = self._derive_node_id()
        opts = MqttClientOptions(
            host=self.config.broker_host,
            port=self.config.broker_port,
            client_id=self.config.process_client_id,
            username=self.config.username,
            password=self.config.password,
            use_tls=self.config.use_tls,
            tls_insecure=self.config.tls_insecure,
            will_topic=self.config.availability_topic,
            will_payload=b"offline",
            will_retain=True,
            will_qos=self.config.qos,
        )
        client = AsyncMqttClient(opts, logger=self.context.logger)
        client.set_on_connect(self._handle_connect)
        if self.config.ha_discovery_enabled:
            client.add_subscription(
                f"{self.config.ha_discovery_prefix}/status",
                self._handle_ha_status,
            )
        if self.config.enable_commands:
            client.add_subscription(
                f"{self.config.base_topic}/command/#",
                self._handle_command_message,
            )
        self._client = client
        client.start()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="mqtt-telemetry-poll")
        if self.config.progress_interval_seconds > 0:
            self._broadcaster_task = asyncio.create_task(
                self._broadcaster_loop(), name="mqtt-broadcaster"
            )

    async def _stop_runtime(
        self,
        *,
        offline_topic: str | None = None,
        offline_qos: int | None = None,
    ) -> None:
        for task_attr in ("_poll_task", "_broadcaster_task"):
            task = getattr(self, task_attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(self, task_attr, None)
        if self._client is not None:
            await self._client.stop(
                offline_topic=offline_topic or self.config.availability_topic,
                offline_payload=b"offline",
                offline_qos=self.config.qos if offline_qos is None else offline_qos,
            )
            self._client = None

    async def _handle_connect(self) -> None:
        if self._client is None:
            return
        await self._client.publish(
            self.config.availability_topic,
            "online",
            qos=self.config.qos,
            retain=True,
        )
        await self.publish_discovery_and_state()

    async def _handle_ha_status(self, _topic: str, payload: bytes) -> None:
        if payload.decode("utf-8", errors="ignore").strip().lower() == "online":
            await self.publish_discovery_and_state()

    async def _handle_command_message(self, topic: str, payload: bytes) -> None:
        if not self.config.enable_commands:
            return
        if payload.decode("utf-8", errors="ignore").strip() != "PRESS":
            return
        queued = await handle_command(topic, self.config.base_topic, self.context.sessionmaker)
        if queued > 0:
            await self.publish_telemetry()

    async def _publish_json(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        retain: bool | None = None,
    ) -> bool:
        if self._client is None or not self._client.connected:
            return False
        use_retain = self.config.retain_states if retain is None else retain
        await self._client.publish(
            topic,
            _json_dumps(payload),
            qos=self.config.qos,
            retain=use_retain,
        )
        self._last_published_at = datetime.now(UTC).isoformat()
        return True

    async def publish_discovery_and_state(self) -> int:
        if self._client is None or not self._client.connected:
            return 0
        published = 0
        lib_payload, is_scanning, libraries = await collect_library_snapshot(
            self.context.sessionmaker
        )
        self._is_scanning = is_scanning
        current_topics: set[str] = set()
        if self.config.ha_discovery_enabled:
            for topic, cfg_payload in build_discovery_messages(
                self.config,
                self._node_id,
                HEARTH_VERSION,
                libraries=libraries,
            ):
                await self._client.publish(
                    topic,
                    _json_dumps(cfg_payload),
                    qos=self.config.qos,
                    retain=True,
                )
                current_topics.add(topic)
                published += 1
        stale_topics = self._published_discovery_topics - current_topics
        cleared_topics: set[str] = set()
        for stale in stale_topics:
            try:
                await self._client.publish(stale, b"", qos=self.config.qos, retain=True)
                cleared_topics.add(stale)
            except (MqttError, TimeoutError):
                pass
        updated_topics = current_topics | (stale_topics - cleared_topics)
        if updated_topics != self._published_discovery_topics:
            self._published_discovery_topics = updated_topics
            self._save_published_discovery_topics(updated_topics)
        published += await self._publish_snapshot(lib_payload, is_scanning)
        return published

    async def publish_telemetry(self) -> int:
        if self._client is None or not self._client.connected:
            return 0
        lib_payload, is_scanning, _ = await collect_library_snapshot(self.context.sessionmaker)
        self._is_scanning = is_scanning
        return await self._publish_snapshot(lib_payload, is_scanning)

    async def _publish_snapshot(self, lib_payload: dict[str, Any], is_scanning: bool) -> int:
        base = self.config.base_topic
        now_playing = self._sessions.now_playing_payload()
        state_payload = {
            "active_streams": now_playing["active_streams"],
            "state": "playing" if now_playing["active_streams"] > 0 else "idle",
            "scanning": is_scanning,
        }
        published = 0
        for subtopic, payload in (
            ("state", state_payload),
            ("now_playing", now_playing),
            ("library", lib_payload),
        ):
            if await self._publish_json(f"{base}/{subtopic}", payload):
                published += 1
        if self._last_scan is not None and await self._publish_json(
            f"{base}/scan", self._last_scan
        ):
            published += 1
        return published

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.poll_interval_seconds)
            with contextlib.suppress(Exception):
                await self.publish_telemetry()

    async def _broadcaster_loop(self) -> None:
        broadcaster = get_broadcaster()
        queue = await broadcaster.subscribe()
        last_active_streams: int | None = None
        try:
            while True:
                msg = await queue.get()
                if msg.get("event") != "playback.progress":
                    continue
                interval = self.config.progress_interval_seconds
                if interval <= 0:
                    continue
                data = msg.get("data")
                if not isinstance(data, dict):
                    continue
                key = str(data.get("session_key") or "")
                now_mono = time.monotonic()
                if now_mono - self._progress_sent_at.get(key, 0.0) < interval:
                    continue
                self._progress_sent_at[key] = now_mono
                self._sessions.apply_event("playback.progress", data)
                now_playing = self._sessions.now_playing_payload()
                active_keys = {s["session_key"] for s in now_playing["sessions"]}
                self._progress_sent_at = {
                    k: v for k, v in self._progress_sent_at.items() if k in active_keys
                }
                with contextlib.suppress(MqttError, TimeoutError):
                    await self._publish_json(f"{self.config.base_topic}/now_playing", now_playing)
                    if now_playing["active_streams"] != last_active_streams:
                        last_active_streams = now_playing["active_streams"]
                        await self._publish_json(
                            f"{self.config.base_topic}/state",
                            {
                                "active_streams": now_playing["active_streams"],
                                "state": "playing" if now_playing["active_streams"] > 0 else "idle",
                                "scanning": self._is_scanning,
                            },
                        )
        finally:
            await broadcaster.unsubscribe(queue)

    async def on_event(self, event: ServerEvent) -> None:
        if event.event_type.startswith("playback."):
            self._sessions.apply_event(event.event_type, event.payload, now=event.timestamp)
            if event.event_type == "playback.stopped":
                self._progress_sent_at.pop(str(event.payload.get("session_key") or ""), None)
        elif event.event_type in {"scan.completed", "scan.failed"}:
            self._is_scanning = False

        if not self.config.is_configured or self._client is None or not self._client.connected:
            return
        base = self.config.base_topic
        event_payload = {
            "event": event.event_type,
            "timestamp": event.timestamp.astimezone(UTC).isoformat(),
            "data": event.payload,
        }
        try:
            await self._publish_json(
                f"{base}/events/{event.event_type}",
                event_payload,
                retain=False,
            )

            if event.event_type.startswith("playback."):
                now_playing = self._sessions.now_playing_payload()
                await self._publish_json(f"{base}/now_playing", now_playing)
                await self._publish_json(
                    f"{base}/state",
                    {
                        "active_streams": now_playing["active_streams"],
                        "state": "playing" if now_playing["active_streams"] > 0 else "idle",
                        "scanning": self._is_scanning,
                    },
                )
            elif event.event_type in {"scan.completed", "scan.failed"}:
                result = event.payload.get("result") or {}
                self._last_scan = {
                    "status": "failed" if event.event_type == "scan.failed" else "completed",
                    "finished_at": event.timestamp.astimezone(UTC).isoformat(),
                    "library_id": event.payload.get("library_id"),
                    "library_name": event.payload.get("library_name"),
                    "added": result.get("added", 0),
                    "updated": result.get("updated", 0),
                    "removed": result.get("removed", 0),
                    "error": event.payload.get("error"),
                }
                await self._publish_json(f"{base}/scan", self._last_scan)
                await self.publish_telemetry()
            elif event.event_type == "media.added":
                await self.publish_telemetry()
        except (MqttError, TimeoutError) as exc:
            self.context.logger.warning(
                "Failed to publish MQTT event %s: %s",
                event.event_type,
                exc,
            )

    def get_status_snapshot(self) -> dict[str, Any]:
        return {
            "connected": bool(self._client and self._client.connected),
            "configured": self.config.is_configured,
            "broker_host": self.config.broker_host,
            "broker_port": self.config.broker_port,
            "base_topic": self.config.base_topic,
            "ha_discovery_enabled": self.config.ha_discovery_enabled,
            "active_streams": len(self._sessions.active_sessions()),
            "last_published_at": self._last_published_at,
            "last_error": self._client.last_error if self._client else None,
        }

    def get_router(self) -> APIRouter:
        if self._router is None:
            self._router = create_mqtt_router()
        return self._router
