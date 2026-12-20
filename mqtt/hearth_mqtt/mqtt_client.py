from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

_CONNECT = 1
_CONNACK = 2
_PUBLISH = 3
_PUBACK = 4
_SUBSCRIBE = 8
_SUBACK = 9
_PINGREQ = 12
_PINGRESP = 13
_DISCONNECT = 14

_MAX_REMAINING_LENGTH = 268_435_455
_MAX_INCOMING_PACKET_BYTES = 16 * 1024 * 1024

MessageCallback = Callable[[str, bytes], Awaitable[None]]
ConnectCallback = Callable[[], Awaitable[None]]


class MqttError(Exception):
    """Raised on MQTT protocol or transport errors."""


def encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > _MAX_REMAINING_LENGTH:
        raise ValueError(f"Invalid MQTT remaining length: {length}")
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length > 0:
            encoded |= 0x80
        out.append(encoded)
        if length == 0:
            break
    return bytes(out)


def encode_utf8(value: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) > 65535:
        raise ValueError("MQTT UTF-8 string exceeds 65535 bytes")
    return struct.pack("!H", len(raw)) + raw


def build_packet(packet_type: int, flags: int, body: bytes) -> bytes:
    header = bytes([((packet_type & 0x0F) << 4) | (flags & 0x0F)])
    return header + encode_remaining_length(len(body)) + body


def topic_matches(pattern: str, topic: str) -> bool:
    if pattern == topic:
        return True
    p_parts = pattern.split("/")
    t_parts = topic.split("/")
    for idx, p_part in enumerate(p_parts):
        if p_part == "#":
            return idx == len(p_parts) - 1
        if idx >= len(t_parts):
            return False
        if p_part != "+" and p_part != t_parts[idx]:
            return False
    return len(p_parts) == len(t_parts)


@dataclass(slots=True)
class MqttClientOptions:
    host: str
    port: int = 1883
    client_id: str = "hearth"
    username: str = ""
    password: str = ""
    use_tls: bool = False
    tls_insecure: bool = False
    keepalive: int = 30
    will_topic: str | None = None
    will_payload: bytes = b""
    will_retain: bool = True
    will_qos: int = 1


