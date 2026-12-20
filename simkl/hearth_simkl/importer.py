"""Apply a Simkl watch-history response to one Hearth user's library state."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Episode, LibraryAccess, MediaItem, User, UserItemState
from hearth_simkl.client import SimklAllItems
from hearth_simkl.mapping import SUPPORTED_ID_KEYS

_DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse_date(value: Any) -> datetime | None:
    """Read a Simkl timestamp, rejecting its 'date unknown' sentinel."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.strptime(value, _DATE_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None
    return parsed if parsed.year >= 2000 else None


def _provider_keys(ids: dict[str, Any] | None) -> list[str]:
    keys: list[str] = []
    for key in SUPPORTED_ID_KEYS:
        value = (ids or {}).get(key)
        if value not in (None, ""):
            keys.append(f"{key}:{value}")
    return keys


@dataclass
class _Index:
    movies: dict[str, str] = field(default_factory=dict)
    series: dict[str, str] = field(default_factory=dict)
    episodes: dict[str, str] = field(default_factory=dict)
    episodes_by_tvdb: dict[str, str] = field(default_factory=dict)

    def _add(self, target: dict[str, str], key: str, item_id: str) -> None:
        target.setdefault(key, item_id)

    def find(self, target: dict[str, str], ids: dict[str, Any] | None) -> str | None:
        for key in _provider_keys(ids):
            found = target.get(key)
            if found is not None:
                return found
        return None


async def _build_index(session: AsyncSession, user_id: str) -> _Index:
    user = await session.get(User, user_id)
    is_admin = user is not None and user.role == "admin"
    statement = select(MediaItem).where(MediaItem.type.in_(("movie", "series")))
    if not is_admin:
        statement = statement.join(
            LibraryAccess, LibraryAccess.library_id == MediaItem.library_id
        ).where(LibraryAccess.user_id == user_id)

    index = _Index()
    for item in await session.scalars(statement):
        keys = _provider_keys(item.provider_ids)
        if item.type == "movie":
            for key in keys:
                index._add(index.movies, key, item.id)
        elif item.type == "series":
            for key in keys:
                index._add(index.series, key, item.id)

    ep_statement = select(Episode, MediaItem.provider_ids).join(
        MediaItem, MediaItem.id == Episode.item_id
    )
    if not is_admin:
        ep_statement = ep_statement.join(
            LibraryAccess, LibraryAccess.library_id == MediaItem.library_id
        ).where(LibraryAccess.user_id == user_id)
    rows = await session.execute(ep_statement)
    for episode, provider_ids in rows:
        tvdb = (provider_ids or {}).get("tvdb")
        if tvdb not in (None, ""):
            index._add(index.episodes_by_tvdb, f"tvdb:{tvdb}", episode.item_id)
        if (
            episode.series_id
            and episode.season_number is not None
            and episode.episode_number is not None
        ):
            key = f"{episode.series_id}:{episode.season_number}:{episode.episode_number}"
            index._add(index.episodes, key, episode.item_id)
    return index


def _entry_ids(entry: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any] | None:
    for key in keys:
        obj = entry.get(key)
        if isinstance(obj, dict):
            ids = obj.get("ids")
            if isinstance(ids, dict):
                return ids
    return None


def _episode_coords(
    entry: dict[str, Any], season: dict[str, Any], episode: dict[str, Any]
) -> tuple[int | None, Any]:
    tvdb = episode.get("tvdb")
    if isinstance(tvdb, dict):
        try:
            season_number = int(tvdb["season"])
            number = int(tvdb["episode"])
            if season_number > 0 or number > 0:
                return season_number, number
        except (KeyError, TypeError, ValueError):
            pass
    return season.get("number"), episode.get("number")


def _record_mark(
    marks: dict[str, datetime | None],
    item_id: str,
    watched_at: datetime | None,
) -> None:
    if item_id not in marks:
        marks[item_id] = watched_at
        return
    existing = marks[item_id]
    if watched_at is not None and (existing is None or watched_at > existing):
        marks[item_id] = watched_at


def _normalize_tvdb_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip().isdigit():
        return value.strip()
    return None


def collect_marks(index: _Index, all_items: SimklAllItems) -> dict[str, datetime | None]:
    """Return item id -> last watched date for every Simkl watch in the library."""
    marks: dict[str, datetime | None] = {}

    for source, anime in ((all_items.movies, False), (all_items.anime, True)):
        for entry in source:
            status = str(entry.get("status") or "").lower()
            if status != "completed":
                continue
            is_movie = (
                str(entry.get("anime_type") or "").lower() == "movie"
                if anime
                else True
            )
            if not is_movie:
                continue
            ids = _entry_ids(entry, ("movie", "show"))
            item_id = index.find(index.movies, ids)
            if item_id:
                _record_mark(marks, item_id, parse_date(entry.get("last_watched_at")))

    for source in (all_items.shows, all_items.anime):
        for entry in source:
            if str(entry.get("anime_type") or "").lower() == "movie":
                continue
            show_ids = _entry_ids(entry, ("show",))
            series_id = index.find(index.series, show_ids)
            seasons = entry.get("seasons")
            if not isinstance(seasons, list):
                continue
            fallback = parse_date(entry.get("last_watched_at"))
            for season in seasons:
                if not isinstance(season, dict) or not isinstance(season.get("episodes"), list):
                    continue
                for episode in season["episodes"]:
                    if not isinstance(episode, dict):
                        continue
                    tvdb_id = _normalize_tvdb_id(
                        (episode.get("ids") or {}).get("tvdb_id")
                        if isinstance(episode.get("ids"), dict)
                        else None
                    )
                    item_id = (
                        index.episodes_by_tvdb.get(f"tvdb:{tvdb_id}")
                        if tvdb_id is not None
                        else None
                    )
                    if item_id is None and series_id is not None:
                        season_number, number = _episode_coords(entry, season, episode)
                        if season_number is not None and number is not None:
                            item_id = index.episodes.get(f"{series_id}:{season_number}:{number}")
                    if item_id:
                        _record_mark(
                            marks,
                            item_id,
                            parse_date(episode.get("watched_at")) or fallback,
                        )
    return marks


async def apply_import(
    sessionmaker: async_sessionmaker[AsyncSession],
    user_id: str,
    all_items: SimklAllItems,
) -> dict[str, int]:
    """Mark library items watched from a Simkl history response."""
    async with sessionmaker() as session:
        marks = collect_marks(await _build_index(session, user_id), all_items)
        item_ids = list(marks.keys())
        existing_states: dict[str, UserItemState] = {}
        chunk_size = 500
        for start in range(0, len(item_ids), chunk_size):
            batch = item_ids[start : start + chunk_size]
            rows = await session.scalars(
                select(UserItemState).where(
                    UserItemState.user_id == user_id,
                    UserItemState.item_id.in_(batch),
                )
            )
            for state in rows:
                existing_states[state.item_id] = state

        counts = {"marked": 0, "already_played": 0}
        for item_id, watched_at in marks.items():
            state = existing_states.get(item_id)
            if state is None:
                state = UserItemState(user_id=user_id, item_id=item_id)
                session.add(state)
                existing_states[item_id] = state
            elif state.played:
                counts["already_played"] += 1
                continue
            state.played = True
            state.play_count = max(state.play_count or 0, 1)
            state.position_ms = 0
            if watched_at is not None:
                state.last_played_at = watched_at
            counts["marked"] += 1
        await session.commit()
        return counts


__all__ = ["apply_import", "collect_marks", "parse_date"]
