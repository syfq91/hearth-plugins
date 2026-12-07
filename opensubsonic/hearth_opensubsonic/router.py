"""OpenSubsonic-compatible FastAPI router exposing Hearth music libraries."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.stream import stream_media_file
from app.core.deps import (
    ImagePipelineDep,
    KeysDep,
    LoginLimiterDep,
    SettingsDep,
    Viewer,
    user_can_access_library,
)
from app.core.ids import uuid7
from app.db.base import utcnow
from app.db.models import (
    Album,
    Artist,
    Genre,
    ItemGenre,
    Library,
    LibraryPath,
    MediaItem,
    Playlist,
    PlaylistItem,
    Track,
    User,
    UserItemState,
)
from app.db.models import Image as ImageModel
from app.db.session import SessionDep
from app.services.libraries import path_is_within_roots
from app.services.ratings import is_rating_permitted
from hearth_opensubsonic import store
from hearth_opensubsonic.auth import (
    SubsonicParams,
    authenticate_subsonic_user,
    extract_subsonic_params,
)
from hearth_opensubsonic.config import OpenSubsonicConfig
from hearth_opensubsonic.mapper import (
    album_to_id3,
    artist_to_id3,
    format_subsonic_datetime,
    playlist_to_dto,
    track_to_child,
)
from hearth_opensubsonic.responses import SubsonicError, subsonic_error, subsonic_ok

logger = logging.getLogger("hearth.plugins.opensubsonic")

_TRANSCODE_MUXER = {
    "mp3": ("mp3", "libmp3lame", "audio/mpeg"),
    "opus": ("opus", "libopus", "audio/opus"),
    "ogg": ("ogg", "libvorbis", "audio/ogg"),
    "aac": ("adts", "aac", "audio/aac"),
    "flac": ("flac", "flac", "audio/flac"),
    "wav": ("wav", "pcm_s16le", "audio/wav"),
}


def _get_config(request: Request) -> OpenSubsonicConfig:
    manager = getattr(request.app.state, "plugin_manager", None)
    if manager is not None:
        plugin = manager.get_plugin("org.hearth.plugins.opensubsonic")
        if plugin is not None and isinstance(plugin.config, OpenSubsonicConfig):
            return plugin.config
    return OpenSubsonicConfig()


def _music_load_options() -> list[Any]:
    return [
        selectinload(MediaItem.artist).selectinload(Artist.albums),
        selectinload(MediaItem.album).selectinload(Album.artist).selectinload(Artist.item),
        selectinload(MediaItem.album).selectinload(Album.tracks),
        selectinload(MediaItem.track)
        .selectinload(Track.album)
        .selectinload(Album.item)
        .selectinload(MediaItem.images),
        selectinload(MediaItem.track).selectinload(Track.artist).selectinload(Artist.item),
        selectinload(MediaItem.track).selectinload(Track.file),
        selectinload(MediaItem.files),
        selectinload(MediaItem.images),
        selectinload(MediaItem.genres),
    ]


async def _music_library_ids(
    session: AsyncSession,
    user: User,
    *,
    music_folder_id: str | None = None,
) -> list[str]:
    stmt = select(Library.id).where(Library.type == "music")
    all_music = list(await session.scalars(stmt))
    if user.role == "admin":
        accessible = all_music
    else:
        accessible = [lid for lid in all_music if await user_can_access_library(session, user, lid)]
    if music_folder_id:
        return [lid for lid in accessible if lid == music_folder_id]
    return accessible


async def _load_states_map(
    session: AsyncSession,
    user_id: str,
    item_ids: list[str],
) -> dict[str, UserItemState]:
    if not item_ids:
        return {}
    rows = await session.scalars(
        select(UserItemState).where(
            UserItemState.user_id == user_id,
            UserItemState.item_id.in_(item_ids),
        )
    )
    return {row.item_id: row for row in rows}


async def _load_or_create_state(
    session: AsyncSession,
    user_id: str,
    item_id: str,
) -> UserItemState:
    state = await session.get(UserItemState, (user_id, item_id))
    if state is None:
        state = UserItemState(
            user_id=user_id,
            item_id=item_id,
            played=False,
            position_ms=0,
            play_count=0,
            favorite=False,
        )
        session.add(state)
    return state


async def _load_authorized_item(
    session: AsyncSession,
    user: User,
    item_id: str,
    *,
    expected_types: set[str] | None = None,
) -> MediaItem:
    item = await session.scalar(
        select(MediaItem).options(*_music_load_options()).where(MediaItem.id == item_id)
    )
    if item is None or not await user_can_access_library(session, user, item.library_id):
        raise SubsonicError(70, "Requested data was not found")
    if not is_rating_permitted(item.content_rating, user.max_rating):
        raise SubsonicError(70, "Requested data was not found")
    if expected_types and item.type not in expected_types:
        raise SubsonicError(70, "Requested data was not found")
    return item


def _strip_ignored_article(name: str, ignored: set[str]) -> str:
    parts = name.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ignored:
        return parts[1]
    return name.strip()


def _index_letter(name: str, ignored: set[str]) -> str:
    cleaned = _strip_ignored_article(name, ignored)
    if not cleaned:
        return "#"
    ch = cleaned[0].upper()
    return ch if "A" <= ch <= "Z" else "#"


def create_opensubsonic_router() -> APIRouter:
    """Construct the OpenSubsonic APIRouter."""
    router = APIRouter(tags=["opensubsonic"])

    def rest_endpoint(
        *paths: str,
    ) -> Callable[
        [Callable[..., Coroutine[Any, Any, Response]]],
        Callable[..., Coroutine[Any, Any, Response]],
    ]:
        def decorator(
            fn: Callable[..., Coroutine[Any, Any, Response]],
        ) -> Callable[..., Coroutine[Any, Any, Response]]:
            async def wrapper(
                request: Request,
                settings: SettingsDep,
                keys: KeysDep,
                limiter: LoginLimiterDep,
                session: SessionDep,
                pipeline: ImagePipelineDep,
            ) -> Response:
                params = await extract_subsonic_params(request)
                try:
                    return await fn(
                        request=request,
                        params=params,
                        settings=settings,
                        keys=keys,
                        limiter=limiter,
                        session=session,
                        pipeline=pipeline,
                    )
                except SubsonicError as exc:
                    return subsonic_error(
                        exc.code, exc.message, fmt=params.fmt, callback=params.callback
                    )

            wrapper.__name__ = fn.__name__
            for path in paths:
                for suffix in ("", ".view"):
                    router.add_api_route(
                        f"/rest{path}{suffix}",
                        wrapper,
                        methods=["GET", "POST"],
                    )
            return wrapper

        return decorator

    async def _auth(
        params: SubsonicParams,
        request: Request,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
    ) -> User:
        return await authenticate_subsonic_user(
            params,
            request=request,
            settings=settings,
            key=keys.jwt,
            limiter=limiter,
            session=session,
        )

    # ------------------------------------------------------------------
    # System & Authentication
    # ------------------------------------------------------------------

    @rest_endpoint("/ping")
    async def ping(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        await _auth(params, request, settings, keys, limiter, session)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getLicense")
    async def get_license(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        await _auth(params, request, settings, keys, limiter, session)
        return subsonic_ok(
            {"license": {"valid": True, "email": "admin@hearth.local"}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getOpenSubsonicExtensions")
    async def get_opensubsonic_extensions(
        params: SubsonicParams,
        **_kwargs: Any,
    ) -> Response:
        extensions = [
            {"name": "transcodeOffset", "versions": [1]},
            {"name": "formPost", "versions": [1]},
            {"name": "songLyrics", "versions": [1]},
            {"name": "apiKeyAuthentication", "versions": [1]},
            {"name": "indexBasedQueue", "versions": [1]},
        ]
        return subsonic_ok(
            {"openSubsonicExtensions": extensions},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/tokenInfo")
    async def token_info(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        return subsonic_ok(
            {"tokenInfo": {"username": user.username}},
            fmt=params.fmt,
            callback=params.callback,
        )

    def _user_dto(user: User, folder_ids: list[str]) -> dict[str, Any]:
        is_admin = user.role == "admin"
        return {
            "username": user.username,
            "scrobblingEnabled": True,
            "adminRole": is_admin,
            "settingsRole": True,
            "downloadRole": True,
            "uploadRole": False,
            "playlistRole": True,
            "coverArtRole": True,
            "commentRole": False,
            "podcastRole": False,
            "streamRole": True,
            "jukeboxRole": False,
            "shareRole": False,
            "videoConversionRole": False,
            "folder": folder_ids,
        }

    @rest_endpoint("/getUser")
    async def get_user(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        target_username = (params.get("username") or user.username).strip().lower()
        if target_username != user.username and user.role != "admin":
            raise SubsonicError(50, "User is not authorized for the given operation")
        target = (
            user
            if target_username == user.username
            else await session.scalar(select(User).where(User.username == target_username))
        )
        if target is None:
            raise SubsonicError(70, "User not found")
        folders = await _music_library_ids(session, target)
        return subsonic_ok(
            {"user": _user_dto(target, folders)},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getUsers")
    async def get_users(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        if user.role == "admin":
            users = list(await session.scalars(select(User).order_by(User.username.asc())))
        else:
            users = [user]
        dtos = [_user_dto(u, await _music_library_ids(session, u)) for u in users]
        return subsonic_ok({"users": {"user": dtos}}, fmt=params.fmt, callback=params.callback)

    # ------------------------------------------------------------------
    # Browsing
    # ------------------------------------------------------------------

    @rest_endpoint("/getMusicFolders")
    async def get_music_folders(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        lib_ids = await _music_library_ids(session, user)
        libs = (
            list(
                await session.scalars(
                    select(Library).where(Library.id.in_(lib_ids)).order_by(Library.name.asc())
                )
            )
            if lib_ids
            else []
        )
        folders = [{"id": lib.id, "name": lib.name} for lib in libs]
        return subsonic_ok(
            {"musicFolders": {"musicFolder": folders}},
            fmt=params.fmt,
            callback=params.callback,
        )

    async def _build_artist_indexes(
        session: AsyncSession,
        user: User,
        cfg: OpenSubsonicConfig,
        *,
        music_folder_id: str | None = None,
    ) -> list[dict[str, Any]]:
        lib_ids = await _music_library_ids(session, user, music_folder_id=music_folder_id)
        if not lib_ids:
            return []
        artists = list(
            await session.scalars(
                select(MediaItem)
                .options(*_music_load_options())
                .where(MediaItem.library_id.in_(lib_ids), MediaItem.type == "artist")
                .order_by(MediaItem.sort_title.asc(), MediaItem.title.asc())
            )
        )
        states = await _load_states_map(session, user.id, [a.id for a in artists])
        ignored = {w.lower() for w in cfg.ignored_articles.split() if w.strip()}
        grouped: dict[str, list[dict[str, Any]]] = {}
        for artist in artists:
            letter = _index_letter(artist.title, ignored)
            grouped.setdefault(letter, []).append(
                artist_to_id3(artist, state=states.get(artist.id))
            )
        ordered_keys = sorted(k for k in grouped if k != "#") + (["#"] if "#" in grouped else [])
        return [{"name": k, "artist": grouped[k]} for k in ordered_keys]

    @rest_endpoint("/getIndexes")
    async def get_indexes(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        cfg = _get_config(request)
        indexes = await _build_artist_indexes(
            session, user, cfg, music_folder_id=params.get("musicFolderId")
        )
        return subsonic_ok(
            {
                "indexes": {
                    "lastModified": int(utcnow().timestamp() * 1000),
                    "ignoredArticles": cfg.ignored_articles,
                    "index": indexes,
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getArtists")
    async def get_artists(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        cfg = _get_config(request)
        indexes = await _build_artist_indexes(
            session, user, cfg, music_folder_id=params.get("musicFolderId")
        )
        return subsonic_ok(
            {"artists": {"ignoredArticles": cfg.ignored_articles, "index": indexes}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getArtist")
    async def get_artist(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        artist_id = params.get("id")
        if not artist_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        artist = await _load_authorized_item(session, user, artist_id, expected_types={"artist"})
        albums = list(
            await session.scalars(
                select(MediaItem)
                .join(Album, Album.item_id == MediaItem.id)
                .options(*_music_load_options())
                .where(Album.artist_id == artist.id)
                .order_by(MediaItem.year.asc(), MediaItem.title.asc())
            )
        )
        states = await _load_states_map(session, user.id, [artist.id, *(a.id for a in albums)])
        ratings = await store.get_ratings(session, user.id)
        dto = artist_to_id3(artist, state=states.get(artist.id), album_count=len(albums))
        dto["album"] = [
            album_to_id3(a, state=states.get(a.id), user_rating=ratings.get(a.id)) for a in albums
        ]
        return subsonic_ok({"artist": dto}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getAlbum")
    async def get_album(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        album_id = params.get("id")
        if not album_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        album = await _load_authorized_item(session, user, album_id, expected_types={"album"})
        songs = list(
            await session.scalars(
                select(MediaItem)
                .join(Track, Track.item_id == MediaItem.id)
                .options(*_music_load_options())
                .where(Track.album_id == album.id)
                .order_by(Track.disc_number.asc(), Track.track_number.asc(), MediaItem.title.asc())
            )
        )
        states = await _load_states_map(session, user.id, [album.id, *(s.id for s in songs)])
        ratings = await store.get_ratings(session, user.id)
        dto = album_to_id3(
            album,
            state=states.get(album.id),
            song_count=len(songs),
            user_rating=ratings.get(album.id),
        )
        dto["song"] = [
            track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id)) for s in songs
        ]
        return subsonic_ok({"album": dto}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getSong")
    async def get_song(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        song_id = params.get("id")
        if not song_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        song = await _load_authorized_item(session, user, song_id, expected_types={"track"})
        state = await session.get(UserItemState, (user.id, song.id))
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {"song": track_to_child(song, state=state, user_rating=ratings.get(song.id))},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getMusicDirectory")
    async def get_music_directory(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        dir_id = params.get("id")
        if not dir_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")

        lib = await session.get(Library, dir_id)
        if (
            lib is not None
            and lib.type == "music"
            and await user_can_access_library(session, user, lib.id)
        ):
            artists = list(
                await session.scalars(
                    select(MediaItem)
                    .options(*_music_load_options())
                    .where(MediaItem.library_id == lib.id, MediaItem.type == "artist")
                    .order_by(MediaItem.sort_title.asc())
                )
            )
            children = [
                {"id": a.id, "parent": lib.id, "title": a.title, "isDir": True} for a in artists
            ]
            return subsonic_ok(
                {"directory": {"id": lib.id, "name": lib.name, "child": children}},
                fmt=params.fmt,
                callback=params.callback,
            )

        item = await _load_authorized_item(
            session, user, dir_id, expected_types={"artist", "album"}
        )
        ratings = await store.get_ratings(session, user.id)
        if item.type == "artist":
            albums = list(
                await session.scalars(
                    select(MediaItem)
                    .join(Album, Album.item_id == MediaItem.id)
                    .options(*_music_load_options())
                    .where(Album.artist_id == item.id)
                    .order_by(MediaItem.year.asc(), MediaItem.title.asc())
                )
            )
            children = [
                {
                    "id": a.id,
                    "parent": item.id,
                    "title": a.title,
                    "artist": item.title,
                    "year": a.year,
                    "coverArt": a.id if a.images else None,
                    "isDir": True,
                }
                for a in albums
            ]
            return subsonic_ok(
                {"directory": {"id": item.id, "name": item.title, "child": children}},
                fmt=params.fmt,
                callback=params.callback,
            )

        songs = list(
            await session.scalars(
                select(MediaItem)
                .join(Track, Track.item_id == MediaItem.id)
                .options(*_music_load_options())
                .where(Track.album_id == item.id)
                .order_by(Track.disc_number.asc(), Track.track_number.asc())
            )
        )
        states = await _load_states_map(session, user.id, [s.id for s in songs])
        children = [
            track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id)) for s in songs
        ]
        return subsonic_ok(
            {"directory": {"id": item.id, "name": item.title, "child": children}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getGenres")
    async def get_genres(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        lib_ids = await _music_library_ids(session, user)
        if not lib_ids:
            return subsonic_ok({"genres": {"genre": []}}, fmt=params.fmt, callback=params.callback)

        rows = (
            await session.execute(
                select(Genre.name, MediaItem.type, func.count(MediaItem.id))
                .join(ItemGenre, ItemGenre.genre_id == Genre.id)
                .join(MediaItem, MediaItem.id == ItemGenre.item_id)
                .where(MediaItem.library_id.in_(lib_ids))
                .group_by(Genre.name, MediaItem.type)
                .order_by(Genre.name.asc())
            )
        ).all()
        counts: dict[str, dict[str, int]] = {}
        for gname, mtype, cnt in rows:
            entry = counts.setdefault(gname, {"songCount": 0, "albumCount": 0})
            if mtype == "track":
                entry["songCount"] += int(cnt)
            elif mtype == "album":
                entry["albumCount"] += int(cnt)
        genre_list = [
            {"value": name, "songCount": vals["songCount"], "albumCount": vals["albumCount"]}
            for name, vals in sorted(counts.items())
        ]
        return subsonic_ok(
            {"genres": {"genre": genre_list}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getArtistInfo", "/getArtistInfo2")
    async def get_artist_info(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        artist_id = params.get("id")
        if not artist_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        artist = await _load_authorized_item(session, user, artist_id, expected_types={"artist"})
        info: dict[str, Any] = {
            "biography": artist.overview
            or (artist.artist.disambiguation if artist.artist else None)
            or "",
            "similarArtist": [],
        }
        if artist.artist and artist.artist.musicbrainz_id:
            info["musicBrainzId"] = artist.artist.musicbrainz_id
        key_name = "artistInfo2" if "2" in request.url.path else "artistInfo"
        return subsonic_ok({key_name: info}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getAlbumInfo", "/getAlbumInfo2")
    async def get_album_info(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        album_id = params.get("id")
        if not album_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        album = await _load_authorized_item(session, user, album_id, expected_types={"album"})
        info: dict[str, Any] = {"notes": album.overview or ""}
        if album.album and album.album.musicbrainz_id:
            info["musicBrainzId"] = album.album.musicbrainz_id
        key_name = "albumInfo"
        return subsonic_ok({key_name: info}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getTopSongs")
    async def get_top_songs(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        artist_name = params.get("artist")
        if not artist_name:
            raise SubsonicError(10, "Required parameter 'artist' is missing")
        count = max(1, min(params.get_int("count", 50) or 50, 500))
        lib_ids = await _music_library_ids(session, user)
        if not lib_ids:
            return subsonic_ok({"topSongs": {"song": []}}, fmt=params.fmt, callback=params.callback)
        songs = list(
            await session.scalars(
                select(MediaItem)
                .join(Track, Track.item_id == MediaItem.id)
                .join(Artist, Artist.item_id == Track.artist_id)
                .join(MediaItem, MediaItem.id == Artist.item_id, isouter=False)
                .where(MediaItem.library_id.in_(lib_ids))
                .limit(0)
            )
        )
        # Simpler query using artist_id matching artist title
        artist_ids = list(
            await session.scalars(
                select(MediaItem.id).where(
                    MediaItem.library_id.in_(lib_ids),
                    MediaItem.type == "artist",
                    func.lower(MediaItem.title) == artist_name.strip().lower(),
                )
            )
        )
        songs = (
            list(
                await session.scalars(
                    select(MediaItem)
                    .join(Track, Track.item_id == MediaItem.id)
                    .outerjoin(
                        UserItemState,
                        (UserItemState.item_id == MediaItem.id)
                        & (UserItemState.user_id == user.id),
                    )
                    .options(*_music_load_options())
                    .where(Track.artist_id.in_(artist_ids))
                    .order_by(
                        func.coalesce(UserItemState.play_count, 0).desc(), MediaItem.title.asc()
                    )
                    .limit(count)
                )
            )
            if artist_ids
            else []
        )
        states = await _load_states_map(session, user.id, [s.id for s in songs])
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {
                "topSongs": {
                    "song": [
                        track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id))
                        for s in songs
                    ]
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getSimilarSongs", "/getSimilarSongs2")
    async def get_similar_songs(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        item_id = params.get("id")
        if not item_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        count = max(1, min(params.get_int("count", 50) or 50, 500))
        lib_ids = await _music_library_ids(session, user)
        songs = (
            list(
                await session.scalars(
                    select(MediaItem)
                    .options(*_music_load_options())
                    .where(
                        MediaItem.library_id.in_(lib_ids),
                        MediaItem.type == "track",
                        MediaItem.id != item_id,
                    )
                    .order_by(func.random())
                    .limit(count)
                )
            )
            if lib_ids
            else []
        )
        states = await _load_states_map(session, user.id, [s.id for s in songs])
        ratings = await store.get_ratings(session, user.id)
        key_name = "similarSongs2" if "2" in request.url.path else "similarSongs"
        return subsonic_ok(
            {
                key_name: {
                    "song": [
                        track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id))
                        for s in songs
                    ]
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    # ------------------------------------------------------------------
    # Album / Song Lists
    # ------------------------------------------------------------------

    @rest_endpoint("/getAlbumList", "/getAlbumList2")
    async def get_album_list(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        list_type = (params.get("type") or "").strip()
        if not list_type:
            raise SubsonicError(10, "Required parameter 'type' is missing")
        size = max(1, min(params.get_int("size", 10) or 10, 500))
        offset = max(0, params.get_int("offset", 0) or 0)
        lib_ids = await _music_library_ids(
            session, user, music_folder_id=params.get("musicFolderId")
        )
        key_name = "albumList2" if "2" in request.url.path else "albumList"
        if not lib_ids:
            return subsonic_ok({key_name: {"album": []}}, fmt=params.fmt, callback=params.callback)

        stmt = (
            select(MediaItem)
            .outerjoin(Album, Album.item_id == MediaItem.id)
            .where(MediaItem.library_id.in_(lib_ids), MediaItem.type == "album")
        )
        lt = list_type.lower()
        if lt == "random":
            stmt = stmt.order_by(func.random())
        elif lt == "newest":
            stmt = stmt.order_by(MediaItem.added_at.desc())
        elif lt == "alphabeticalbyname":
            stmt = stmt.order_by(MediaItem.sort_title.asc(), MediaItem.title.asc())
        elif lt == "alphabeticalbyartist":
            stmt = stmt.order_by(func.coalesce(Album.album_artist, "").asc(), MediaItem.title.asc())
        elif lt == "starred":
            stmt = stmt.join(
                UserItemState,
                (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
            ).where(UserItemState.favorite.is_(True))
        elif lt == "frequent":
            stmt = stmt.outerjoin(
                UserItemState,
                (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
            ).order_by(func.coalesce(UserItemState.play_count, 0).desc())
        elif lt == "recent":
            stmt = (
                stmt.join(
                    UserItemState,
                    (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
                )
                .where(UserItemState.last_played_at.is_not(None))
                .order_by(UserItemState.last_played_at.desc())
            )
        elif lt == "byyear":
            from_y = params.get_int("fromYear")
            to_y = params.get_int("toYear")
            if from_y is not None and to_y is not None:
                lo, hi = min(from_y, to_y), max(from_y, to_y)
                stmt = stmt.where(MediaItem.year >= lo, MediaItem.year <= hi)
                stmt = stmt.order_by(
                    MediaItem.year.desc() if from_y > to_y else MediaItem.year.asc()
                )
        elif lt == "bygenre":
            genre_name = (params.get("genre") or "").strip().lower()
            if genre_name:
                stmt = stmt.where(
                    MediaItem.id.in_(
                        select(ItemGenre.item_id)
                        .join(Genre, Genre.id == ItemGenre.genre_id)
                        .where(func.lower(Genre.name) == genre_name)
                    )
                )
            stmt = stmt.order_by(MediaItem.sort_title.asc())
        else:
            stmt = stmt.order_by(MediaItem.added_at.desc())

        albums = list(
            await session.scalars(stmt.options(*_music_load_options()).offset(offset).limit(size))
        )
        states = await _load_states_map(session, user.id, [a.id for a in albums])
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {
                key_name: {
                    "album": [
                        album_to_id3(a, state=states.get(a.id), user_rating=ratings.get(a.id))
                        for a in albums
                    ]
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getRandomSongs")
    async def get_random_songs(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        size = max(1, min(params.get_int("size", 10) or 10, 500))
        lib_ids = await _music_library_ids(
            session, user, music_folder_id=params.get("musicFolderId")
        )
        if not lib_ids:
            return subsonic_ok(
                {"randomSongs": {"song": []}}, fmt=params.fmt, callback=params.callback
            )
        stmt = select(MediaItem).where(MediaItem.library_id.in_(lib_ids), MediaItem.type == "track")
        genre_name = (params.get("genre") or "").strip().lower()
        if genre_name:
            stmt = stmt.where(
                MediaItem.id.in_(
                    select(ItemGenre.item_id)
                    .join(Genre, Genre.id == ItemGenre.genre_id)
                    .where(func.lower(Genre.name) == genre_name)
                )
            )
        from_y = params.get_int("fromYear")
        to_y = params.get_int("toYear")
        if from_y is not None:
            stmt = stmt.where(MediaItem.year >= from_y)
        if to_y is not None:
            stmt = stmt.where(MediaItem.year <= to_y)
        songs = list(
            await session.scalars(
                stmt.options(*_music_load_options()).order_by(func.random()).limit(size)
            )
        )
        states = await _load_states_map(session, user.id, [s.id for s in songs])
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {
                "randomSongs": {
                    "song": [
                        track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id))
                        for s in songs
                    ]
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getSongsByGenre")
    async def get_songs_by_genre(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        genre_name = (params.get("genre") or "").strip()
        if not genre_name:
            raise SubsonicError(10, "Required parameter 'genre' is missing")
        count = max(1, min(params.get_int("count", 10) or 10, 500))
        offset = max(0, params.get_int("offset", 0) or 0)
        lib_ids = await _music_library_ids(
            session, user, music_folder_id=params.get("musicFolderId")
        )
        if not lib_ids:
            return subsonic_ok(
                {"songsByGenre": {"song": []}}, fmt=params.fmt, callback=params.callback
            )
        songs = list(
            await session.scalars(
                select(MediaItem)
                .options(*_music_load_options())
                .where(
                    MediaItem.library_id.in_(lib_ids),
                    MediaItem.type == "track",
                    MediaItem.id.in_(
                        select(ItemGenre.item_id)
                        .join(Genre, Genre.id == ItemGenre.genre_id)
                        .where(func.lower(Genre.name) == genre_name.lower())
                    ),
                )
                .order_by(MediaItem.sort_title.asc())
                .offset(offset)
                .limit(count)
            )
        )
        states = await _load_states_map(session, user.id, [s.id for s in songs])
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {
                "songsByGenre": {
                    "song": [
                        track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id))
                        for s in songs
                    ]
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getStarred", "/getStarred2")
    async def get_starred(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        lib_ids = await _music_library_ids(
            session, user, music_folder_id=params.get("musicFolderId")
        )
        key_name = "starred2" if "2" in request.url.path else "starred"
        if not lib_ids:
            return subsonic_ok(
                {key_name: {"artist": [], "album": [], "song": []}},
                fmt=params.fmt,
                callback=params.callback,
            )
        rows = list(
            await session.scalars(
                select(MediaItem)
                .join(
                    UserItemState,
                    (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
                )
                .options(*_music_load_options())
                .where(
                    MediaItem.library_id.in_(lib_ids),
                    MediaItem.type.in_(["artist", "album", "track"]),
                    UserItemState.favorite.is_(True),
                )
                .order_by(MediaItem.sort_title.asc())
            )
        )
        states = await _load_states_map(session, user.id, [r.id for r in rows])
        ratings = await store.get_ratings(session, user.id)
        artists = [artist_to_id3(r, state=states.get(r.id)) for r in rows if r.type == "artist"]
        albums = [
            album_to_id3(r, state=states.get(r.id), user_rating=ratings.get(r.id))
            for r in rows
            if r.type == "album"
        ]
        songs = [
            track_to_child(r, state=states.get(r.id), user_rating=ratings.get(r.id))
            for r in rows
            if r.type == "track"
        ]
        return subsonic_ok(
            {key_name: {"artist": artists, "album": albums, "song": songs}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getNowPlaying")
    async def get_now_playing(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        await _auth(params, request, settings, keys, limiter, session)
        return subsonic_ok({"nowPlaying": {"entry": []}}, fmt=params.fmt, callback=params.callback)

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    @rest_endpoint("/search", "/search2", "/search3")
    async def search_music(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        query = (params.get("query") or "").strip().strip('"')
        artist_count = max(0, min(params.get_int("artistCount", 20) or 20, 500))
        artist_offset = max(0, params.get_int("artistOffset", 0) or 0)
        album_count = max(0, min(params.get_int("albumCount", 20) or 20, 500))
        album_offset = max(0, params.get_int("albumOffset", 0) or 0)
        song_count = max(0, min(params.get_int("songCount", 20) or 20, 500))
        song_offset = max(0, params.get_int("songOffset", 0) or 0)

        lib_ids = await _music_library_ids(
            session, user, music_folder_id=params.get("musicFolderId")
        )
        key_name = (
            "searchResult3"
            if "3" in request.url.path
            else ("searchResult2" if "2" in request.url.path else "searchResult")
        )
        if not lib_ids:
            return subsonic_ok(
                {key_name: {"artist": [], "album": [], "song": []}},
                fmt=params.fmt,
                callback=params.callback,
            )

        async def _find(item_type: str, offset: int, limit: int) -> list[MediaItem]:
            if limit <= 0:
                return []
            stmt = select(MediaItem).where(
                MediaItem.library_id.in_(lib_ids), MediaItem.type == item_type
            )
            if query:
                stmt = stmt.where(MediaItem.title.ilike(f"%{query}%"))
            return list(
                await session.scalars(
                    stmt.options(*_music_load_options())
                    .order_by(MediaItem.sort_title.asc())
                    .offset(offset)
                    .limit(limit)
                )
            )

        artist_rows = await _find("artist", artist_offset, artist_count)
        album_rows = await _find("album", album_offset, album_count)
        song_rows = await _find("track", song_offset, song_count)
        all_ids = [r.id for r in (*artist_rows, *album_rows, *song_rows)]
        states = await _load_states_map(session, user.id, all_ids)
        ratings = await store.get_ratings(session, user.id)
        return subsonic_ok(
            {
                key_name: {
                    "artist": [artist_to_id3(a, state=states.get(a.id)) for a in artist_rows],
                    "album": [
                        album_to_id3(a, state=states.get(a.id), user_rating=ratings.get(a.id))
                        for a in album_rows
                    ],
                    "song": [
                        track_to_child(s, state=states.get(s.id), user_rating=ratings.get(s.id))
                        for s in song_rows
                    ],
                }
            },
            fmt=params.fmt,
            callback=params.callback,
        )

    # ------------------------------------------------------------------
    # Media Retrieval & Cover Art
    # ------------------------------------------------------------------

    @rest_endpoint("/stream")
    async def stream_song(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        cfg = _get_config(request)
        song_id = params.get("id")
        if not song_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        item = await _load_authorized_item(session, user, song_id, expected_types={"track"})
        media_file = (
            item.track.file
            if item.track and item.track.file
            else (item.files[0] if item.files else None)
        )
        if media_file is None or media_file.missing_since is not None:
            raise SubsonicError(70, "Audio file not found")

        req_format = (params.get("format") or "").strip().lower()
        max_bitrate = params.get_int("maxBitRate")
        time_offset = params.get_int("timeOffset", 0) or 0
        src_suffix = (media_file.container or Path(media_file.path).suffix.lstrip(".")).lower()

        wants_transcode = (
            cfg.allow_transcoding
            and user.allow_transcode
            and req_format != "raw"
            and (
                (req_format and req_format != src_suffix and req_format in _TRANSCODE_MUXER)
                or (
                    max_bitrate
                    and max_bitrate > 0
                    and cfg.default_transcode_format.lower() in _TRANSCODE_MUXER
                )
            )
        )
        if wants_transcode:
            target_fmt = (
                req_format
                if req_format in _TRANSCODE_MUXER
                else cfg.default_transcode_format.lower()
            )
            muxer, codec, mime = _TRANSCODE_MUXER[target_fmt]
            cmd = [settings.ffmpeg_binary, "-hide_banner", "-loglevel", "error"]
            if time_offset > 0:
                cmd.extend(["-ss", str(time_offset)])
            cmd.extend(["-i", media_file.path, "-vn", "-c:a", codec])
            if max_bitrate and max_bitrate > 0:
                cmd.extend(["-b:a", f"{max_bitrate}k"])
            cmd.extend(["-f", muxer, "pipe:1"])

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )

            async def _iter_audio():
                try:
                    assert proc.stdout is not None
                    while True:
                        chunk = await proc.stdout.read(65536)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    if proc.returncode is None:
                        proc.kill()
                    await proc.wait()

            return StreamingResponse(_iter_audio(), media_type=mime)

        viewer = Viewer(user=user, item_id=item.id)
        return await stream_media_file(
            media_file.id,
            request.method,
            request.headers,
            viewer,
            settings.stream_chunk_bytes,
            session,
        )

    @rest_endpoint("/download")
    async def download_song(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        song_id = params.get("id")
        if not song_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        item = await _load_authorized_item(session, user, song_id, expected_types={"track"})
        media_file = (
            item.track.file
            if item.track and item.track.file
            else (item.files[0] if item.files else None)
        )
        if media_file is None or media_file.missing_since is not None:
            raise SubsonicError(70, "Audio file not found")
        viewer = Viewer(user=user, item_id=item.id)
        response = await stream_media_file(
            media_file.id,
            request.method,
            request.headers,
            viewer,
            settings.stream_chunk_bytes,
            session,
        )
        filename = Path(media_file.path).name.replace('"', "")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @rest_endpoint("/getCoverArt")
    async def get_cover_art(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        pipeline: ImagePipelineDep,
        **_kwargs: Any,
    ) -> Response:
        cfg = _get_config(request)
        user: User | None = None
        if params.api_key or params.username or not cfg.allow_unauthenticated_images:
            user = await _auth(params, request, settings, keys, limiter, session)

        art_id = (params.get("id") or "").strip()
        if not art_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        for prefix in ("al-", "ar-", "pl-", "mf-"):
            if art_id.startswith(prefix):
                art_id = art_id[len(prefix) :]
                break

        item = await session.scalar(
            select(MediaItem).options(*_music_load_options()).where(MediaItem.id == art_id)
        )
        if item is not None:
            if user is not None and not await user_can_access_library(
                session, user, item.library_id
            ):
                raise SubsonicError(70, "Cover art not found")
            if item.type == "track" and not item.images and item.track and item.track.album_id:
                art_id = item.track.album_id

        image = await session.scalar(
            select(ImageModel)
            .where(or_(ImageModel.item_id == art_id, ImageModel.id == art_id))
            .order_by(ImageModel.is_primary.desc(), ImageModel.created_at.asc())
        )
        if image is None or not Path(image.local_path).is_file():
            raise SubsonicError(70, "Cover art not found")

        req_size = params.get_int("size")
        target_width = max(64, min(req_size or 600, cfg.max_cover_art_size))
        variant = await pipeline.ensure_variant(
            image.id, image.local_path, width=target_width, image_format="jpeg"
        )
        return FileResponse(
            variant,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @rest_endpoint("/getAvatar")
    async def get_avatar(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        await _auth(params, request, settings, keys, limiter, session)
        raise SubsonicError(70, "Avatar not found")

    @rest_endpoint("/getLyrics", "/getLyricsBySongId")
    async def get_lyrics(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        song_id = params.get("id")
        is_structured = "bysongid" in request.url.path.lower()
        lyrics_text = ""
        artist_name = params.get("artist") or ""
        title = params.get("title") or ""

        if song_id:
            item = await _load_authorized_item(session, user, song_id, expected_types={"track"})
            title = item.title
            if item.track and item.track.artist and item.track.artist.item:
                artist_name = item.track.artist.item.title
            media_file = (
                item.track.file
                if item.track and item.track.file
                else (item.files[0] if item.files else None)
            )
            if media_file:
                lrc_path = Path(media_file.path).with_suffix(".lrc")
                roots = list(
                    await session.scalars(
                        select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
                    )
                )
                if path_is_within_roots(lrc_path, roots) and lrc_path.is_file():
                    lyrics_text = lrc_path.read_text(encoding="utf-8", errors="replace")

        if is_structured:
            structured: list[dict[str, Any]] = []
            if lyrics_text:
                structured.append(
                    {
                        "displayArtist": artist_name,
                        "displayTitle": title,
                        "lang": "und",
                        "synced": False,
                        "line": [{"value": ln} for ln in lyrics_text.splitlines() if ln.strip()],
                    }
                )
            return subsonic_ok(
                {"lyricsList": {"structuredLyrics": structured}},
                fmt=params.fmt,
                callback=params.callback,
            )

        return subsonic_ok(
            {"lyrics": {"artist": artist_name, "title": title, "value": lyrics_text}},
            fmt=params.fmt,
            callback=params.callback,
        )

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    @rest_endpoint("/getPlaylists")
    async def get_playlists(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        stmt = select(Playlist)
        if user.role != "admin":
            stmt = stmt.where(Playlist.user_id == user.id)
        playlists = list(await session.scalars(stmt.order_by(Playlist.name.asc())))
        dtos = [
            playlist_to_dto(pl, pl.user.username if pl.user else user.username) for pl in playlists
        ]
        return subsonic_ok(
            {"playlists": {"playlist": dtos}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/getPlaylist")
    async def get_playlist(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        playlist_id = params.get("id")
        if not playlist_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
            raise SubsonicError(70, "Playlist not found")
        lib_ids = set(await _music_library_ids(session, user))
        entries = list(
            await session.scalars(
                select(MediaItem)
                .join(PlaylistItem, PlaylistItem.item_id == MediaItem.id)
                .options(*_music_load_options())
                .where(PlaylistItem.playlist_id == playlist.id)
                .order_by(PlaylistItem.position.asc())
            )
        )
        permitted = [it for it in entries if it.library_id in lib_ids]
        states = await _load_states_map(session, user.id, [it.id for it in permitted])
        ratings = await store.get_ratings(session, user.id)
        dto = playlist_to_dto(
            playlist,
            playlist.user.username if playlist.user else user.username,
            include_entries=True,
            entries=permitted,
            states=states,
            ratings=ratings,
        )
        return subsonic_ok({"playlist": dto}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/createPlaylist")
    async def create_playlist(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        playlist_id = params.get("playlistId")
        name = params.get("name")
        song_ids = params.get_all("songId")

        if playlist_id:
            playlist = await session.get(Playlist, playlist_id)
            if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
                raise SubsonicError(70, "Playlist not found")
            if name:
                playlist.name = name
            playlist.items.clear()
            await session.flush()
        else:
            if not name:
                raise SubsonicError(10, "Required parameter 'name' is missing")
            playlist = Playlist(id=uuid7(), user_id=user.id, name=name)
            session.add(playlist)
            await session.flush()

        for idx, sid in enumerate(song_ids):
            item = await _load_authorized_item(session, user, sid, expected_types={"track"})
            session.add(
                PlaylistItem(id=uuid7(), playlist_id=playlist.id, item_id=item.id, position=idx)
            )
        await session.commit()
        await session.refresh(playlist)
        return subsonic_ok(
            {"playlist": playlist_to_dto(playlist, user.username, include_entries=True)},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/updatePlaylist")
    async def update_playlist(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        playlist_id = params.get("playlistId")
        if not playlist_id:
            raise SubsonicError(10, "Required parameter 'playlistId' is missing")
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
            raise SubsonicError(70, "Playlist not found")
        if params.get("name"):
            playlist.name = params.get("name") or playlist.name
        if params.get("comment") is not None:
            playlist.description = params.get("comment")

        current_items = sorted(playlist.items, key=lambda pi: pi.position)
        remove_indices = {int(x) for x in params.get_all("songIndexToRemove") if x.isdigit()}
        kept_ids = [pi.item_id for idx, pi in enumerate(current_items) if idx not in remove_indices]
        for sid in params.get_all("songIdToAdd"):
            item = await _load_authorized_item(session, user, sid, expected_types={"track"})
            kept_ids.append(item.id)

        playlist.items.clear()
        await session.flush()
        for pos, item_id in enumerate(kept_ids):
            session.add(
                PlaylistItem(id=uuid7(), playlist_id=playlist.id, item_id=item_id, position=pos)
            )
        await session.commit()
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/deletePlaylist")
    async def delete_playlist(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        playlist_id = params.get("id")
        if not playlist_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
            raise SubsonicError(70, "Playlist not found")
        await session.delete(playlist)
        await session.commit()
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    # ------------------------------------------------------------------
    # Star, Rating, Scrobble, Play Queue, Bookmarks, Scan
    # ------------------------------------------------------------------

    async def _set_star(
        session: AsyncSession,
        user: User,
        params: SubsonicParams,
        *,
        favorite: bool,
    ) -> None:
        ids = [*params.get_all("id"), *params.get_all("albumId"), *params.get_all("artistId")]
        if not ids:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        for target_id in ids:
            item = await _load_authorized_item(session, user, target_id)
            state = await _load_or_create_state(session, user.id, item.id)
            state.favorite = favorite
        await session.commit()

    @rest_endpoint("/star")
    async def star_items(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        await _set_star(session, user, params, favorite=True)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/unstar")
    async def unstar_items(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        await _set_star(session, user, params, favorite=False)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/setRating")
    async def set_item_rating(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        item_id = params.get("id")
        rating = params.get_int("rating")
        if not item_id or rating is None:
            raise SubsonicError(10, "Required parameter 'id' or 'rating' is missing")
        await _load_authorized_item(session, user, item_id)
        await store.set_rating(session, user.id, item_id, rating)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/scrobble")
    async def scrobble(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        ids = params.get_all("id")
        if not ids:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        submission = params.get_bool("submission", True)
        now = utcnow()
        for target_id in ids:
            item = await _load_authorized_item(session, user, target_id, expected_types={"track"})
            if submission:
                state = await _load_or_create_state(session, user.id, item.id)
                state.play_count += 1
                state.played = True
                state.last_played_at = now
                if item.track and item.track.album_id:
                    alb_state = await _load_or_create_state(session, user.id, item.track.album_id)
                    alb_state.play_count += 1
                    alb_state.last_played_at = now
        await session.commit()
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getPlayQueue", "/getPlayQueueByIndex")
    async def get_play_queue(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        is_by_index = "byindex" in request.url.path.lower()
        key_name = "playQueueByIndex" if is_by_index else "playQueue"
        saved = await store.get_play_queue(session, user.id)
        if not saved or not saved.get("ids"):
            return subsonic_ok(fmt=params.fmt, callback=params.callback)

        ids: list[str] = list(saved["ids"])
        rows = list(
            await session.scalars(
                select(MediaItem).options(*_music_load_options()).where(MediaItem.id.in_(ids))
            )
        )
        by_id = {r.id: r for r in rows}
        ordered = [by_id[i] for i in ids if i in by_id]
        states = await _load_states_map(session, user.id, [it.id for it in ordered])
        ratings = await store.get_ratings(session, user.id)
        queue_dto: dict[str, Any] = {
            "position": saved.get("position", 0),
            "username": user.username,
            "changed": saved.get("changed"),
            "changedBy": saved.get("changedBy", "hearth"),
            "entry": [
                track_to_child(it, state=states.get(it.id), user_rating=ratings.get(it.id))
                for it in ordered
            ],
        }
        if is_by_index:
            queue_dto["currentIndex"] = saved.get("currentIndex", 0)
        elif saved.get("current"):
            queue_dto["current"] = saved["current"]
        return subsonic_ok({key_name: queue_dto}, fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/savePlayQueue", "/savePlayQueueByIndex")
    async def save_play_queue(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        ids = params.get_all("id")
        current = params.get("current")
        current_idx = params.get_int("currentIndex")
        position = params.get_int("position", 0) or 0
        if current_idx is None and current and current in ids:
            current_idx = ids.index(current)
        if current is None and current_idx is not None and 0 <= current_idx < len(ids):
            current = ids[current_idx]
        await store.save_play_queue(
            session,
            user.id,
            {
                "ids": ids,
                "current": current,
                "currentIndex": current_idx or 0,
                "position": position,
                "changed": format_subsonic_datetime(utcnow()),
                "changedBy": params.get("c") or "hearth",
            },
        )
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getBookmarks")
    async def get_bookmarks(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        raw_bookmarks = await store.get_bookmarks(session, user.id)
        item_ids = [b["entryId"] for b in raw_bookmarks if "entryId" in b]
        rows = (
            list(
                await session.scalars(
                    select(MediaItem)
                    .options(*_music_load_options())
                    .where(MediaItem.id.in_(item_ids))
                )
            )
            if item_ids
            else []
        )
        by_id = {r.id: r for r in rows}
        states = await _load_states_map(session, user.id, item_ids)
        ratings = await store.get_ratings(session, user.id)
        result: list[dict[str, Any]] = []
        for bm in raw_bookmarks:
            item = by_id.get(bm.get("entryId", ""))
            if item is None:
                continue
            result.append(
                {
                    "position": bm.get("position", 0),
                    "username": user.username,
                    "comment": bm.get("comment", ""),
                    "created": bm.get("created"),
                    "changed": bm.get("changed"),
                    "entry": track_to_child(
                        item, state=states.get(item.id), user_rating=ratings.get(item.id)
                    ),
                }
            )
        return subsonic_ok(
            {"bookmarks": {"bookmark": result}},
            fmt=params.fmt,
            callback=params.callback,
        )

    @rest_endpoint("/createBookmark")
    async def create_bookmark(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        item_id = params.get("id")
        position = params.get_int("position")
        if not item_id or position is None:
            raise SubsonicError(10, "Required parameter 'id' or 'position' is missing")
        await _load_authorized_item(session, user, item_id, expected_types={"track"})
        bookmarks = [
            b for b in await store.get_bookmarks(session, user.id) if b.get("entryId") != item_id
        ]
        now_str = format_subsonic_datetime(utcnow())
        bookmarks.append(
            {
                "entryId": item_id,
                "position": position,
                "comment": params.get("comment") or "",
                "created": now_str,
                "changed": now_str,
            }
        )
        await store.save_bookmarks(session, user.id, bookmarks)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/deleteBookmark")
    async def delete_bookmark(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        item_id = params.get("id")
        if not item_id:
            raise SubsonicError(10, "Required parameter 'id' is missing")
        bookmarks = [
            b for b in await store.get_bookmarks(session, user.id) if b.get("entryId") != item_id
        ]
        await store.save_bookmarks(session, user.id, bookmarks)
        return subsonic_ok(fmt=params.fmt, callback=params.callback)

    @rest_endpoint("/getScanStatus", "/startScan")
    async def scan_status(
        request: Request,
        params: SubsonicParams,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        **_kwargs: Any,
    ) -> Response:
        user = await _auth(params, request, settings, keys, limiter, session)
        lib_ids = await _music_library_ids(session, user)
        count = (
            await session.scalar(
                select(func.count(MediaItem.id)).where(
                    MediaItem.library_id.in_(lib_ids), MediaItem.type == "track"
                )
            )
            if lib_ids
            else 0
        )
        return subsonic_ok(
            {"scanStatus": {"scanning": False, "count": int(count or 0)}},
            fmt=params.fmt,
            callback=params.callback,
        )

    return router