class AsyncMqttClient:
    """Minimal pure-asyncio MQTT 3.1.1 client with auto-reconnect."""

    def __init__(
        self,
        options: MqttClientOptions,
        logger: logging.Logger | None = None,
    ) -> None:
        self.options = options
        self._logger = logger or logging.getLogger("hearth.plugins.mqtt.client")
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._connected = asyncio.Event()
        self._stop = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._packet_id = 0
        self._pending_acks: dict[int, asyncio.Future[None]] = {}
        self._subscriptions: dict[str, MessageCallback] = {}
        self._callback_tasks: set[asyncio.Task[None]] = set()
        self._on_connect: ConnectCallback | None = None
        self._last_rx_monotonic: float = 0.0
        self._ping_sent_at: float | None = None
        self.connected = False
        self.last_error: str | None = None

    def set_on_connect(self, callback: ConnectCallback | None) -> None:
        self._on_connect = callback

    def add_subscription(self, topic: str, callback: MessageCallback) -> None:
        self._subscriptions[topic] = callback

    def clear_subscriptions(self) -> None:
        self._subscriptions.clear()

    def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop.clear()
        self._runner_task = asyncio.create_task(self._run_loop(), name="mqtt-client-loop")

    async def stop(
        self,
        *,
        offline_topic: str | None = None,
        offline_payload: bytes = b"",
        offline_qos: int | None = None,
    ) -> None:
        self._stop.set()
        if self.connected and offline_topic:
            qos = self.options.will_qos if offline_qos is None else offline_qos
            with contextlib.suppress(Exception):
                await self.publish(offline_topic, offline_payload, qos=qos, retain=True)
        if self.connected and self._writer is not None:
            with contextlib.suppress(Exception):
                await self._send_bytes(build_packet(_DISCONNECT, 0, b""))
        if self._runner_task is not None:
            self._runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner_task
            self._runner_task = None
        await self._close_transport()

    async def wait_connected(self, timeout: float = 5.0) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    def _next_packet_id(self) -> int:
        self._packet_id = (self._packet_id % 65535) + 1
        return self._packet_id

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        if not self.options.use_tls:
            return None
        ctx = ssl.create_default_context()
        if self.options.tls_insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _build_connect_packet(self) -> bytes:
        opts = self.options
        flags = 0x02  # Clean session
        payload = bytearray(encode_utf8(opts.client_id))

        if opts.will_topic:
            flags |= 0x04
            flags |= (opts.will_qos & 0x03) << 3
            if opts.will_retain:
                flags |= 0x20
            payload.extend(encode_utf8(opts.will_topic))
            payload.extend(struct.pack("!H", len(opts.will_payload)))
            payload.extend(opts.will_payload)

        if opts.username:
            flags |= 0x80
            payload.extend(encode_utf8(opts.username))
            if opts.password:
                flags |= 0x40
                payload.extend(encode_utf8(opts.password))
        elif opts.password:
            self._logger.warning("MQTT password is set without username; ignoring password")

        var_header = encode_utf8("MQTT") + bytes([4, flags]) + struct.pack("!H", opts.keepalive)
        return build_packet(_CONNECT, 0, var_header + bytes(payload))

    async def _send_bytes(self, data: bytes) -> None:
        async with self._write_lock:
            if self._writer is None:
                raise MqttError("MQTT transport is not connected")
            self._writer.write(data)
            await self._writer.drain()

    async def publish(
        self,
        topic: str,
        payload: str | bytes,
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> None:
        if not self.connected:
            raise MqttError("MQTT client is not connected")
        raw = payload.encode("utf-8") if isinstance(payload, str) else payload
        flags = ((qos & 0x03) << 1) | (1 if retain else 0)
        body = bytearray(encode_utf8(topic))
        packet_id: int | None = None
        fut: asyncio.Future[None] | None = None
        if qos == 1:
            packet_id = self._next_packet_id()
            body.extend(struct.pack("!H", packet_id))
            fut = asyncio.get_running_loop().create_future()
            self._pending_acks[packet_id] = fut
        body.extend(raw)
        try:
            await self._send_bytes(build_packet(_PUBLISH, flags, bytes(body)))
            if fut is not None:
                await asyncio.wait_for(fut, timeout=10.0)
        finally:
            if packet_id is not None:
                self._pending_acks.pop(packet_id, None)

    async def subscribe(self, topic: str, qos: int = 1) -> None:
        if not self.connected:
            raise MqttError("MQTT client is not connected")
        packet_id = self._next_packet_id()
        fut = asyncio.get_running_loop().create_future()
        self._pending_acks[packet_id] = fut
        body = struct.pack("!H", packet_id) + encode_utf8(topic) + bytes([qos & 0x03])
        try:
            await self._send_bytes(build_packet(_SUBSCRIBE, 0x02, body))
            await asyncio.wait_for(fut, timeout=10.0)
        finally:
            self._pending_acks.pop(packet_id, None)

    async def _read_packet(self, reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
        first = await reader.readexactly(1)
        packet_type = (first[0] >> 4) & 0x0F
        flags = first[0] & 0x0F
        multiplier = 1
        remaining = 0
        for i in range(4):
            byte = (await reader.readexactly(1))[0]
            if i > 0 and byte == 0:
                raise MqttError("Non-minimal MQTT remaining length encoding")
            remaining += (byte & 0x7F) * multiplier
            if remaining > _MAX_INCOMING_PACKET_BYTES:
                raise MqttError(f"Incoming MQTT packet exceeds {_MAX_INCOMING_PACKET_BYTES} bytes")
            if (byte & 0x80) == 0:
                break
            multiplier *= 128
        else:
            raise MqttError("Malformed MQTT remaining length")
        body = await reader.readexactly(remaining) if remaining else b""
        return packet_type, flags, body

    async def _connect_once(self) -> None:
        ssl_ctx = self._build_ssl_context()
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.options.host, self.options.port, ssl=ssl_ctx),
            timeout=10.0,
        )
        await self._send_bytes(self._build_connect_packet())
        packet_type, _, body = await asyncio.wait_for(self._read_packet(self._reader), timeout=10.0)
        if packet_type != _CONNACK or len(body) < 2:
            raise MqttError("Expected CONNACK from broker")
        return_code = body[1]
        if return_code != 0:
            raise MqttError(f"MQTT broker rejected connection (code={return_code})")
        self.last_error = None

    async def _keepalive_loop(self) -> None:
        keepalive = max(5.0, float(self.options.keepalive))
        interval = max(5.0, keepalive * 0.75)
        while not self._stop.is_set() and self.connected:
            await asyncio.sleep(interval)
            if not self.connected:
                break
            now = time.monotonic()
            if self._ping_sent_at is not None and self._last_rx_monotonic < self._ping_sent_at:
                raise MqttError("MQTT keepalive timeout: no PINGRESP received")
            self._ping_sent_at = now
            await self._send_bytes(build_packet(_PINGREQ, 0, b""))

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        while not self._stop.is_set():
            packet_type, flags, body = await self._read_packet(self._reader)
            self._last_rx_monotonic = time.monotonic()
            if packet_type == _PUBACK and len(body) >= 2:
                (packet_id,) = struct.unpack("!H", body[:2])
                fut = self._pending_acks.get(packet_id)
                if fut is not None and not fut.done():
                    fut.set_result(None)
            elif packet_type == _SUBACK and len(body) >= 2:
                (packet_id,) = struct.unpack("!H", body[:2])
                fut = self._pending_acks.get(packet_id)
                if fut is not None and not fut.done():
                    if len(body) >= 3 and body[2] == 0x80:
                        fut.set_exception(MqttError("MQTT broker rejected subscription (0x80)"))
                    else:
                        fut.set_result(None)
            elif packet_type == _PUBLISH:
                await self._handle_incoming_publish(flags, body)
            elif packet_type == _PINGRESP:
                self._ping_sent_at = None

    async def _run_callback(
        self, callback: MessageCallback, topic: str, payload: bytes
    ) -> None:
        try:
            await callback(topic, payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.exception(
                "MQTT subscription callback failed",
                extra={"topic": topic},
            )

    async def _handle_incoming_publish(self, flags: int, body: bytes) -> None:
        if len(body) < 2:
            return
        (topic_len,) = struct.unpack("!H", body[:2])
        offset = 2 + topic_len
        if len(body) < offset:
            return
        topic = body[2:offset].decode("utf-8", errors="replace")
        qos = (flags >> 1) & 0x03
        if qos == 1:
            if len(body) < offset + 2:
                return
            (packet_id,) = struct.unpack("!H", body[offset : offset + 2])
            offset += 2
            await self._send_bytes(build_packet(_PUBACK, 0, struct.pack("!H", packet_id)))
        elif qos >= 2:
            self._logger.warning("Ignoring unsupported incoming MQTT QoS %d", qos)
            return
        payload = body[offset:]
        for pattern, callback in list(self._subscriptions.items()):
            if topic_matches(pattern, topic):
                # Dispatch off the reader loop so callbacks can safely publish QoS 1.
                task = asyncio.create_task(
                    self._run_callback(callback, topic, payload),
                    name="mqtt-sub-callback",
                )
                self._callback_tasks.add(task)
                task.add_done_callback(self._callback_tasks.discard)

    async def _close_transport(self) -> None:
        self.connected = False
        self._connected.clear()
        self._ping_sent_at = None
        if self._callback_tasks:
            tasks = list(self._callback_tasks)
            self._callback_tasks.clear()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for fut in self._pending_acks.values():
            if not fut.done():
                fut.set_exception(MqttError("MQTT connection closed"))
        self._pending_acks.clear()
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._connect_once()
                backoff = 1.0
                self._last_rx_monotonic = time.monotonic()
                self._ping_sent_at = None
                reader_task = asyncio.create_task(self._reader_loop(), name="mqtt-reader")
                ping_task = asyncio.create_task(self._keepalive_loop(), name="mqtt-keepalive")
                try:
                    self.connected = True
                    for topic in list(self._subscriptions):
                        await self.subscribe(topic, qos=self.options.will_qos)
                    self._connected.set()
                    if self._on_connect is not None:
                        try:
                            await self._on_connect()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self._logger.exception("MQTT on_connect callback failed")
                    done, pending = await asyncio.wait(
                        {reader_task, ping_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                finally:
                    for task in (reader_task, ping_task):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(reader_task, ping_task, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc) or exc.__class__.__name__
                self._logger.warning("MQTT connection error: %s", self.last_error)
            finally:
                await self._close_transport()

            if self._stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            backoff = min(60.0, backoff * 2.0)
