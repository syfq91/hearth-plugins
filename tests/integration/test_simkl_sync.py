"""Integration tests for Simkl linking and watch-state job fan-out."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Job, Library, MediaItem, User, UserItemState
from hearth_simkl.client import SimklClient
from hearth_simkl.store import SimklToken

PLUGIN_ID = "org.hearth.plugins.simkl"
ADMIN = {"username": "admin", "password": "correct horse"}


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _seed_item(sessionmaker: Any) -> str:
    async with sessionmaker() as session:
        user = (await session.scalars(select(User).where(User.username == "admin"))).one()
        session.add(Library(id="lib-simkl", name="Movies", type="movie"))
        session.add(
            MediaItem(
                id="item-simkl",
                library_id="lib-simkl",
                type="movie",
                title="Dune: Part Two",
                sort_title="Dune: Part Two",
                year=2024,
                provider_ids={"tmdb": 693134, "imdb": "tt15239678"},
            )
        )
        session.add(UserItemState(user_id=user.id, item_id="item-simkl"))
        await session.commit()
        return user.id


@pytest.mark.asyncio
async def test_link_watch_toggle_and_full_sync(
    api_client: httpx.AsyncClient,
    db_sessionmaker: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert setup.status_code == 201
    headers = _bearer(setup.json())

    config_res = await api_client.put(
        f"/api/v1/plugins/{PLUGIN_ID}/config",
        headers=headers,
        json={"config": {"client_id": "simkl-client-id"}},
    )
    assert config_res.status_code == 200

    async def fake_start(self: SimklClient) -> Any:
        from datetime import UTC, datetime, timedelta

        from hearth_simkl.store import DeviceLink

        return DeviceLink(
            device_code="device-secret",
            user_code="ABCD-1234",
            verification_uri="https://simkl.com/pin",
            verification_uri_complete="https://simkl.com/pin?user_code=ABCD-1234",
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
            interval=5,
        )

    async def fake_exchange(self: SimklClient, device_code: str) -> SimklToken:
        assert device_code == "device-secret"
        return SimklToken(access_token="simkl-access", expires_at=None)

    async def fake_revoke(self: SimklClient, token: SimklToken) -> None:
        return None

    monkeypatch.setattr(SimklClient, "start_device_link", fake_start)
    monkeypatch.setattr(SimklClient, "exchange_device", fake_exchange)
    monkeypatch.setattr(SimklClient, "revoke", fake_revoke)

    start_res = await api_client.post("/api/v1/simkl/link/start", headers=headers)
    assert start_res.status_code == 200
    assert start_res.json()["user_code"] == "ABCD-1234"

    complete_res = await api_client.post("/api/v1/simkl/link/complete", headers=headers)
    assert complete_res.status_code == 200
    assert complete_res.json() == {"linked": True, "pending": False, "interval": None}

    status_res = await api_client.get("/api/v1/simkl/status", headers=headers)
    assert status_res.json() == {"linked": True}

    await _seed_item(db_sessionmaker)

    watched_res = await api_client.post(
        "/api/v1/items/item-simkl/watched", headers=headers, json={"watched": True}
    )
    assert watched_res.status_code == 200
    assert watched_res.json()["watched"] is True

    async with db_sessionmaker() as session:
        jobs = (await session.scalars(select(Job).where(Job.type == "scrobble.plugin"))).all()
        assert len(jobs) == 1
        assert jobs[0].payload["plugin_id"] == PLUGIN_ID
        assert jobs[0].payload["watched"] is True

    # Repeating the same state must not create a duplicate history event.
    repeat_res = await api_client.post(
        "/api/v1/items/item-simkl/watched", headers=headers, json={"watched": True}
    )
    assert repeat_res.status_code == 200
    async with db_sessionmaker() as session:
        jobs = (await session.scalars(select(Job).where(Job.type == "scrobble.plugin"))).all()
        assert len(jobs) == 1

    sync_res = await api_client.post("/api/v1/simkl/sync", headers=headers)
    assert sync_res.status_code == 200
    assert sync_res.json()["queued"] == 1

    unwatched_res = await api_client.post(
        "/api/v1/items/item-simkl/watched", headers=headers, json={"watched": False}
    )
    assert unwatched_res.status_code == 200
    async with db_sessionmaker() as session:
        payloads = [
            job.payload
            for job in (
                await session.scalars(select(Job).where(Job.type == "scrobble.plugin"))
            ).all()
        ]
        assert [p["watched"] for p in payloads] == [True, True, False]

    unlink_res = await api_client.delete("/api/v1/simkl/link", headers=headers)
    assert unlink_res.status_code == 204
    status_res = await api_client.get("/api/v1/simkl/status", headers=headers)
    assert status_res.json() == {"linked": False}


@pytest.mark.asyncio
async def test_simkl_user_settings_api(api_client: httpx.AsyncClient) -> None:
    setup = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert setup.status_code == 201
    headers = _bearer(setup.json())

    config_res = await api_client.put(
        f"/api/v1/plugins/{PLUGIN_ID}/config",
        headers=headers,
        json={"config": {"client_id": "simkl-client-id"}},
    )
    assert config_res.status_code == 200

    defaults = await api_client.get("/api/v1/simkl/settings", headers=headers)
    assert defaults.status_code == 200
    assert defaults.json() == {
        "scrobble_movies": True,
        "scrobble_shows": True,
        "sync_watched_marks": True,
        "allow_rewatch": False,
        "min_length_minutes": 5,
        "auto_import": False,
        "auto_import_hours": 24,
    }

    updated = await api_client.put(
        "/api/v1/simkl/settings",
        headers=headers,
        json={"scrobble_movies": False, "min_length_minutes": 30},
    )
    assert updated.status_code == 200
    assert updated.json()["scrobble_movies"] is False
    assert updated.json()["min_length_minutes"] == 30

    saved = await api_client.get("/api/v1/simkl/settings", headers=headers)
    assert saved.json() == updated.json()

    invalid = await api_client.put(
        "/api/v1/simkl/settings", headers=headers, json={"min_length_minutes": 9999}
    )
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_simkl_import_routes(
    api_client: httpx.AsyncClient,
    db_sessionmaker: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert setup.status_code == 201
    headers = _bearer(setup.json())
    await api_client.put(
        f"/api/v1/plugins/{PLUGIN_ID}/config",
        headers=headers,
        json={"config": {"client_id": "simkl-client-id"}},
    )

    async def fake_start(self: SimklClient) -> Any:
        from datetime import UTC, datetime, timedelta

        from hearth_simkl.store import DeviceLink

        return DeviceLink(
            device_code="device-secret",
            user_code="ABCD-1234",
            verification_uri="https://simkl.com/pin",
            verification_uri_complete=None,
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
            interval=5,
        )

    async def fake_exchange(self: SimklClient, device_code: str) -> SimklToken:
        return SimklToken(access_token="simkl-access")

    monkeypatch.setattr(SimklClient, "start_device_link", fake_start)
    monkeypatch.setattr(SimklClient, "exchange_device", fake_exchange)
    await api_client.post("/api/v1/simkl/link/start", headers=headers)
    await api_client.post("/api/v1/simkl/link/complete", headers=headers)

    queued = await api_client.post("/api/v1/simkl/import", headers=headers)
    assert queued.status_code == 200
    assert queued.json()["queued"] is True

    duplicate = await api_client.post("/api/v1/simkl/import", headers=headers)
    assert duplicate.json()["queued"] is False
    assert duplicate.json()["reason"] is not None

    status = await api_client.get("/api/v1/simkl/import/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["auto_import"] is False
    assert status.json()["auto_import_hours"] == 24

    check = await api_client.post("/api/v1/simkl/import/check", headers=headers)
    assert check.json()["queued"] is True


@pytest.mark.asyncio
async def test_cancel_pending_pin_login(
    api_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert setup.status_code == 201
    headers = _bearer(setup.json())
    config_res = await api_client.put(
        f"/api/v1/plugins/{PLUGIN_ID}/config",
        headers=headers,
        json={"config": {"client_id": "simkl-client-id"}},
    )
    assert config_res.status_code == 200

    async def fake_start(self: SimklClient) -> Any:
        from datetime import UTC, datetime, timedelta

        from hearth_simkl.store import DeviceLink

        return DeviceLink(
            device_code="device-secret",
            user_code="ABCD-1234",
            verification_uri="https://simkl.com/pin",
            verification_uri_complete=None,
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
            interval=5,
        )

    monkeypatch.setattr(SimklClient, "start_device_link", fake_start)

    start_res = await api_client.post("/api/v1/simkl/link/start", headers=headers)
    assert start_res.status_code == 200

    cancel_res = await api_client.post("/api/v1/simkl/link/cancel", headers=headers)
    assert cancel_res.status_code == 204

    complete_res = await api_client.post("/api/v1/simkl/link/complete", headers=headers)
    assert complete_res.status_code == 422
    assert complete_res.json()["error"]["code"] == "simkl_link_missing"


@pytest.mark.asyncio
async def test_simkl_live_and_account_api(api_client: httpx.AsyncClient) -> None:
    """Scrobble and account routes work without a linked token."""
    setup = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert setup.status_code == 201
    headers = _bearer(setup.json())
    config_res = await api_client.put(
        f"/api/v1/plugins/{PLUGIN_ID}/config",
        headers=headers,
        json={"config": {"client_id": "simkl-client-id"}},
    )
    assert config_res.status_code == 200

    account = await api_client.get("/api/v1/simkl/account", headers=headers)
    assert account.status_code == 200
    assert account.json() == {"id": None, "name": None, "plan": None, "legacy": False}

    scrobble = await api_client.post(
        "/api/v1/simkl/scrobble/start",
        headers=headers,
        json={"item_id": "missing-item", "progress": 10.0},
    )
    assert scrobble.status_code == 200
    assert scrobble.json() == {"status": "start"}

    legacy = await api_client.post(
        "/api/v1/simkl/sync/playback",
        headers=headers,
        json={"item_id": "missing-item", "progress": 10.0},
    )
    assert legacy.status_code == 200
    assert legacy.json() == {"status": "start"}

    invalid = await api_client.post(
        "/api/v1/simkl/scrobble/unknown",
        headers=headers,
        json={"item_id": "missing-item", "progress": 10.0},
    )
    assert invalid.status_code == 404
