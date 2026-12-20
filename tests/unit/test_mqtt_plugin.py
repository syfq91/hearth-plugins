from __future__ import annotations

import asyncio
import json
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.plugins.base import PluginContext, ServerEvent
from app.core.plugins.manifest import load_manifest
from app.db.models import Job, Library, MediaItem
from hearth_mqtt.config import MqttConfig
from hearth_mqtt.discovery import build_discovery_messages
from hearth_mqtt.mqtt_client import AsyncMqttClient, MqttClientOptions, build_packet
from hearth_mqtt.state import SessionTracker, handle_command
from mqtt.plugin import MqttPlugin


class FakeMqttBroker:
    """Minimal in-process MQTT 3.1.1 broker for unit and integration tests."""

    def __init__(self) -> None:
        self.published: list[tuple[str, bytes, bool]] = []
        self.subscriptions: list[str] = []
        self.connected_clients: list[str] = []
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None
        self.port: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])

    async def stop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def send_publish(self, topic: str, payload: bytes) -> None:
        raw_topic = topic.encode("utf-8")
        body = struct.pack("!H", len(raw_topic)) + raw_topic + payload
        pkt = build_packet(3, 0, body)
        for writer in list(self._writers):
            writer.write(pkt)
            await writer.drain()

    async def _read_packet(self, reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
        first = await reader.readexactly(1)
        ptype = (first[0] >> 4) & 0x0F
        flags = first[0] & 0x0F
        mult = 1
        rem = 0
        while True:
            b = (await reader.readexactly(1))[0]
            rem += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        body = await reader.readexactly(rem) if rem else b""
        return ptype, flags, body

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.append(writer)
        try:
            while True:
                ptype, flags, body = await self._read_packet(reader)
                if ptype == 1:  # CONNECT
                    # Skip protocol name + level + flags + keepalive
                    (proto_len,) = struct.unpack("!H", body[:2])
                    pos = 2 + proto_len + 4
                    (cid_len,) = struct.unpack("!H", body[pos : pos + 2])
                    cid = body[pos + 2 : pos + 2 + cid_len].decode("utf-8")
                    self.connected_clients.append(cid)
                    writer.write(build_packet(2, 0, b"\x00\x00"))
                    await writer.drain()
                elif ptype == 3:  # PUBLISH
                    (tlen,) = struct.unpack("!H", body[:2])
                    topic = body[2 : 2 + tlen].decode("utf-8")
                    offset = 2 + tlen
                    qos = (flags >> 1) & 0x03
                    if qos == 1:
                        pid = body[offset : offset + 2]
                        offset += 2
                        writer.write(build_packet(4, 0, pid))
                        await writer.drain()
                    retain = bool(flags & 0x01)
                    self.published.append((topic, body[offset:], retain))
                elif ptype == 8:  # SUBSCRIBE
                    pid = body[:2]
                    (tlen,) = struct.unpack("!H", body[2:4])
                    topic = body[4 : 4 + tlen].decode("utf-8")
                    self.subscriptions.append(topic)
                    writer.write(build_packet(9, 0, pid + b"\x01"))
                    await writer.drain()
                elif ptype == 12:  # PINGREQ
                    writer.write(build_packet(13, 0, b""))
                    await writer.drain()
                elif ptype == 14:  # DISCONNECT
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            writer.close()


@pytest.mark.asyncio
async def test_mqtt_client_connect_publish_subscribe() -> None:
    broker = FakeMqttBroker()
    await broker.start()
    received: list[tuple[str, bytes]] = []

    async def on_msg(topic: str, payload: bytes) -> None:
        received.append((topic, payload))

    client = AsyncMqttClient(
        MqttClientOptions(
            host="127.0.0.1",
            port=broker.port,
            client_id="hearth-test",
            will_topic="hearth/status",
            will_payload=b"offline",
        )
    )
    client.add_subscription("homeassistant/status", on_msg)
    client.start()
    try:
        assert await client.wait_connected(timeout=3.0)
        await client.publish("hearth/test", '{"ok":true}', qos=1, retain=True)
        await broker.send_publish("homeassistant/status", b"online")
        await asyncio.sleep(0.05)

        assert broker.connected_clients == ["hearth-test"]
        assert "homeassistant/status" in broker.subscriptions
        assert ("hearth/test", b'{"ok":true}', True) in broker.published
        assert received == [("homeassistant/status", b"online")]
    finally:
        await client.stop(offline_topic="hearth/status", offline_payload=b"offline")
        await broker.stop()

    assert ("hearth/status", b"offline", True) in broker.published


def test_discovery_messages_structure() -> None:
    cfg = MqttConfig(broker_host="localhost", base_topic="hearth", device_name="My Hearth")
    msgs = build_discovery_messages(
        cfg,
        "hearth_abc",
        "1.0.0",
        libraries=[{"id": "lib-1", "name": "Movies"}],
    )
    topics = {t for t, _ in msgs}
    assert "homeassistant/sensor/hearth_abc/hearth_abc_active_streams/config" in topics
    assert "homeassistant/sensor/hearth_abc/hearth_abc_movies/config" in topics
    assert "homeassistant/binary_sensor/hearth_abc/hearth_abc_scanning/config" in topics
    assert "homeassistant/button/hearth_abc/hearth_abc_scan_all_libraries/config" in topics
    assert "homeassistant/button/hearth_abc/hearth_abc_scan_lib-1/config" in topics

    for _, payload in msgs:
        assert payload["device"]["name"] == "My Hearth"
        assert payload["device"]["identifiers"] == ["hearth_abc"]
        assert payload["availability"][0]["topic"] == "hearth/status"

    default_msgs = build_discovery_messages(cfg, "hearth", "1.0.0")
    assert default_msgs[0][1]["device"]["identifiers"] == ["hearth"]
    custom_msgs = build_discovery_messages(cfg, "livingroom", "1.0.0")
    assert custom_msgs[0][1]["device"]["identifiers"] == ["hearth_livingroom"]


def test_session_tracker_lifecycle_and_prune() -> None:
    tracker = SessionTracker(idle_timeout=timedelta(seconds=95))
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    tracker.apply_event(
        "playback.active",
        {
            "session_key": "u1:i1:d1",
            "user_id": "u1",
            "username": "alice",
            "item_id": "i1",
            "title": "Dune",
            "type": "movie",
            "position_ms": 30000,
            "duration_ms": 120000,
        },
        now=t0,
    )
    np = tracker.now_playing_payload(now=t0)
    assert np["active_streams"] == 1
    assert np["summary"] == "Dune (playing)"
    assert np["progress_pct"] == 25.0

    tracker.apply_event(
        "playback.paused",
        {"session_key": "u1:i1:d1", "position_ms": 60000},
        now=t0,
    )
    assert tracker.now_playing_payload(now=t0)["summary"] == "Dune (paused)"

    # Expired after idle timeout
    assert tracker.now_playing_payload(now=t0 + timedelta(seconds=100))["active_streams"] == 0

    tracker.apply_event("playback.active", {"session_key": "u1:i1:d1", "title": "Dune"}, now=t0)
    tracker.apply_event("playback.stopped", {"session_key": "u1:i1:d1"}, now=t0)
    assert tracker.now_playing_payload(now=t0)["active_streams"] == 0


@pytest.mark.asyncio
async def test_plugin_events_and_command_handling(
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    async with db_sessionmaker() as session:
        session.add(Library(id="lib-movies", name="Movies", type="movie"))
        session.add(
            MediaItem(
                id="m1",
                library_id="lib-movies",
                type="movie",
                title="Arrival",
                sort_title="Arrival",
            )
        )
        await session.commit()

    broker = FakeMqttBroker()
    await broker.start()
    manifest = load_manifest(Path(__file__).resolve().parents[2] / "mqtt" / "plugin.json")
    ctx = PluginContext(
        settings=db_settings,
        sessionmaker=db_sessionmaker,
        logger=__import__("logging").getLogger("test.mqtt"),
        data_dir=tmp_path / "mqtt_data",
        plugin_dir=manifest.id and Path(__file__).resolve().parents[2] / "mqtt",
    )
    plugin = MqttPlugin(ctx, manifest)
    plugin.apply_configuration({"broker_host": "127.0.0.1", "broker_port": broker.port})
    await plugin.initialize()
    try:
        assert plugin._client is not None
        assert await plugin._client.wait_connected(timeout=3.0)
        await asyncio.sleep(0.05)

        await plugin.on_event(
            ServerEvent(
                event_type="playback.active",
                payload={"session_key": "u1:m1:d1", "title": "Arrival", "position_ms": 1000},
                timestamp=datetime.now(UTC),
            )
        )
        topics = {t: p for t, p, _ in broker.published}
        assert "hearth/events/playback.active" in topics
        assert json.loads(topics["hearth/library"])["movies"] == 1
        assert json.loads(topics["hearth/state"])["active_streams"] == 1

        queued = await handle_command("hearth/command/scan_all", "hearth", db_sessionmaker)
        assert queued == 1
        async with db_sessionmaker() as session:
            jobs = (await session.scalars(select(Job).where(Job.type == "scan.library"))).all()
            assert len(jobs) == 1
    finally:
        await plugin.dispose()
        await broker.stop()


@pytest.mark.asyncio
async def test_plugin_deterministic_node_id_and_stale_discovery_cleanup(
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    broker = FakeMqttBroker()
    await broker.start()
    manifest = load_manifest(Path(__file__).resolve().parents[2] / "mqtt" / "plugin.json")
    logger = __import__("logging").getLogger("test.mqtt")

    stale_topic = "homeassistant/sensor/hearth_old12345/hearth_old12345_movies/config"
    data_dir_a = tmp_path / "mqtt_a"
    data_dir_a.mkdir(parents=True)
    (data_dir_a / "discovery_topics.json").write_text(
        json.dumps([stale_topic]), encoding="utf-8"
    )

    plugin_a = MqttPlugin(
        PluginContext(
            settings=db_settings,
            sessionmaker=db_sessionmaker,
            logger=logger,
            data_dir=data_dir_a,
            plugin_dir=Path(__file__).resolve().parents[2] / "mqtt",
        ),
        manifest,
    )
    plugin_a.apply_configuration({"broker_host": "127.0.0.1", "broker_port": broker.port})
    await plugin_a.initialize()
    try:
        assert plugin_a._client is not None
        assert await plugin_a._client.wait_connected(timeout=3.0)
        await asyncio.sleep(0.05)
        assert plugin_a._node_id == "hearth"
        assert (stale_topic, b"", True) in broker.published
        saved = json.loads((data_dir_a / "discovery_topics.json").read_text(encoding="utf-8"))
        assert stale_topic not in saved
        assert "homeassistant/sensor/hearth/hearth_movies/config" in saved
    finally:
        await plugin_a.dispose()

    # A fresh data_dir with the same base_topic derives the exact same node_id.
    plugin_b = MqttPlugin(
        PluginContext(
            settings=db_settings,
            sessionmaker=db_sessionmaker,
            logger=logger,
            data_dir=tmp_path / "mqtt_b",
            plugin_dir=Path(__file__).resolve().parents[2] / "mqtt",
        ),
        manifest,
    )
    plugin_b.apply_configuration({"broker_host": "127.0.0.1", "broker_port": broker.port})
    await plugin_b.initialize()
    try:
        assert plugin_b._node_id == plugin_a._node_id == "hearth"
    finally:
        await plugin_b.dispose()
        await broker.stop()
