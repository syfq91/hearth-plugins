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
    "slug",
    "netflix",
)

MOVIE_ID_KEYS = ("simkl", "imdb", "tmdb", "tvdb", "slug", "netflix")
SHOW_ID_KEYS = MOVIE_ID_KEYS + ("mal", "anidb", "anilist")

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


def episode_ids(provider_ids: dict[str, Any] | None) -> dict[str, Any]:
    """Return episode-level identifiers Simkl accepts next to a season/number."""
    ids = simkl_ids(provider_ids)
    return {key: ids[key] for key in EPISODE_ID_KEYS if key in ids}


def _subset(ids: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any] | None:
    subset = {key: ids[key] for key in keys if key in ids}
    return subset or None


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


def build_scrobble_request(
    item: MediaItem,
    series_item: MediaItem | None,
    progress: float,
) -> dict[str, Any] | None:
    """Build a ``/scrobble/*`` body for a movie or episode.

    Simkl identifies live playback by movie, or by show plus season and episode
    number. Seasons and series have no live form and are returned as None.
    """
    percent = min(100.0, max(0.0, float(progress)))
    ids = simkl_ids(item.provider_ids)

    if item.type == "movie":
        title = item.movie.original_title if item.movie is not None else None
        movie: dict[str, Any] = {"title": title or item.title, "year": item.year}
        movie_ids = _subset(ids, MOVIE_ID_KEYS)
        if movie_ids:
            movie["ids"] = movie_ids
        return {"progress": percent, "movie": movie}

    if item.type != "episode" or item.episode is None:
        return None
    episode = item.episode
    if episode.episode_number is None:
        return None
    season_number = episode.season_number
    if season_number is None and episode.season is not None:
        season_number = episode.season.season_number
    if season_number is None:
        return None

    if series_item is None:
        return None
    show = series_item
    show_body: dict[str, Any] = {"title": show.title, "year": show.year}
    show_ids = _subset(simkl_ids(show.provider_ids), SHOW_ID_KEYS)
    if show_ids:
        show_body["ids"] = show_ids
    episode_body: dict[str, Any] = {"season": season_number, "number": episode.episode_number}
    episode_ids_body = _subset(ids, EPISODE_ID_KEYS)
    if episode_ids_body:
        episode_body["ids"] = episode_ids_body
    return {"progress": percent, "show": show_body, "episode": episode_body}


def build_scrobble_request_from_file(
    found: dict[str, Any] | None,
    item_type: str,
    progress: float,
) -> dict[str, Any] | None:
    """Build a scrobble body from Simkl's own ``/search/file`` response."""
    if not found:
        return None
    percent = min(100.0, max(0.0, float(progress)))
    found_type = str(found.get("type") or "").lower()

    if item_type == "movie" and found_type == "movie":
        movie = found.get("movie") if isinstance(found.get("movie"), dict) else {}
        body: dict[str, Any] = {"title": movie.get("title") or "", "year": movie.get("year")}
        ids = _subset(simkl_ids(movie.get("ids")), MOVIE_ID_KEYS)
        if ids:
            body["ids"] = ids
        return {"progress": percent, "movie": body}

    if item_type == "episode" and found_type == "episode":
        show = found.get("show") if isinstance(found.get("show"), dict) else {}
        episode = found.get("episode") if isinstance(found.get("episode"), dict) else {}
        if not show or not episode:
            return None
        show_body: dict[str, Any] = {"title": show.get("title") or "", "year": show.get("year")}
        show_ids = _subset(simkl_ids(show.get("ids")), SHOW_ID_KEYS)
        if show_ids:
            show_body["ids"] = show_ids
        try:
            season_number = int(episode["season"])
            number = int(episode["episode"])
        except (KeyError, TypeError, ValueError):
            return None
        return {
            "progress": percent,
            "show": show_body,
            "episode": {"season": season_number, "number": number},
        }
    return None
