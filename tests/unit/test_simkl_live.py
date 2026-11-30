"""Tests for Simkl live playback scrobbling and API parity features."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest

from app.db.models import Library, MediaItem
from hearth_simkl.mapping import (
    build_scrobble_request,
    build_scrobble_request_from_file,
)
from hearth_simkl.scrobble import LiveScrobbler, RateLimiter
from hearth_simkl.store import SimklToken, SimklUserSettings, save_settings, save_token


def _movie() -> MediaItem:
    return MediaItem(
        id="movie-live",
        library_id="lib-live",
        type="movie",
        title="Dune: Part Two",
        sort_title="Dune: Part Two",
        year=2024,
        provider_ids={"tmdb": 693134, "imdb": "tt15239678"},
    )


def test_build_scrobble_request_movie() -> None:
    payload = build_scrobble_request(_movie(), None, 42.5)
    assert payload == {
        "progress": 42.5,
        "movie": {
            "title": "Dune: Part Two",
            "year": 2024,
            "ids": {"imdb": "tt15239678", "tmdb": "693134"},
        },
    }


def test_build_scrobble_request_from_file() -> None:
    found = {
        "type": "movie",
        "movie": {"title": "Dune", "year": 1984, "ids": {"imdb": "tt0087181"}},
    }
    assert build_scrobble_request_from_file(found, "movie", 100.0) == {
        "progress": 100.0,
        "movie": {"title": "Dune", "year": 1984, "ids": {"imdb": "tt0087181"}},
    }
    assert build_scrobble_request_from_file(None, "movie", 100.0) is None


class _FakeClient:
    def __init__(self, statuses: list[int] | None = None) -> None:
        self.statuses = statuses or []
        self.calls: list[tuple[str, dict[str, Any], bool]] = []
        self.searches: list[str] = []

    async def scrobble(
        self,
        token: SimklToken,
        payload: dict[str, Any],
        action: str,
        *,
        allow_rewatch: bool = False,
        on_token_refreshed: Any = None,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        self.calls.append((action, payload, allow_rewatch))
        status = self.statuses.pop(0) if self.statuses else 200
        return status, {"action": action}, None

    async def search_file(
        self, token: SimklToken, file_name: str, on_refresh: Any
    ) -> dict[str, Any]:
        self.searches.append(file_name)
        return {
            "type": "movie",
            "movie": {"title": "Dune", "year": 1984, "ids": {"imdb": "tt0087181"}},
        }


@pytest.mark.asyncio
async def test_live_scrobbler_start_pause_stop(db_sessionmaker: Any) -> None:
    async with db_sessionmaker() as session:
        session.add(Library(id="lib-live", name="Movies", type="movie"))
        session.add(_movie())
        await session.commit()
    await save_token(
        db_sessionmaker,
        "user-live",
        SimklToken(access_token="token", refresh_token="refresh"),
    )
    client = _FakeClient()
    scrobbler = LiveScrobbler(db_sessionmaker, client, logging.getLogger("test.simkl.live"))
    scrobbler.min_call_interval = timedelta(0)
    scrobbler._limiter = RateLimiter(scrobbler.min_call_interval)

    await scrobbler.handle("user-live", "movie-live", 10.0, "playing")
    await scrobbler.handle("user-live", "movie-live", 30.0, "playing")
    await scrobbler.handle("user-live", "movie-live", 50.0, "paused")
    await scrobbler.handle("user-live", "movie-live", 95.0, "stopped")

    assert [call[0] for call in client.calls] == ["start", "pause", "stop"]
    assert client.calls[0][1]["progress"] == 10.0
    assert client.calls[2][1]["progress"] == 95.0


@pytest.mark.asyncio
async def test_live_scrobbler_rewatch_flag_and_file_fallback(db_sessionmaker: Any) -> None:
    async with db_sessionmaker() as session:
        session.add(Library(id="lib-live", name="Movies", type="movie"))
        session.add(_movie())
        await session.commit()
    await save_token(
        db_sessionmaker,
        "user-live",
        SimklToken(access_token="token", refresh_token="refresh"),
    )
    await save_settings(db_sessionmaker, "user-live", SimklUserSettings(allow_rewatch=True))
    client = _FakeClient(statuses=[404, 200, 200])
    scrobbler = LiveScrobbler(db_sessionmaker, client, logging.getLogger("test.simkl.live"))
    scrobbler.min_call_interval = timedelta(0)
    scrobbler._limiter = RateLimiter(scrobbler.min_call_interval)

    await scrobbler.handle("user-live", "movie-live", 20.0, "playing")
    await scrobbler.handle("user-live", "movie-live", 90.0, "stopped")

    assert client.searches == [""]
    assert client.calls[1][1]["movie"]["title"] == "Dune"
    assert client.calls[-1][2] is True
