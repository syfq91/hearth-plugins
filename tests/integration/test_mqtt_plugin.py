from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.unit.test_mqtt_plugin import FakeMqttBroker

PLUGIN_ID = "org.hearth.plugins.mqtt"


async def _admin_headers(api_client: httpx.AsyncClient) -> dict[str, str]:
    await api_client.post(
        "/api/v1/auth/register",
        json={"username": "admin", "password": "correct horse"},
    )
    resp = await api_client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct horse"},
    )
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_mqtt_plugin_config_status_and_rediscover(api_client: httpx.AsyncClient) -> None:
    broker = FakeMqttBroker()
    await broker.start()
    try:
        headers = await _admin_headers(api_client)
        cfg_resp = await api_client.put(
            f"/api/v1/plugins/{PLUGIN_ID}/config",
            headers=headers,
            json={"config": {"broker_host": "127.0.0.1", "broker_port": broker.port}},
        )
        assert cfg_resp.status_code == 200

        # Wait briefly for background MQTT connection
        for _ in range(30):
            status_resp = await api_client.get("/api/v1/mqtt/status", headers=headers)
            if status_resp.status_code == 200 and status_resp.json()["connected"]:
                break
            await asyncio.sleep(0.05)

        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["connected"] is True
        assert body["broker_host"] == "127.0.0.1"
        assert body["broker_port"] == broker.port

        rediscover_resp = await api_client.post("/api/v1/mqtt/rediscover", headers=headers)
        assert rediscover_resp.status_code == 200
        assert rediscover_resp.json()["published"] > 0
    finally:
        await broker.stop()
