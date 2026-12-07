"""Per-user OpenSubsonic state (play queue, bookmarks, ratings) in Hearth's Setting table."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Setting

QUEUE_PREFIX = "opensubsonic.queue."
BOOKMARKS_PREFIX = "opensubsonic.bookmarks."
RATINGS_PREFIX = "opensubsonic.ratings."


async def _load_json_setting(session: AsyncSession, key: str) -> Any:
    row = await session.get(Setting, key)
    if row is None or not row.value:
        return None
    try:
        return json.loads(row.value)
    except ValueError:
        return None


async def _save_json_setting(session: AsyncSession, key: str, value: Any) -> None:
    encoded = json.dumps(value)
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=encoded))
    else:
        row.value = encoded
    await session.commit()


async def get_play_queue(session: AsyncSession, user_id: str) -> dict[str, Any] | None:
    """Return the user's persisted play queue, or None if unset."""
    data = await _load_json_setting(session, f"{QUEUE_PREFIX}{user_id}")
    return data if isinstance(data, dict) else None


async def save_play_queue(session: AsyncSession, user_id: str, queue: dict[str, Any]) -> None:
    """Persist the user's play queue."""
    await _save_json_setting(session, f"{QUEUE_PREFIX}{user_id}", queue)


async def get_bookmarks(session: AsyncSession, user_id: str) -> list[dict[str, Any]]:
    """Return the user's saved bookmarks."""
    data = await _load_json_setting(session, f"{BOOKMARKS_PREFIX}{user_id}")
    return data if isinstance(data, list) else []


async def save_bookmarks(
    session: AsyncSession, user_id: str, bookmarks: list[dict[str, Any]]
) -> None:
    """Persist the user's bookmarks."""
    await _save_json_setting(session, f"{BOOKMARKS_PREFIX}{user_id}", bookmarks)


async def get_ratings(session: AsyncSession, user_id: str) -> dict[str, int]:
    """Return a mapping of item_id -> rating (1..5)."""
    data = await _load_json_setting(session, f"{RATINGS_PREFIX}{user_id}")
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}


async def set_rating(session: AsyncSession, user_id: str, item_id: str, rating: int) -> None:
    """Set or clear (rating=0) a user's 1..5 rating for an item."""
    ratings = await get_ratings(session, user_id)
    if rating <= 0:
        ratings.pop(item_id, None)
    else:
        ratings[item_id] = max(1, min(5, rating))
    await _save_json_setting(session, f"{RATINGS_PREFIX}{user_id}", ratings)
