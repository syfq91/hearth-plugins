"""Pure mapping from Hearth media items to Simkl history payloads."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.db.models import MediaItem

SUPPORTED_ID_KEYS = (
    "simkl",
    "imdb",
    "tmdb",
    "tvdb",
    "mal",
    "anidb",
    "anilist",
)

# Simkl only accepts these two identifiers on a bare episode entry.
EPISODE_ID_KEYS = ("tvdb", "anidb")


def simkl_ids(provider_ids: dict[str, Any] | None) -> dict[str, Any]:
    """Copy only identifier keys Simkl accepts, with Simkl's expected types."""
    ids: dict[str, Any] = {}
    for key in SUPPORTED_ID_KEYS:
        value = (provider_ids or {}).get(key)
        if value in (None, ""):
            continue
        if key == "simkl":
            try:
                ids[key] = int(value)
            except (TypeError, ValueError):
                continue
        else:
            ids[key] = str(value)
    return ids


def episode_ids(provider_ids: dict[str, Any] | None) -> dict[str, str]:
    """Return episode-level identifiers Simkl accepts next to a season/number."""
    ids = simkl_ids(provider_ids)
    return {key: ids[key] for key in EPISODE_ID_KEYS if key in ids}


def _stamp(watched_at: datetime) -> str:
    return watched_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identified(title: str, year: int | None, ids: dict[str, Any]) -> dict[str, Any]:
    """Simkl falls back to title and year when no usable id is available."""
    payload: dict[str, Any] = {"title": title, "year": year}
    if ids:
        payload["ids"] = ids
    return payload


def build_history_payload(
    item: MediaItem,
    series_item: MediaItem | None,
    watched_at: datetime,
) -> dict[str, Any] | None:
    """Build a ``/sync/history`` body, or None when the item cannot be matched.

    ``series_item`` is the parent series for episode and season items. Simkl
    identifies an episode through the show plus its season/number coordinates.
    """
    media_type = item.type
    stamp = _stamp(watched_at)

    if media_type == "movie":
        movie = _identified(item.title, item.year, simkl_ids(item.provider_ids))
        movie["watched_at"] = stamp
        return {"movies": [movie]}

    if media_type not in ("series", "season", "episode"):
        return None

    show = series_item if series_item is not None else (item if media_type == "series" else None)
    if show is None:
        return None

    show_object: dict[str, Any] = _identified(show.title, show.year, simkl_ids(show.provider_ids))

    if media_type == "series":
        show_object["watched_at"] = stamp
        return {"shows": [show_object]}

    if media_type == "season":
        season_number = item.season.season_number if item.season is not None else None
        if season_number is None:
            return None
        show_object["seasons"] = [{"number": season_number, "watched_at": stamp}]
        return {"shows": [show_object]}

    episode = item.episode
    if episode is None or episode.episode_number is None:
        return None
    season_number = episode.season_number
    if season_number is None and episode.season is not None:
        season_number = episode.season.season_number
    if season_number is None:
        return None
    entry: dict[str, Any] = {"number": episode.episode_number, "watched_at": stamp}
    episode_identifiers = episode_ids(item.provider_ids)
    if episode_identifiers:
        entry["ids"] = episode_identifiers
    show_object["seasons"] = [{"number": season_number, "episodes": [entry]}]
    return {"shows": [show_object]}
