"""Jellyfin-compatible FastAPI router exposing Hearth libraries and media."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import time
import uuid
from email.utils import formatdate
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import (
    APIRouter,
    Body,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import __version__
from app.api.v1.stream import stream_media_file
from app.core.deps import (
    ImagePipelineDep,
    KeysDep,
    LoginLimiterDep,
    SettingsDep,
    Viewer,
    client_ip,
    get_keys,
    user_can_access_library,
)
from app.core.errors import NotFoundError, RateLimitError, UnauthorizedError, ValidationError
from app.core.locks import LoopAwareLock
from app.core.passwords import verify_password_async
from app.core.tokens import create_media_token
from app.db.base import utcnow
from app.db.models import (
    Album,
    Artist,
    Collection,
    CollectionItem,
    Episode,
    Genre,
    ItemGenre,
    ItemPerson,
    Library,
    LibraryAccess,
    LibraryPath,
    MediaFile,
    MediaItem,
    Person,
    Playlist,
    PlaylistItem,
    Season,
    Series,
    Track,
    User,
    UserItemState,
)
from app.db.models import (
    Image as ImageModel,
)
from app.db.session import SessionDep
from app.services.libraries import path_is_within_roots
from app.services.media.attachments import (
    AttachmentExtractionError,
    attachment_cache_path,
    extract_attachment,
)
from app.services.media.probe import ProbeResult
from app.services.playback_state import chapters_from_streams, resolve_watch_state
from app.services.ratings import is_rating_permitted
from app.services.streaming import (
    ByteRange,
    RangeNotSatisfiable,
    content_type_for,
    iter_file_chunks,
    parse_range_header,
)
from app.services.subtitles import (
    convert_to_webvtt,
    decode_subtitle_bytes,
    decode_subtitle_id,
    embedded_subtitle_cache_dir,
    ensure_embedded_subtitles,
    extract_embedded_subtitle,
    read_embedded_subtitle,
    text_subtitle_tracks,
)
from app.services.transcode.capabilities import probe_transcode_capabilities
from app.services.transcode.decision import PlaybackOptions, UserLimits, evaluate_playback_plan
from app.services.transcode.profile import ClientCapabilities
from app.services.transcode.session import get_session_manager
from hearth_jellyfin.auth import (
    JellyfinUser,
    OptionalJellyfinUser,
    create_jellyfin_token,
    decode_jellyfin_token,
    parse_jellyfin_auth_header,
    server_id_for_keys,
)
from hearth_jellyfin.config import JellyfinConfig
from hearth_jellyfin.mapper import (
    _container_name,
    _probe_from_file,
    audio_codec_name,
    build_media_sources,
    display_preferences_dto,
    format_jf_datetime,
    library_to_view_dto,
    media_item_to_dto,
    studio_id,
    ticks_to_ms,
    user_data_dto,
    user_to_dto,
)

logger = logging.getLogger("hearth.plugins.jellyfin")
_STATE_LOCK = LoopAwareLock()

# Audio HLS transcode sessions for /Audio/{id}/universal. Hearth's main HLS
# session manager always maps a video stream, so it cannot transcode
# audio-only files; Jamfish nevertheless expects an HLS playlist from the
# universal endpoint whenever it decides a file cannot direct-play (for
# example ALAC in an .m4a). Sessions live in the transcode dir and are pruned
# after an hour without a playlist/segment request.
_AUDIO_HLS_SESSIONS: dict[str, dict[str, Any]] = {}
_AUDIO_HLS_MAX_AGE_SECONDS = 3600.0
_AUDIO_HLS_SEGMENT_RE = re.compile(r"^seg_\d+\.ts$")
_AUDIO_HLS_MAX_SESSIONS = 16


async def _drop_audio_hls_session(session_id: str) -> None:
    session = _AUDIO_HLS_SESSIONS.pop(session_id, None)
    if session is None:
        return
    proc = session.get("proc")
    if proc is not None and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except TimeoutError:
            proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
    output_dir = session.get("dir")
    if output_dir is not None:
        await asyncio.to_thread(shutil.rmtree, output_dir, True)


async def _prune_audio_hls_sessions() -> None:
    now = time.monotonic()
    stale = [
        session_id
        for session_id, session in list(_AUDIO_HLS_SESSIONS.items())
        if now - float(session.get("last_seen", now)) > _AUDIO_HLS_MAX_AGE_SECONDS
    ]
    for session_id in stale:
        await _drop_audio_hls_session(session_id)


def _universal_needs_transcode(
    *,
    container_param: str | None,
    max_streaming_bitrate: int | None,
    source_container: str,
    source_codec: str,
    source_bitrate: int | None,
) -> bool:
    """Mirror Jellyfin's universal-audio direct-play decision.

    ``container_param`` is the client's ``Container`` query value: either
    plain containers (``mp3,ogg``) or ``container|codec`` pairs
    (``mp3|mp3,m4a|aac``) as sent by Gelli-derived clients such as Jamfish.
    """
    if max_streaming_bitrate and source_bitrate and source_bitrate > max_streaming_bitrate:
        return True
    if not container_param:
        return False
    containers: set[str] = set()
    codecs: set[str] = set()
    for entry in container_param.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if "|" in entry:
            container_part, codec_part = entry.split("|", 1)
            containers.add(container_part.strip())
            codecs.add(codec_part.strip())
        else:
            containers.add(entry)
    if source_container.lower() not in containers:
        return True
    return bool(codecs) and source_codec.lower() not in codecs


async def _start_audio_hls_session(
    settings: Any,
    item: MediaItem,
    media_file: MediaFile,
    *,
    start_ticks: int = 0,
) -> str | None:
    """Transcode one audio file to HLS (AAC/TS) and return the session id."""
    await _prune_audio_hls_sessions()
    if len(_AUDIO_HLS_SESSIONS) >= _AUDIO_HLS_MAX_SESSIONS:
        oldest_id = min(
            _AUDIO_HLS_SESSIONS,
            key=lambda sid: float(_AUDIO_HLS_SESSIONS[sid].get("last_seen", 0.0)),
        )
        await _drop_audio_hls_session(oldest_id)
    session_id = uuid.uuid4().hex
    output_dir = Path(settings.transcode_dir) / f"jf-audio-{session_id}"
    await asyncio.to_thread(output_dir.mkdir, parents=True, exist_ok=True)
    playlist = output_dir / "stream.m3u8"
    cmd = [settings.ffmpeg_binary, "-hide_banner", "-loglevel", "error", "-y"]
    start_seconds = ticks_to_ms(start_ticks) / 1000.0
    if start_seconds > 0:
        cmd += ["-ss", f"{start_seconds:g}"]
    cmd += [
        "-i",
        str(media_file.path),
        "-vn",
        "-map",
        "0:a:0",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_list_size",
        "0",
        "-hls_playlist_type",
        "event",
        "-hls_segment_filename",
        str(output_dir / "seg_%03d.ts"),
        str(playlist),
    ]
    log_handle = await asyncio.to_thread(open, output_dir / "ffmpeg.log", "ab")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=log_handle
        )
    except OSError:
        log_handle.close()
        await asyncio.to_thread(shutil.rmtree, output_dir, True)
        return None
    finally:
        if not log_handle.closed:
            log_handle.close()
    _AUDIO_HLS_SESSIONS[session_id] = {
        "proc": proc,
        "dir": output_dir,
        "item_id": item.id,
        "last_seen": time.monotonic(),
    }
    for _ in range(50):
        if await asyncio.to_thread(playlist.is_file):
            return session_id
        if proc.returncode is not None:
            break
        await asyncio.sleep(0.1)
    await _drop_audio_hls_session(session_id)
    return None


async def _get_audio_hls_session(session_id: str, item_id: str) -> dict[str, Any] | None:
    await _prune_audio_hls_sessions()
    session = _AUDIO_HLS_SESSIONS.get(session_id)
    # Accept compact (client) and dashed (stored) item id forms either way.
    if session is None or str(session.get("item_id", "")).replace("-", "") != item_id.replace(
        "-", ""
    ):
        return None
    session["last_seen"] = time.monotonic()
    return session

_JF_TO_HEARTH_TYPES: dict[str, str] = {
    "movie": "movie",
    "series": "series",
    "season": "season",
    "episode": "episode",
    "musicartist": "artist",
    "musicalbum": "album",
    "audio": "track",
    "book": "book",
}

_IMAGE_TYPE_TO_KIND: dict[str, str] = {
    "primary": "poster",
    "backdrop": "backdrop",
    "logo": "logo",
    "thumb": "thumb",
    "banner": "banner",
}


def _get_config(request: Request) -> JellyfinConfig:
    manager = getattr(request.app.state, "plugin_manager", None)
    if manager is not None:
        plugin = manager.get_plugin("org.hearth.plugins.jellyfin")
        if plugin is not None and isinstance(plugin.config, JellyfinConfig):
            return plugin.config
    return JellyfinConfig()


def _advertised_base_url(request: Request, cfg: JellyfinConfig) -> str:
    """Return the configured public base URL, or the request's own base URL."""
    if cfg.advertised_server_url:
        return cfg.advertised_server_url
    return str(request.base_url).rstrip("/")


def _advertised_port(request: Request, cfg: JellyfinConfig) -> int:
    """Return the advertised HTTP port, honoring ``advertised_server_url``."""
    if cfg.advertised_server_url:
        parsed = urlsplit(cfg.advertised_server_url)
        if parsed.port is not None:
            return parsed.port
        return 443 if parsed.scheme == "https" else 80
    return request.url.port or (443 if request.url.scheme == "https" else 80)


async def _accessible_library_ids(session: AsyncSession, user: User) -> list[str]:
    if user.role == "admin":
        return list(await session.scalars(select(Library.id)))
    return list(
        await session.scalars(
            select(LibraryAccess.library_id).where(LibraryAccess.user_id == user.id)
        )
    )


def _item_load_options() -> list[Any]:
    return [
        selectinload(MediaItem.movie),
        selectinload(MediaItem.series),
        selectinload(MediaItem.season)
        .selectinload(Season.series)
        .selectinload(Series.item)
        .selectinload(MediaItem.images),
        selectinload(MediaItem.episode)
        .selectinload(Episode.series)
        .selectinload(Series.item)
        .selectinload(MediaItem.images),
        selectinload(MediaItem.episode)
        .selectinload(Episode.season)
        .selectinload(Season.item)
        .selectinload(MediaItem.images),
        selectinload(MediaItem.episode).selectinload(Episode.file),
        selectinload(MediaItem.artist),
        selectinload(MediaItem.album).selectinload(Album.artist).selectinload(Artist.item),
        selectinload(MediaItem.track).selectinload(Track.album).selectinload(Album.item),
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


def _id_variants(value: str) -> list[str]:
    """Return possible stored forms of a Jellyfin item ID.

    Jellyfin clients receive 32-character hex IDs, while Hearth stores UUIDs
    with hyphens (and tests may use either form). Lookups accept all forms.
    """
    compact = value.replace("-", "")
    if len(compact) != 32 or any(c not in "0123456789abcdefABCDEF" for c in compact):
        return [value]
    dashed = f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-{compact[16:20]}-{compact[20:]}"
    variants = [value, compact, dashed, value.lower(), compact.lower(), dashed.lower()]
    return list(dict.fromkeys(variants))


async def _load_authorized_item(
    session: AsyncSession,
    user: User,
    item_id: str,
) -> MediaItem:
    item = await session.scalar(
        select(MediaItem)
        .options(*_item_load_options())
        .where(MediaItem.id.in_(_id_variants(item_id)))
    )
    if item is None or not await user_can_access_library(session, user, item.library_id):
        raise NotFoundError("Item not found", code="item_not_found")
    if not is_rating_permitted(item.content_rating, user.max_rating):
        raise NotFoundError("Item not found", code="item_not_found")
    return item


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
        state = UserItemState(user_id=user_id, item_id=item_id)
        session.add(state)
    return state


async def _load_people_dtos(session: AsyncSession, item_id: str) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(ItemPerson, Person)
            .join(Person, Person.id == ItemPerson.person_id)
            .where(ItemPerson.item_id == item_id)
            .order_by(ItemPerson.ordering.asc())
        )
    ).all()
    people: list[dict[str, Any]] = []
    for credit, person in rows:
        jf_role = {
            "cast": "Actor",
            "director": "Director",
            "writer": "Writer",
            "producer": "Producer",
        }.get(credit.role.lower(), "Actor")
        people.append(
            {
                "Name": person.name,
                "Id": person.id,
                "Role": credit.character,
                "Type": jf_role,
            }
        )
    return people


def _resolve_target_user_id(requested_user_id: str, current_user: User) -> str:
    if requested_user_id == current_user.id or current_user.role == "admin":
        return requested_user_id
    raise NotFoundError("User not found", code="user_not_found")


def _empty_item_result(start_index: int = 0) -> dict[str, Any]:
    """Return an empty Jellyfin ``BaseItemDtoQueryResult``."""
    return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}


async def _child_count(session: AsyncSession, item: MediaItem) -> int | None:
    """Return the number of direct children for folder items (Jellyfin ChildCount)."""
    if item.type == "series":
        stmt = select(func.count()).select_from(Season).where(Season.series_id == item.id)
    elif item.type == "season":
        stmt = select(func.count()).select_from(Episode).where(Episode.season_id == item.id)
    elif item.type == "album":
        stmt = select(func.count()).select_from(Track).where(Track.album_id == item.id)
    elif item.type == "artist":
        stmt = select(func.count()).select_from(Album).where(Album.artist_id == item.id)
    else:
        return None
    return int(await session.scalar(stmt) or 0)


def _split_query_ids(values: list[str] | None) -> list[str]:
    """Flatten repeated/comma-separated query values into a list of IDs."""
    ids: list[str] = []
    for value in values or []:
        ids.extend(part.strip() for part in value.split(",") if part.strip())
    return ids


def _client_supports_external_ass(payload: dict[str, Any]) -> bool:
    """Return True when the client's device profile accepts external ASS/SSA.

    Android TV with libass enabled advertises ASS/SSA as an External subtitle
    format; the URL then needs to point at real ASS so the renderer keeps the
    styling instead of receiving a flattened WebVTT conversion.
    """
    profile = payload.get("DeviceProfile") or payload.get("deviceProfile") or {}
    if not isinstance(profile, dict):
        return False
    subtitle_profiles = profile.get("SubtitleProfiles") or profile.get("subtitleProfiles") or []
    for entry in subtitle_profiles:
        if not isinstance(entry, dict):
            continue
        fmt = str(entry.get("Format") or entry.get("format") or "").lower()
        method = str(entry.get("Method") or entry.get("method") or "").lower()
        if fmt in {"ass", "ssa"} and method == "external":
            return True
    return False


_BITMAP_SUBTITLE_CODECS = frozenset(
    {"hdmv_pgs_subtitle", "dvd_subtitle", "dvdsub", "vobsub", "pgs", "pgssub", "xsub"}
)


def _subtitle_requires_burn_in(
    payload: dict[str, Any], codec: str | None, external_ass: bool
) -> bool:
    """Whether the selected subtitle must be burned into the video.

    Bitmap subtitles can never be delivered as text. Styled text subtitles fall
    back to burn-in when the client has no external ASS renderer (libass), which
    is the only way to keep the original fonts/positioning during transcoding.
    """
    name = (codec or "").lower()
    if name in _BITMAP_SUBTITLE_CODECS:
        return True
    always = bool(
        payload.get("AlwaysBurnInSubtitleWhenTranscoding")
        or payload.get("alwaysBurnInSubtitleWhenTranscoding")
    )
    if always and name in {"ass", "ssa", "subrip", "srt", "webvtt", "vtt"}:
        return True
    return name in {"ass", "ssa"} and not external_ass


async def _load_editable_playlist(
    session: AsyncSession, playlist_id: str, user: User
) -> Playlist:
    """Load a playlist the user may modify, or raise 404."""
    playlist = await session.get(Playlist, playlist_id)
    if playlist is None or (user.role != "admin" and playlist.user_id != user.id):
        raise NotFoundError("Playlist not found", code="playlist_not_found")
    return playlist


async def _compact_playlist_positions(session: AsyncSession, playlist_id: str) -> None:
    """Renumber a playlist's entries 0..n-1 using a two-phase update.

    SQLite enforces UNIQUE(playlist_id, position), so positions are moved to
    negative values and flushed before the final contiguous values are set.
    """
    entries = list(
        await session.scalars(
            select(PlaylistItem)
            .where(PlaylistItem.playlist_id == playlist_id)
            .order_by(PlaylistItem.position.asc())
        )
    )
    for index, entry in enumerate(entries):
        entry.position = -(index + 1)
    await session.flush()
    for position, entry in enumerate(entries):
        entry.position = position


def _genre_item_type(library: Library | None) -> str:
    """Return the concrete Jellyfin genre type for a library context.

    Jellyfin exposes music genres as ``MusicGenre`` and other genres as
    ``Genre``. Music clients such as Finamp only accept ``MusicGenre``.
    """
    return "MusicGenre" if library is not None and library.type == "music" else "Genre"


async def _genre_detail_type(session: AsyncSession, genre_id: str) -> str:
    """Return ``MusicGenre`` when a genre is used by a music library item."""
    music_item_id = await session.scalar(
        select(MediaItem.id)
        .join(ItemGenre, ItemGenre.item_id == MediaItem.id)
        .join(Library, Library.id == MediaItem.library_id)
        .where(ItemGenre.genre_id == genre_id, Library.type == "music")
        .limit(1)
    )
    return "MusicGenre" if music_item_id is not None else "Genre"


def _genre_to_dto(genre: Genre, server_id: str, item_type: str) -> dict[str, Any]:
    return {
        "Name": genre.name,
        "Id": genre.id,
        "ServerId": server_id,
        "Type": item_type,
        "MediaType": "Unknown",
        "IsFolder": True,
    }


def _parse_item_types(raw: str | None) -> list[str]:
    if not raw:
        return []
    result: list[str] = []
    for part in raw.split(","):
        mapped = _JF_TO_HEARTH_TYPES.get(part.strip().lower())
        if mapped:
            result.append(mapped)
    return result


def _item_files_for_playback(item: MediaItem) -> list[MediaFile]:
    if item.type == "episode" and item.episode and item.episode.file is not None:
        files = [item.episode.file]
    elif item.type == "track" and item.track and item.track.file is not None:
        files = [item.track.file]
    else:
        files = list(item.files)
    return [f for f in files if f.missing_since is None]


async def _serve_media_file(
    request: Request,
    session: AsyncSession,
    item: MediaItem,
    media_file: MediaFile,
    chunk_size: int,
) -> Response:
    """Serve a media file with range support after path-safety checks.

    Mirrors the checks in Hearth's own stream endpoint (library roots, file
    exists) for the unauthenticated direct-play path: Jellyfin Android TV's
    player sends no credentials, and a real Jellyfin server answers direct
    stream requests without a token.
    """
    roots = list(
        await session.scalars(
            select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
        )
    )
    path = Path(media_file.path)
    if not path_is_within_roots(path, roots):
        raise NotFoundError("Media file not found", code="file_not_found")
    try:
        stat = await asyncio.to_thread(path.stat)
    except OSError:
        raise NotFoundError("Media file not found", code="file_not_found") from None
    if not await asyncio.to_thread(path.is_file):
        raise NotFoundError("Media file not found", code="file_not_found")

    size = stat.st_size
    etag = f'"{media_file.partial_hash or media_file.id}"'
    last_modified = formatdate(stat.st_mtime, usegmt=True)
    headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Last-Modified": last_modified,
        "Cache-Control": "private, max-age=0, must-revalidate",
        "X-Content-Type-Options": "nosniff",
    }
    media_type = content_type_for(path)
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None and if_none_match.strip() in {etag, last_modified}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    if request.method == "HEAD":
        headers["Content-Length"] = str(size)
        return Response(status_code=status.HTTP_200_OK, headers=headers, media_type=media_type)

    range_header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if if_range is not None and if_range.strip() not in {etag, last_modified}:
        range_header = None
    try:
        byte_range = parse_range_header(range_header, size)
    except RangeNotSatisfiable:
        headers["Content-Range"] = f"bytes */{size}"
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE, headers=headers
        )

    status_code = status.HTTP_200_OK
    if byte_range is None:
        byte_range = ByteRange(0, max(-1, size - 1))
    else:
        status_code = status.HTTP_206_PARTIAL_CONTENT
        headers["Content-Range"] = byte_range.content_range(size)
    headers["Content-Length"] = str(byte_range.length)
    return StreamingResponse(
        iter_file_chunks(path, byte_range, chunk_size=chunk_size),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


def _force_keep_alive_message() -> dict[str, Any]:
    """Build a Jellyfin ``ForceKeepAlive`` websocket message.

    The SDK's ``ForceKeepAliveMessage`` requires both ``Data`` and a ``MessageId``
    UUID; omitting ``MessageId`` makes clients throw while deserializing the
    frame, which crashes them.
    """
    return {
        "MessageId": str(uuid.uuid4()),
        "MessageType": "ForceKeepAlive",
        "Data": 60,
    }


async def _query_playlists(
    session: AsyncSession,
    user: User,
    server_id: str,
    *,
    search_term: str | None = None,
    media_types: str | None = None,
    start_index: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    """Return a Jellyfin item query result for the user's playlists.

    Wholphin's "add to playlist" picker asks ``/Items?IncludeItemTypes=Playlist``;
    Hearth stores playlists in a separate table from ``MediaItem``, so they need
    their own query path.
    """
    stmt = select(Playlist).where(Playlist.user_id == user.id)
    term = (search_term or "").strip()
    if term:
        stmt = stmt.where(Playlist.name.ilike(f"%{term}%"))
    playlists = list(await session.scalars(stmt.order_by(Playlist.updated_at.desc())))

    wanted_types = {
        part.strip().lower() for part in (media_types or "").split(",") if part.strip()
    }

    entries: list[dict[str, Any]] = []
    for playlist in playlists:
        item_types = {pi.item.type for pi in playlist.items if pi.item is not None}
        if item_types and item_types <= {"track"}:
            media_type = "Audio"
        elif item_types:
            media_type = "Video"
        else:
            media_type = "Unknown"
        if wanted_types and media_type.lower() not in wanted_types:
            continue
        entries.append(
            {
                "Name": playlist.name,
                "ServerId": server_id,
                "Id": playlist.id,
                "Etag": playlist.id,
                "Type": "Playlist",
                "MediaType": media_type,
                "IsFolder": True,
                "Overview": playlist.description,
                "ChildCount": len(playlist.items),
                "ImageTags": {},
                "BackdropImageTags": [],
                "UserData": user_data_dto(playlist.id, None),
                "CanDelete": False,
                "CanDownload": False,
                "LocationType": "FileSystem",
            }
        )

    total = len(entries)
    page_limit = max(1, min(limit, 500))
    page = entries[start_index : start_index + page_limit]
    return {"Items": page, "TotalRecordCount": total, "StartIndex": start_index}


def create_jellyfin_router() -> APIRouter:
    """Construct the Jellyfin-compatible APIRouter."""
    router = APIRouter(tags=["jellyfin"])

    # ------------------------------------------------------------------
    # System & Branding
    # ------------------------------------------------------------------

    @router.get("/System/Info/Public")
    async def system_info_public(request: Request, keys: KeysDep) -> dict[str, Any]:
        cfg = _get_config(request)
        return {
            "LocalAddress": _advertised_base_url(request, cfg),
            "ServerName": cfg.server_name,
            "Version": cfg.advertised_version,
            "ProductName": "Jellyfin Server",
            "OperatingSystem": "Linux",
            "Id": server_id_for_keys(keys),
            "StartupWizardCompleted": True,
        }

    @router.get("/System/Info")
    async def system_info(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
    ) -> dict[str, Any]:
        cfg = _get_config(request)
        return {
            "LocalAddress": _advertised_base_url(request, cfg),
            "ServerName": cfg.server_name,
            "Version": cfg.advertised_version,
            "ProductName": "Jellyfin Server",
            "OperatingSystem": "Linux",
            "Id": server_id_for_keys(keys),
            "StartupWizardCompleted": True,
            "CanSelfRestart": False,
            "CanLaunchWebBrowser": False,
            "SupportsLibraryMonitor": True,
            "HasUpdateAvailable": False,
            "HasPendingRestart": False,
            "IsShuttingDown": False,
            "WebSocketPortNumber": _advertised_port(request, cfg),
            "HearthVersion": __version__,
        }

    @router.get("/System/Ping")
    @router.post("/System/Ping")
    async def system_ping() -> str:
        return "Jellyfin Server"

    @router.get("/Branding/Configuration")
    async def branding_configuration() -> dict[str, Any]:
        return {
            "LoginDisclaimer": "",
            "CustomCss": "",
            "SplashscreenEnabled": False,
        }

    @router.get("/Branding/Css")
    @router.get("/Branding/Css.css")
    async def branding_css() -> Response:
        return Response(content="", media_type="text/css")

    @router.get("/QuickConnect/Enabled")
    async def quick_connect_enabled() -> bool:
        return False

    @router.post("/QuickConnect/Initiate")
    async def quick_connect_initiate() -> Response:
        # Quick Connect is unsupported. Android TV calls this without checking
        # /QuickConnect/Enabled first and only falls back to password login on
        # an ApiClientException, so a 404 (not the SPA's 200 HTML) is required.
        raise NotFoundError("Quick Connect is not available", code="not_found")

    @router.get("/QuickConnect/Connect")
    async def quick_connect_state(secret: str | None = None) -> Response:
        raise NotFoundError("Quick Connect is not available", code="not_found")

    @router.post("/QuickConnect/Authorize")
    async def quick_connect_authorize(
        code: str | None = None, userId: str | None = None
    ) -> Response:
        raise NotFoundError("Quick Connect is not available", code="not_found")

    @router.post("/Users/AuthenticateWithQuickConnect")
    async def authenticate_with_quick_connect() -> Response:
        raise UnauthorizedError("Quick Connect is not available", code="not_found")

    # ------------------------------------------------------------------
    # Users & Authentication
    # ------------------------------------------------------------------

    @router.get("/Users/Public")
    async def users_public(
        request: Request,
        keys: KeysDep,
        session: SessionDep,
    ) -> list[dict[str, Any]]:
        cfg = _get_config(request)
        if not cfg.expose_public_users:
            return []
        server_id = server_id_for_keys(keys)
        users = list(await session.scalars(select(User).where(User.disabled.is_(False))))
        return [user_to_dto(u, server_id) for u in users]

    @router.post("/Users/AuthenticateByName")
    async def authenticate_by_name(
        request: Request,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        session: SessionDep,
        body: Annotated[dict[str, Any], Body()],
    ) -> dict[str, Any]:
        username = str(body.get("Username") or "").strip().lower()
        password = str(body.get("Pw") or body.get("Password") or "")

        ip = client_ip(request, settings)
        ip_retry = limiter.retry_after(f"jf:ip:{ip}")
        user_retry = limiter.retry_after(f"jf:user:{username}") if username else 0.0
        if ip_retry > 0 or user_retry > 0:
            raise RateLimitError(
                max(ip_retry, user_retry),
                "Too many failed login attempts",
            )

        user = await session.scalar(select(User).where(User.username == username))
        if (
            user is None
            or user.disabled
            or not await verify_password_async(user.password_hash, password)
        ):
            limiter.hit(f"jf:ip:{ip}")
            if username:
                limiter.hit(f"jf:user:{username}")
            raise UnauthorizedError("Invalid username or password", code="invalid_credentials")

        limiter.reset(f"jf:ip:{ip}")
        limiter.reset(f"jf:user:{username}")

        cfg = _get_config(request)
        auth_header = parse_jellyfin_auth_header(request)
        token, _expires_at = create_jellyfin_token(
            user_id=user.id,
            token_version=user.token_version,
            auth_header=auth_header,
            settings=settings,
            key=keys.jwt,
            ttl_days=cfg.token_ttl_days,
        )

        user.last_login_at = utcnow()
        await session.commit()

        server_id = server_id_for_keys(keys)
        user_dto = user_to_dto(user, server_id)
        now_str = user_dto["LastLoginDate"]
        return {
            "User": user_dto,
            "SessionInfo": {
                "PlayState": {
                    "CanSeek": False,
                    "IsPaused": False,
                    "IsMuted": False,
                    "RepeatMode": "RepeatNone",
                    "PlaybackOrder": "Default",
                },
                "AdditionalUsers": [],
                "Capabilities": {
                    "PlayableMediaTypes": ["Audio", "Video"],
                    "SupportedCommands": [],
                    "SupportsMediaControl": False,
                    "SupportsPersistentIdentifier": True,
                },
                "RemoteEndPoint": ip,
                "PlayableMediaTypes": ["Audio", "Video"],
                "Id": auth_header.device_id,
                "UserId": user.id,
                "UserName": user.username,
                "Client": auth_header.client,
                "LastActivityDate": now_str,
                "LastPlaybackCheckIn": now_str,
                "DeviceName": auth_header.device,
                "DeviceId": auth_header.device_id,
                "ApplicationVersion": auth_header.version,
                "IsActive": True,
                "SupportsMediaControl": False,
                "SupportsRemoteControl": False,
                "HasCustomDeviceName": False,
                "ServerId": server_id,
                "SupportedCommands": [],
            },
            "AccessToken": token,
            "ServerId": server_id,
        }

    @router.post("/Sessions/Logout", status_code=status.HTTP_204_NO_CONTENT)
    async def sessions_logout(_user: JellyfinUser) -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/Users/Me")
    async def users_me(user: JellyfinUser, keys: KeysDep) -> dict[str, Any]:
        return user_to_dto(user, server_id_for_keys(keys))

    @router.get("/Users/{user_id}")
    async def get_user_by_id(
        user_id: str,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        target_id = _resolve_target_user_id(user_id, user)
        target = user if target_id == user.id else await session.get(User, target_id)
        if target is None:
            raise NotFoundError("User not found", code="user_not_found")
        return user_to_dto(target, server_id_for_keys(keys))

    # ------------------------------------------------------------------
    # Display preferences
    # ------------------------------------------------------------------

    @router.get("/DisplayPreferences/{display_preferences_id}")
    async def get_display_preferences(
        display_preferences_id: str,
        _user: JellyfinUser,
        client: str | None = None,
    ) -> dict[str, Any]:
        return display_preferences_dto(display_preferences_id, client=client or "")

    @router.post(
        "/DisplayPreferences/{display_preferences_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def update_display_preferences(
        display_preferences_id: str,
        _user: JellyfinUser,
    ) -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ------------------------------------------------------------------
    # Wholphin companion plugin
    # ------------------------------------------------------------------

    @router.get("/wholphin/public")
    async def wholphin_public() -> Response:
        # Wholphin probes this to decide whether its companion Jellyfin plugin
        # is installed. Answer so it stops treating Hearth's SPA HTML as the
        # plugin response and failing to deserialize it.
        return Response(status_code=status.HTTP_200_OK)

    @router.get("/wholphin/homesettings")
    async def wholphin_home_settings(_user: JellyfinUser) -> dict[str, Any]:
        # No server-defined home layout: empty rows make Wholphin fall back to
        # the default rows it derives from the user's libraries.
        return {"version": 1, "rows": []}

    @router.get("/wholphin/seerrsettings")
    async def wholphin_seerr_settings(_user: JellyfinUser) -> dict[str, Any]:
        # Seerr is not integrated; 404 makes Wholphin treat it as unconfigured.
        raise NotFoundError("Seerr is not configured", code="not_found")

    # ------------------------------------------------------------------
    # Views / Libraries
    # ------------------------------------------------------------------

    @router.get("/UserViews")
    @router.get("/Users/{user_id}/Views")
    async def get_user_views(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        lib_ids = await _accessible_library_ids(session, user)
        libs = (
            list(
                await session.scalars(
                    select(Library).where(Library.id.in_(lib_ids)).order_by(Library.name.asc())
                )
            )
            if lib_ids
            else []
        )
        server_id = server_id_for_keys(keys)
        items = [library_to_view_dto(lib, server_id) for lib in libs]
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    # ------------------------------------------------------------------
    # Items Query & Detail
    # ------------------------------------------------------------------

    async def _query_items(
        request: Request,
        user: User,
        keys: KeysDep,
        session: SessionDep,
        *,
        parent_id: str | None = None,
        include_item_types: str | None = None,
        exclude_item_types: str | None = None,
        media_types: str | None = None,
        recursive: bool = False,
        sort_by: str | None = None,
        sort_order: str | None = None,
        start_index: int = 0,
        limit: int = 100,
        search_term: str | None = None,
        filters: str | None = None,
        genres: str | None = None,
        genre_ids: str | None = None,
        years: str | None = None,
        ids: str | None = None,
        fields: str | None = None,
        is_played: bool | None = None,
        is_favorite: bool | None = None,
        person_ids: str | None = None,
        studio_ids: str | None = None,
        artist_ids: str | None = None,
        album_ids: str | None = None,
        name_starts_with: str | None = None,
        is_missing: bool | None = None,
        enable_total_record_count: bool = True,
    ) -> dict[str, Any]:
        if is_missing is True:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

        requested_names = {
            part.strip().lower() for part in (include_item_types or "").split(",") if part.strip()
        }
        if requested_names and requested_names <= {"playlist"}:
            return await _query_playlists(
                session,
                user,
                server_id_for_keys(keys),
                search_term=search_term,
                media_types=media_types,
                start_index=start_index,
                limit=limit,
            )

        cfg = _get_config(request)
        server_id = server_id_for_keys(keys)
        header = parse_jellyfin_auth_header(request)
        lib_ids = await _accessible_library_ids(session, user)
        if not lib_ids:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

        stmt = select(MediaItem).where(MediaItem.library_id.in_(lib_ids))

        if ids:
            id_list = [x.strip() for x in ids.split(",") if x.strip()]
            if not id_list:
                return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}
            stmt = stmt.where(MediaItem.id.in_(id_list))

        if parent_id:
            if parent_id in lib_ids:
                stmt = stmt.where(MediaItem.library_id == parent_id)
                if not recursive and not include_item_types:
                    # Top-level items inside a library
                    stmt = stmt.where(MediaItem.type.in_(["movie", "series", "artist", "book"]))
            else:
                parent_item = await session.get(MediaItem, parent_id)
                if parent_item is not None:
                    if parent_item.type == "series":
                        if recursive:
                            stmt = stmt.join(Episode, Episode.item_id == MediaItem.id).where(
                                Episode.series_id == parent_id
                            )
                        else:
                            stmt = stmt.join(Season, Season.item_id == MediaItem.id).where(
                                Season.series_id == parent_id
                            )
                    elif parent_item.type == "season":
                        stmt = stmt.join(Episode, Episode.item_id == MediaItem.id).where(
                            Episode.season_id == parent_id
                        )
                    elif parent_item.type == "artist":
                        if recursive:
                            stmt = stmt.join(Track, Track.item_id == MediaItem.id).where(
                                Track.artist_id == parent_id
                            )
                        else:
                            stmt = stmt.join(Album, Album.item_id == MediaItem.id).where(
                                Album.artist_id == parent_id
                            )
                    elif parent_item.type == "album":
                        stmt = stmt.join(Track, Track.item_id == MediaItem.id).where(
                            Track.album_id == parent_id
                        )
                    else:
                        return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}
                else:
                    # Could be a Collection
                    coll = await session.get(Collection, parent_id)
                    if coll is not None:
                        stmt = stmt.join(
                            CollectionItem, CollectionItem.media_item_id == MediaItem.id
                        ).where(CollectionItem.collection_id == parent_id)
                    else:
                        return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

        included = _parse_item_types(include_item_types)
        if included:
            stmt = stmt.where(MediaItem.type.in_(included))
        excluded = _parse_item_types(exclude_item_types)
        if excluded:
            stmt = stmt.where(MediaItem.type.notin_(excluded))

        if media_types:
            media_type_map = {
                "video": ["movie", "episode"],
                "audio": ["track"],
                "book": ["book"],
            }
            mt_types: list[str] = []
            for part in media_types.split(","):
                mt_types.extend(media_type_map.get(part.strip().lower(), []))
            if mt_types:
                stmt = stmt.where(MediaItem.type.in_(mt_types))
            else:
                return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_index}

        if search_term:
            term = f"%{search_term.strip()}%"
            stmt = stmt.where(MediaItem.title.ilike(term))

        if name_starts_with:
            stmt = stmt.where(MediaItem.title.ilike(f"{name_starts_with.strip()}%"))

        if years:
            year_vals = [int(y.strip()) for y in years.split(",") if y.strip().isdigit()]
            if year_vals:
                stmt = stmt.where(MediaItem.year.in_(year_vals))

        if genres:
            genre_names = [
                g.strip().lower() for g in genres.replace("|", ",").split(",") if g.strip()
            ]
            if genre_names:
                stmt = stmt.where(
                    MediaItem.id.in_(
                        select(ItemGenre.item_id)
                        .join(Genre, Genre.id == ItemGenre.genre_id)
                        .where(func.lower(Genre.name).in_(genre_names))
                    )
                )

        if genre_ids:
            gid_list = [g.strip() for g in genre_ids.replace("|", ",").split(",") if g.strip()]
            if gid_list:
                stmt = stmt.where(
                    MediaItem.id.in_(
                        select(ItemGenre.item_id).where(ItemGenre.genre_id.in_(gid_list))
                    )
                )

        if person_ids:
            pid_list = [p.strip() for p in person_ids.replace("|", ",").split(",") if p.strip()]
            if pid_list:
                stmt = stmt.where(
                    MediaItem.id.in_(
                        select(ItemPerson.item_id).where(ItemPerson.person_id.in_(pid_list))
                    )
                )

        if studio_ids:
            studio_names = [
                s.strip().lower() for s in studio_ids.replace("|", ",").split(",") if s.strip()
            ]
            if studio_names:
                stmt = stmt.where(
                    MediaItem.id.in_(
                        select(Series.item_id).where(func.lower(Series.network).in_(studio_names))
                    )
                )

        if artist_ids:
            aid_list = [a.strip() for a in artist_ids.replace("|", ",").split(",") if a.strip()]
            if aid_list:
                stmt = stmt.where(
                    or_(
                        MediaItem.id.in_(
                            select(Album.item_id).where(Album.artist_id.in_(aid_list))
                        ),
                        MediaItem.id.in_(
                            select(Track.item_id).where(Track.artist_id.in_(aid_list))
                        ),
                    )
                )

        if album_ids:
            alid_list = [a.strip() for a in album_ids.replace("|", ",").split(",") if a.strip()]
            if alid_list:
                stmt = stmt.where(
                    MediaItem.id.in_(select(Track.item_id).where(Track.album_id.in_(alid_list)))
                )

        filter_set = {f.strip().lower() for f in (filters or "").split(",") if f.strip()}
        want_played = (
            True
            if "isplayed" in filter_set
            else (False if "isunplayed" in filter_set else is_played)
        )
        want_resumable = "isresumable" in filter_set
        want_favorite = True if "isfavorite" in filter_set else is_favorite

        if want_played is not None or want_resumable or want_favorite is not None:
            stmt = stmt.outerjoin(
                UserItemState,
                (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
            )
            if want_played is True:
                stmt = stmt.where(UserItemState.played.is_(True))
            elif want_played is False:
                stmt = stmt.where(
                    or_(UserItemState.played.is_(None), UserItemState.played.is_(False))
                )
            if want_resumable:
                stmt = stmt.where(
                    or_(UserItemState.played.is_(None), UserItemState.played.is_(False)),
                    UserItemState.position_ms > 0,
                )
            if want_favorite is True:
                stmt = stmt.where(UserItemState.favorite.is_(True))
            elif want_favorite is False:
                stmt = stmt.where(
                    or_(UserItemState.favorite.is_(None), UserItemState.favorite.is_(False))
                )

        # Sorting
        descending = (sort_order or "").lower() == "descending"
        primary_sort = (sort_by or "SortName").split(",")[0].strip().lower()
        order_col: Any = MediaItem.sort_title
        if primary_sort in {"datecreated", "dateadded"}:
            order_col = MediaItem.added_at
        elif primary_sort in {"productionyear", "premieredate"}:
            order_col = MediaItem.year
        elif primary_sort == "communityrating":
            order_col = MediaItem.rating
        elif primary_sort == "random":
            order_col = func.random()

        stmt = stmt.order_by(
            order_col.desc() if descending else order_col.asc(), MediaItem.id.asc()
        )

        # Execute with rating filter in Python (rating ceiling is string comparison)
        all_rows = list(await session.scalars(stmt.options(*_item_load_options())))
        permitted = [
            it for it in all_rows if is_rating_permitted(it.content_rating, user.max_rating)
        ]
        total = len(permitted)
        clamped_limit = max(1, min(limit, 500))
        page = permitted[max(0, start_index) : max(0, start_index) + clamped_limit]

        states = await _load_states_map(session, user.id, [it.id for it in page])
        include_sources = "mediasources" in (fields or "").lower()
        dtos = [
            media_item_to_dto(
                it,
                server_id,
                user_state=states.get(it.id),
                include_media_sources=include_sources,
                token=header.token,
                allow_transcoding=cfg.allow_transcoding,
            )
            for it in page
        ]
        total = len(permitted) if enable_total_record_count else len(page)
        return {"Items": dtos, "TotalRecordCount": total, "StartIndex": start_index}

    @router.get("/Items")
    @router.get("/Users/{user_id}/Items")
    async def list_items(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
        userId: str | None = None,
        ParentId: str | None = None,
        parentId: str | None = None,
        IncludeItemTypes: str | None = None,
        includeItemTypes: str | None = None,
        ExcludeItemTypes: str | None = None,
        excludeItemTypes: str | None = None,
        Recursive: bool = False,
        recursive: bool = False,
        SortBy: str | None = None,
        sortBy: str | None = None,
        SortOrder: str | None = None,
        sortOrder: str | None = None,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 100,
        limit: int | None = None,
        SearchTerm: str | None = None,
        searchTerm: str | None = None,
        Filters: str | None = None,
        filters: str | None = None,
        Genres: str | None = None,
        genres: str | None = None,
        Years: str | None = None,
        years: str | None = None,
        Ids: str | None = None,
        ids: str | None = None,
        Fields: str | None = None,
        fields: str | None = None,
        MediaTypes: str | None = None,
        mediaTypes: str | None = None,
        IsPlayed: bool | None = None,
        isPlayed: bool | None = None,
        IsFavorite: bool | None = None,
        isFavorite: bool | None = None,
        PersonIds: str | None = None,
        personIds: str | None = None,
        StudioIds: str | None = None,
        studioIds: str | None = None,
        ArtistIds: str | None = None,
        artistIds: str | None = None,
        AlbumIds: str | None = None,
        albumIds: str | None = None,
        GenreIds: str | None = None,
        genreIds: str | None = None,
        NameStartsWith: str | None = None,
        nameStartsWith: str | None = None,
        IsMissing: bool | None = None,
        isMissing: bool | None = None,
        EnableTotalRecordCount: bool = True,
        enableTotalRecordCount: bool | None = None,
    ) -> dict[str, Any]:
        target_user_id = user_id or userId
        if target_user_id is not None:
            _resolve_target_user_id(target_user_id, user)
        parent = ParentId or parentId
        include_types = IncludeItemTypes or includeItemTypes
        exclude_types = ExcludeItemTypes or excludeItemTypes
        media_type_val = MediaTypes or mediaTypes
        term = SearchTerm or searchTerm
        filter_value = Filters or filters
        genre_value = Genres or genres
        genre_id_val = GenreIds or genreIds
        year_value = Years or years
        id_value = Ids or ids
        person_id_val = PersonIds or personIds
        studio_id_val = StudioIds or studioIds
        artist_id_val = ArtistIds or artistIds
        album_id_val = AlbumIds or albumIds
        starts_with_val = NameStartsWith or nameStartsWith
        played_val = isPlayed if isPlayed is not None else IsPlayed
        fav_val = isFavorite if isFavorite is not None else IsFavorite
        missing_val = isMissing if isMissing is not None else IsMissing
        total_count_val = (
            enableTotalRecordCount if enableTotalRecordCount is not None else EnableTotalRecordCount
        )
        start = startIndex if startIndex is not None else StartIndex
        page_limit = limit if limit is not None else Limit

        # Jellyfin returns library folders for a bare root query. Native clients
        # use it to populate the "My media" tab; returning media items there
        # makes them discard every entry because no collectionType is present.
        if not any(
            (
                parent,
                include_types,
                exclude_types,
                media_type_val,
                Recursive or recursive,
                term,
                filter_value,
                genre_value,
                genre_id_val,
                year_value,
                id_value,
                person_id_val,
                studio_id_val,
                artist_id_val,
                album_id_val,
                starts_with_val,
                played_val is not None,
                fav_val is not None,
                missing_val is not None,
            )
        ):
            lib_ids = await _accessible_library_ids(session, user)
            libs = (
                list(
                    await session.scalars(
                        select(Library).where(Library.id.in_(lib_ids)).order_by(Library.name.asc())
                    )
                )
                if lib_ids
                else []
            )
            items = [library_to_view_dto(lib, server_id_for_keys(keys)) for lib in libs]
            return {
                "Items": items[start : start + page_limit],
                "TotalRecordCount": len(items),
                "StartIndex": start,
            }

        return await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=parent,
            include_item_types=include_types,
            exclude_item_types=exclude_types,
            media_types=media_type_val,
            recursive=Recursive or recursive,
            sort_by=SortBy or sortBy,
            sort_order=SortOrder or sortOrder,
            start_index=start,
            limit=page_limit,
            search_term=term,
            filters=filter_value,
            genres=genre_value,
            genre_ids=genre_id_val,
            years=year_value,
            ids=id_value,
            fields=Fields or fields,
            is_played=played_val,
            is_favorite=fav_val,
            person_ids=person_id_val,
            studio_ids=studio_id_val,
            artist_ids=artist_id_val,
            album_ids=album_id_val,
            name_starts_with=starts_with_val,
            is_missing=missing_val,
            enable_total_record_count=total_count_val,
        )

    @router.get("/Items/Latest")
    @router.get("/Users/{user_id}/Items/Latest")
    async def list_latest_items(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
        userId: str | None = None,
        ParentId: str | None = None,
        parentId: str | None = None,
        IncludeItemTypes: str | None = None,
        includeItemTypes: str | None = None,
        Limit: int = 20,
        limit: int | None = None,
        Fields: str | None = None,
        fields: str | None = None,
        IsPlayed: bool | None = None,
        isPlayed: bool | None = None,
    ) -> list[dict[str, Any]]:
        target_user_id = user_id or userId
        if target_user_id is not None:
            _resolve_target_user_id(target_user_id, user)
        result = await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=ParentId or parentId,
            include_item_types=IncludeItemTypes
            or includeItemTypes
            or "Movie,Series,Episode,MusicAlbum,Book",
            recursive=True,
            sort_by="DateCreated",
            sort_order="Descending",
            start_index=0,
            limit=limit if limit is not None else Limit,
            fields=Fields or fields,
            is_played=isPlayed if isPlayed is not None else IsPlayed,
        )
        return list(result["Items"])

    @router.get("/UserItems/Resume")
    @router.get("/Items/Resume")
    @router.get("/Users/{user_id}/Items/Resume")
    async def list_resume_items(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
        userId: str | None = None,
        ParentId: str | None = None,
        parentId: str | None = None,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 12,
        limit: int | None = None,
        SearchTerm: str | None = None,
        searchTerm: str | None = None,
        MediaTypes: str | None = None,
        mediaTypes: str | None = None,
        IncludeItemTypes: str | None = None,
        includeItemTypes: str | None = None,
        ExcludeItemTypes: str | None = None,
        excludeItemTypes: str | None = None,
        Fields: str | None = None,
        fields: str | None = None,
    ) -> dict[str, Any]:
        target_user_id = user_id or userId
        if target_user_id is not None:
            _resolve_target_user_id(target_user_id, user)
        return await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=ParentId or parentId,
            include_item_types=IncludeItemTypes or includeItemTypes,
            exclude_item_types=ExcludeItemTypes or excludeItemTypes,
            media_types=MediaTypes or mediaTypes,
            recursive=True,
            filters="IsResumable",
            sort_by="DateCreated",
            sort_order="Descending",
            start_index=startIndex if startIndex is not None else StartIndex,
            limit=limit if limit is not None else Limit,
            search_term=SearchTerm or searchTerm,
            fields=Fields or fields or "MediaSources",
        )

    @router.get("/Suggestions")
    @router.get("/Items/Suggestions")
    async def get_suggestions(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
        userId: str | None = None,
        limit: int | None = None,
        Limit: int | None = None,
        type: Annotated[list[str] | None, Query()] = None,
        Type: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, Any]:
        target_user_id = user_id or userId
        if target_user_id is not None:
            _resolve_target_user_id(target_user_id, user)
        requested_types = Type or type or ["Movie", "Series"]
        return await _query_items(
            request,
            user,
            keys,
            session,
            include_item_types=",".join(requested_types),
            recursive=True,
            sort_by="DateCreated",
            sort_order="Descending",
            start_index=0,
            limit=max(1, min(Limit or limit or 6, 100)),
        )

    @router.get("/Items/Root")
    async def get_root_folder(
        user: JellyfinUser,
        keys: KeysDep,
    ) -> dict[str, Any]:
        server_id = server_id_for_keys(keys)
        return {
            "Name": "Media",
            "ServerId": server_id,
            # BaseItemDto.Id must parse as a UUID in the Kotlin SDK.
            "Id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hearth:root:{user.id}")),
            "Type": "UserRootFolder",
            "MediaType": "Unknown",
            "IsFolder": True,
        }

    @router.get("/Items/Counts")
    async def get_item_counts(
        user: JellyfinUser,
        session: SessionDep,
    ) -> dict[str, int]:
        lib_ids = await _accessible_library_ids(session, user)
        counts = {
            "MovieCount": 0,
            "SeriesCount": 0,
            "EpisodeCount": 0,
            "ArtistCount": 0,
            "ProgramCount": 0,
            "TrailerCount": 0,
            "SongCount": 0,
            "AlbumCount": 0,
            "MusicVideoCount": 0,
            "BoxSetCount": 0,
            "BookCount": 0,
            "ItemCount": 0,
        }
        if not lib_ids:
            return counts
        rows = (
            await session.execute(
                select(MediaItem.type, MediaItem.content_rating, func.count(MediaItem.id))
                .where(MediaItem.library_id.in_(lib_ids))
                .group_by(MediaItem.type, MediaItem.content_rating)
            )
        ).all()
        type_map = {
            "movie": "MovieCount",
            "series": "SeriesCount",
            "episode": "EpisodeCount",
            "artist": "ArtistCount",
            "album": "AlbumCount",
            "track": "SongCount",
            "book": "BookCount",
        }
        for item_type, content_rating, row_count in rows:
            if not is_rating_permitted(content_rating, user.max_rating):
                continue
            n = int(row_count)
            counts["ItemCount"] += n
            key = type_map.get(item_type)
            if key:
                counts[key] += n
        return counts

    @router.get("/Items/Filters")
    @router.get("/Items/Filters2")
    async def get_query_filters(
        user: JellyfinUser,
        session: SessionDep,
        ParentId: str | None = None,
        parentId: str | None = None,
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        parent = ParentId or parentId
        if parent:
            lib_ids = [lid for lid in lib_ids if lid == parent]
        if not lib_ids:
            return {"Genres": [], "Tags": [], "OfficialRatings": [], "Years": []}

        genre_rows = list(
            await session.scalars(
                select(Genre.name)
                .join(ItemGenre, ItemGenre.genre_id == Genre.id)
                .join(MediaItem, MediaItem.id == ItemGenre.item_id)
                .where(MediaItem.library_id.in_(lib_ids))
                .distinct()
                .order_by(Genre.name.asc())
            )
        )
        year_rows = list(
            await session.scalars(
                select(MediaItem.year)
                .where(MediaItem.library_id.in_(lib_ids), MediaItem.year.is_not(None))
                .distinct()
                .order_by(MediaItem.year.asc())
            )
        )
        rating_rows = list(
            await session.scalars(
                select(MediaItem.content_rating)
                .where(
                    MediaItem.library_id.in_(lib_ids),
                    MediaItem.content_rating.is_not(None),
                )
                .distinct()
                .order_by(MediaItem.content_rating.asc())
            )
        )
        permitted_ratings = [
            r for r in rating_rows if r and is_rating_permitted(r, user.max_rating)
        ]
        return {
            "Genres": genre_rows,
            "Tags": [],
            "OfficialRatings": permitted_ratings,
            "Years": year_rows,
        }

    @router.get("/Items/{item_id}")
    @router.get("/Users/{user_id}/Items/{item_id}")
    async def get_item_detail(
        item_id: str,
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        cfg = _get_config(request)
        server_id = server_id_for_keys(keys)
        header = parse_jellyfin_auth_header(request)

        lib = await session.get(Library, item_id)
        if lib is not None and await user_can_access_library(session, user, lib.id):
            return library_to_view_dto(lib, server_id)

        genre = await session.get(Genre, item_id)
        if genre is not None:
            return _genre_to_dto(
                genre,
                server_id,
                await _genre_detail_type(session, genre.id),
            )

        item = await _load_authorized_item(session, user, item_id)
        state = await session.get(UserItemState, (user.id, item.id))
        people = await _load_people_dtos(session, item.id)
        return media_item_to_dto(
            item,
            server_id,
            user_state=state,
            people=people,
            include_media_sources=True,
            token=header.token,
            allow_transcoding=cfg.allow_transcoding,
            child_count=await _child_count(session, item),
        )

    @router.get("/Items/{item_id}/SpecialFeatures")
    @router.get("/Items/{item_id}/LocalTrailers")
    @router.get("/Users/{user_id}/Items/{item_id}/SpecialFeatures")
    @router.get("/Users/{user_id}/Items/{item_id}/LocalTrailers")
    async def item_extras_empty(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        await _load_authorized_item(session, user, item_id)
        return []

    @router.get("/Items/{item_id}/Similar")
    @router.get("/Movies/{item_id}/Similar")
    @router.get("/Shows/{item_id}/Similar")
    async def similar_items(
        item_id: str,
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        Limit: int = 12,
    ) -> dict[str, Any]:
        item = await _load_authorized_item(session, user, item_id)
        jf_type = {"movie": "Movie", "series": "Series", "album": "MusicAlbum"}.get(item.type)
        res = await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=item.library_id,
            include_item_types=jf_type,
            limit=Limit + 1,
        )
        filtered = [it for it in res["Items"] if it["Id"] != item.id][:Limit]
        return {"Items": filtered, "TotalRecordCount": len(filtered), "StartIndex": 0}

    # ------------------------------------------------------------------
    # Shows (Seasons / Episodes / NextUp)
    # ------------------------------------------------------------------

    @router.get("/Shows/{series_id}/Seasons")
    async def show_seasons(
        series_id: str,
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        await _load_authorized_item(session, user, series_id)
        return await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=series_id,
            include_item_types="Season",
            sort_by="SortName",
        )

    @router.get("/Shows/{series_id}/Episodes")
    async def show_episodes(
        series_id: str,
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        SeasonId: str | None = None,
    ) -> dict[str, Any]:
        await _load_authorized_item(session, user, series_id)
        parent = SeasonId or series_id
        return await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=parent,
            include_item_types="Episode",
            recursive=True,
            fields="MediaSources",
        )

    @router.get("/Shows/NextUp")
    async def shows_next_up(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        userId: str | None = None,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 12,
        limit: int | None = None,
        ParentId: str | None = None,
        parentId: str | None = None,
        SeriesId: str | None = None,
        seriesId: str | None = None,
        Fields: str | None = None,
        fields: str | None = None,
        EnableTotalRecordCount: bool = True,
        enableTotalRecordCount: bool | None = None,
    ) -> dict[str, Any]:
        if userId is not None:
            _resolve_target_user_id(userId, user)
        cfg = _get_config(request)
        server_id = server_id_for_keys(keys)
        header = parse_jellyfin_auth_header(request)
        lib_ids = await _accessible_library_ids(session, user)
        parent_filter = ParentId or parentId
        if parent_filter:
            lib_ids = [lid for lid in lib_ids if lid == parent_filter]
        start_idx = max(0, startIndex if startIndex is not None else StartIndex)
        page_limit = max(1, min(limit if limit is not None else Limit, 100))
        if not lib_ids:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start_idx}

        # Find episodes not yet played in accessible libraries, ordered by series + season + episode
        ep_stmt = (
            select(MediaItem)
            .join(Episode, Episode.item_id == MediaItem.id)
            .outerjoin(
                UserItemState,
                (UserItemState.item_id == MediaItem.id) & (UserItemState.user_id == user.id),
            )
            .where(
                MediaItem.library_id.in_(lib_ids),
                or_(UserItemState.played.is_(None), UserItemState.played.is_(False)),
            )
        )
        target_series = SeriesId or seriesId
        if target_series:
            ep_stmt = ep_stmt.where(Episode.series_id == target_series)

        episodes = list(
            await session.scalars(
                ep_stmt.options(*_item_load_options()).order_by(
                    Episode.series_id.asc(),
                    Episode.season_number.asc(),
                    Episode.episode_number.asc(),
                )
            )
        )

        seen_series: set[str] = set()
        next_episodes: list[MediaItem] = []
        for ep in episodes:
            if not ep.episode or ep.episode.series_id in seen_series:
                continue
            if not is_rating_permitted(ep.content_rating, user.max_rating):
                continue
            seen_series.add(ep.episode.series_id)
            next_episodes.append(ep)

        total_count = len(next_episodes)
        page = next_episodes[start_idx : start_idx + page_limit]
        states = await _load_states_map(session, user.id, [it.id for it in page])
        dtos = [
            media_item_to_dto(
                it,
                server_id,
                user_state=states.get(it.id),
                include_media_sources=True,
                token=header.token,
                allow_transcoding=cfg.allow_transcoding,
            )
            for it in page
        ]
        use_total = (
            enableTotalRecordCount if enableTotalRecordCount is not None else EnableTotalRecordCount
        )
        return {
            "Items": dtos,
            "TotalRecordCount": total_count if use_total else len(dtos),
            "StartIndex": start_idx,
        }

    # ------------------------------------------------------------------
    # Artists, Genres, Search Hints
    # ------------------------------------------------------------------

    @router.get("/Artists")
    @router.get("/Artists/AlbumArtists")
    async def list_artists(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        ParentId: str | None = None,
        StartIndex: int = 0,
        Limit: int = 100,
        SearchTerm: str | None = None,
    ) -> dict[str, Any]:
        return await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=ParentId,
            include_item_types="MusicArtist",
            recursive=True,
            start_index=StartIndex,
            limit=Limit,
            search_term=SearchTerm,
        )

    @router.get("/Genres")
    async def list_genres(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        ParentId: str | None = None,
        parentId: str | None = None,
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        parent = ParentId or parentId
        parent_library = await session.get(Library, parent) if parent else None
        if parent:
            lib_ids = [lid for lid in lib_ids if lid == parent]
        if not lib_ids:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
        rows = list(
            await session.scalars(
                select(Genre)
                .join(ItemGenre, ItemGenre.genre_id == Genre.id)
                .join(MediaItem, MediaItem.id == ItemGenre.item_id)
                .where(MediaItem.library_id.in_(lib_ids))
                .distinct()
                .order_by(Genre.name.asc())
            )
        )
        server_id = server_id_for_keys(keys)
        item_type = _genre_item_type(parent_library)
        items = [_genre_to_dto(g, server_id, item_type) for g in rows]
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    @router.get("/Search/Hints")
    async def search_hints(
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        SearchTerm: str = "",
        searchTerm: str | None = None,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 20,
        limit: int | None = None,
        IncludeItemTypes: str | None = None,
        includeItemTypes: str | None = None,
        ExcludeItemTypes: str | None = None,
        excludeItemTypes: str | None = None,
        MediaTypes: str | None = None,
        mediaTypes: str | None = None,
        ParentId: str | None = None,
        parentId: str | None = None,
        IsMovie: bool | None = None,
        isMovie: bool | None = None,
        IsSeries: bool | None = None,
        isSeries: bool | None = None,
    ) -> dict[str, Any]:
        include_types = IncludeItemTypes or includeItemTypes
        if not include_types:
            flag_types: list[str] = []
            if isMovie or IsMovie:
                flag_types.append("Movie")
            if isSeries or IsSeries:
                flag_types.append("Series")
            if flag_types:
                include_types = ",".join(flag_types)
        res = await _query_items(
            request,
            user,
            keys,
            session,
            parent_id=ParentId or parentId,
            include_item_types=include_types,
            exclude_item_types=ExcludeItemTypes or excludeItemTypes,
            media_types=MediaTypes or mediaTypes,
            search_term=searchTerm if searchTerm is not None else SearchTerm,
            recursive=True,
            start_index=startIndex if startIndex is not None else StartIndex,
            limit=limit if limit is not None else Limit,
        )
        hints = [
            {
                "Id": it["Id"],
                "ItemId": it["Id"],
                "Name": it["Name"],
                "Type": it["Type"],
                "MediaType": it.get("MediaType") or "Unknown",
                "Artists": it.get("Artists") or [],
                "ProductionYear": it.get("ProductionYear"),
                "PrimaryImageTag": it.get("ImageTags", {}).get("Primary"),
                "RunTimeTicks": it.get("RunTimeTicks"),
            }
            for it in res["Items"]
        ]
        return {"SearchHints": hints, "TotalRecordCount": res["TotalRecordCount"]}

    # ------------------------------------------------------------------
    # Images
    # ------------------------------------------------------------------

    @router.get("/Items/{item_id}/Images/{image_type}")
    @router.get("/Items/{item_id}/Images/{image_type}/{image_index}")
    @router.head("/Items/{item_id}/Images/{image_type}")
    @router.head("/Items/{item_id}/Images/{image_type}/{image_index}")
    async def get_item_image(
        item_id: str,
        image_type: str,
        request: Request,
        user: OptionalJellyfinUser,
        pipeline: ImagePipelineDep,
        session: SessionDep,
        image_index: int = 0,
        maxWidth: int = Query(default=400, ge=16, le=4096),
        maxHeight: int | None = Query(default=None, ge=16, le=4096),
        width: int | None = Query(default=None, ge=16, le=4096),
        format: str = Query(default="jpeg"),
    ) -> FileResponse:
        cfg = _get_config(request)
        if user is None and not cfg.allow_unauthenticated_images:
            raise UnauthorizedError("Authentication required", code="unauthorized")

        item = await session.scalar(
            select(MediaItem).where(MediaItem.id.in_(_id_variants(item_id)))
        )
        if item is None:
            raise NotFoundError("Image not found", code="image_not_found")
        if user is not None:
            if not await user_can_access_library(session, user, item.library_id):
                raise NotFoundError("Image not found", code="image_not_found")
            if not is_rating_permitted(item.content_rating, user.max_rating):
                raise NotFoundError("Image not found", code="image_not_found")

        kind = _IMAGE_TYPE_TO_KIND.get(image_type.lower())
        if kind is None:
            raise NotFoundError("Image not found", code="image_not_found")

        # Episode cards ask for a Thumb that Hearth usually does not have; fall
        # back to the item's backdrop/poster rather than returning no image.
        fallback_kinds = {
            "thumb": ("thumb", "backdrop", "poster"),
            "backdrop": ("backdrop", "poster"),
        }.get(kind, (kind,))
        images: list[ImageModel] = []
        for candidate in fallback_kinds:
            images = list(
                await session.scalars(
                    select(ImageModel)
                    .where(ImageModel.item_id == item.id, ImageModel.kind == candidate)
                    .order_by(ImageModel.is_primary.desc(), ImageModel.created_at.asc())
                )
            )
            if images:
                break
        if not images and item.type == "episode":
            # Episodes have no artwork of their own; serve the series backdrop
            # or poster so episode cards and thumbnails are not blank.
            episode_row = await session.scalar(
                select(Episode).where(Episode.item_id == item.id)
            )
            if episode_row is not None and episode_row.series_id:
                for candidate in ("backdrop", "poster"):
                    images = list(
                        await session.scalars(
                            select(ImageModel)
                            .where(
                                ImageModel.item_id == episode_row.series_id,
                                ImageModel.kind == candidate,
                            )
                            .order_by(ImageModel.is_primary.desc(), ImageModel.created_at.asc())
                        )
                    )
                    if images:
                        break
        if not images or image_index < 0 or image_index >= len(images):
            raise NotFoundError("Image not found", code="image_not_found")

        image = images[image_index]
        if not Path(image.local_path).is_file():
            raise NotFoundError("Image not found", code="image_not_found")

        target_width = width or maxWidth
        # Clients such as Jamfish size by maxHeight only (square album art);
        # honour it when no explicit width/maxWidth was given.
        if width is None and maxWidth == 400 and maxHeight is not None:
            target_width = maxHeight
        fmt = format.lower()
        if fmt == "jpg":
            fmt = "jpeg"
        if fmt not in {"webp", "jpeg", "png"}:
            fmt = "jpeg"

        variant = await pipeline.ensure_variant(
            image.id, image.local_path, width=target_width, image_format=fmt
        )
        media_type = {"webp": "image/webp", "jpeg": "image/jpeg", "png": "image/png"}[fmt]
        return FileResponse(
            variant,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # ------------------------------------------------------------------
    # PlaybackInfo, Direct Stream, HLS Transcode, Subtitles
    # ------------------------------------------------------------------

    @router.get("/Items/{item_id}/PlaybackInfo")
    @router.post("/Items/{item_id}/PlaybackInfo")
    async def get_playback_info(
        item_id: str,
        request: Request,
        user: JellyfinUser,
        session: SessionDep,
        MediaSourceId: str | None = None,
        mediaSourceId: str | None = None,
        AudioStreamIndex: int | None = None,
        audioStreamIndex: int | None = None,
        SubtitleStreamIndex: int | None = None,
        subtitleStreamIndex: int | None = None,
        EnableDirectPlay: bool | None = None,
        enableDirectPlay: bool | None = None,
        EnableDirectStream: bool | None = None,
        enableDirectStream: bool | None = None,
        EnableTranscoding: bool | None = None,
        enableTranscoding: bool | None = None,
        body: Annotated[dict[str, Any] | None, Body()] = None,
    ) -> dict[str, Any]:
        cfg = _get_config(request)
        header = parse_jellyfin_auth_header(request)
        item = await _load_authorized_item(session, user, item_id)
        payload = body or {}

        req_source_id = payload.get("MediaSourceId") or MediaSourceId or mediaSourceId
        req_audio_idx = payload.get("AudioStreamIndex")
        if req_audio_idx is None:
            req_audio_idx = audioStreamIndex if audioStreamIndex is not None else AudioStreamIndex
        req_sub_idx = payload.get("SubtitleStreamIndex")
        if req_sub_idx is None:
            req_sub_idx = (
                subtitleStreamIndex if subtitleStreamIndex is not None else SubtitleStreamIndex
            )
        req_direct_play = payload.get("EnableDirectPlay")
        if req_direct_play is None:
            req_direct_play = enableDirectPlay if enableDirectPlay is not None else EnableDirectPlay
        req_direct_stream = payload.get("EnableDirectStream")
        if req_direct_stream is None:
            req_direct_stream = (
                enableDirectStream if enableDirectStream is not None else EnableDirectStream
            )
        req_transcode = payload.get("EnableTranscoding")
        if req_transcode is None:
            req_transcode = (
                enableTranscoding if enableTranscoding is not None else EnableTranscoding
            )

        allow_transcode = cfg.allow_transcoding and user.allow_transcode
        if req_transcode is False:
            allow_transcode = False

        external_ass = _client_supports_external_ass(payload)
        sources = build_media_sources(
            item,
            token=header.token,
            allow_transcoding=allow_transcode,
            external_ass=external_ass,
        )
        if req_source_id:
            matching = [s for s in sources if s["Id"] == req_source_id]
            if matching:
                sources = matching

        for src in sources:
            if req_direct_play is False:
                src["SupportsDirectPlay"] = False
            if req_direct_stream is False:
                src["SupportsDirectStream"] = False
                src["DirectStreamUrl"] = None
            if req_audio_idx is not None:
                with contextlib.suppress(TypeError, ValueError):
                    src["DefaultAudioStreamIndex"] = int(req_audio_idx)
            if req_sub_idx is not None:
                with contextlib.suppress(TypeError, ValueError):
                    src["DefaultSubtitleStreamIndex"] = int(req_sub_idx)

        # Bitmap or client-unsupported styled subtitles must be burned into the
        # video, which requires transcoding. Mark the stream Encode and include
        # it in the transcoding URL so the client picks the HLS path.
        if req_sub_idx is not None and int(req_sub_idx) >= 0 and allow_transcode:
            sub_index = int(req_sub_idx)
            for src in sources:
                subtitle = next(
                    (
                        s
                        for s in src.get("MediaStreams", [])
                        if s.get("Type") == "Subtitle" and s.get("Index") == sub_index
                    ),
                    None,
                )
                if subtitle is None:
                    continue
                if not _subtitle_requires_burn_in(
                    payload, subtitle.get("Codec"), external_ass
                ):
                    break
                if not src.get("SupportsTranscoding") or not src.get("TranscodingUrl"):
                    break
                subtitle["DeliveryMethod"] = "Encode"
                src["SupportsDirectPlay"] = False
                src["SupportsDirectStream"] = False
                src["DirectStreamUrl"] = None
                transcode_url = src["TranscodingUrl"]
                separator = "&" if "?" in transcode_url else "?"
                src["TranscodingUrl"] = (
                    f"{transcode_url}{separator}SubtitleStreamIndex={sub_index}"
                    "&SubtitleMethod=Encode"
                )
                break

        response: dict[str, Any] = {
            "MediaSources": sources,
            "PlaySessionId": f"jf-{item.id}",
        }
        if not sources:
            # Android TV dereferences the first media source without a
            # null check and crashes; an error code makes it show a
            # "cannot play" message instead.
            response["ErrorCode"] = "NoCompatibleStream"
        return response

    @router.get("/MediaSegments/{item_id}")
    async def get_media_segments(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
    ) -> dict[str, Any]:
        # Hearth has no media-segment (intro/outro) data. Returning an empty
        # result matters: without this route the request falls through to
        # the dashboard HTML, the SDK fails to deserialize it, and the
        # Android TV audio player crashes on the uncaught exception.
        await _load_authorized_item(session, user, item_id)
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}

    @router.get("/Videos/{item_id}/stream")
    @router.get("/Videos/{item_id}/stream.{container}")
    @router.head("/Videos/{item_id}/stream")
    @router.head("/Videos/{item_id}/stream.{container}")
    @router.get("/Audio/{item_id}/stream")
    @router.get("/Audio/{item_id}/stream.{container}")
    @router.get("/Audio/{item_id}/universal")
    @router.head("/Audio/{item_id}/stream")
    @router.head("/Audio/{item_id}/stream.{container}")
    @router.head("/Audio/{item_id}/universal")
    async def stream_jellyfin_media(
        item_id: str,
        request: Request,
        user: OptionalJellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
        MediaSourceId: str | None = None,
        container: str | None = None,
        Container: str | None = None,
        AudioCodec: str | None = None,
        TranscodingContainer: str | None = None,
        TranscodingProtocol: str | None = None,
        MaxStreamingBitrate: int | None = None,
        StartTimeTicks: int = 0,
    ) -> Response:
        cfg = _get_config(request)
        if user is None:
            if not cfg.allow_unauthenticated_streams:
                raise UnauthorizedError("Authentication required", code="unauthorized")
            item = await session.scalar(
                select(MediaItem)
                .options(*_item_load_options())
                .where(MediaItem.id.in_(_id_variants(item_id)))
            )
            if item is None:
                raise NotFoundError("Media file not found", code="file_not_found")
            files = _item_files_for_playback(item)
            if not files:
                raise NotFoundError("Media file not found", code="file_not_found")
            selected = next((f for f in files if f.id == MediaSourceId), files[0])
            return await _serve_media_file(
                request, session, item, selected, settings.stream_chunk_bytes
            )

        item = await _load_authorized_item(session, user, item_id)
        files = _item_files_for_playback(item)
        if not files:
            raise NotFoundError("Media file not found", code="file_not_found")
        selected = next((f for f in files if f.id == MediaSourceId), files[0])
        # /Audio/{id}/universal is a negotiation endpoint: clients (Jamfish,
        # Finamp) state which container/codec pairs they can direct-play and
        # ask for HLS transcoding otherwise. Serving the raw file there makes
        # clients that forced an HLS MediaItem try to parse audio bytes as a
        # playlist and silently play nothing.
        if (
            request.method == "GET"
            and request.url.path.rstrip("/").endswith("/universal")
            and item.type == "track"
            and _universal_needs_transcode(
                container_param=Container,
                max_streaming_bitrate=MaxStreamingBitrate,
                source_container=_container_name(selected),
                source_codec=audio_codec_name(selected),
                source_bitrate=selected.bit_rate,
            )
            and cfg.allow_transcoding
            and user.allow_transcode
        ):
            roots = list(
                await session.scalars(
                    select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
                )
            )
            if not path_is_within_roots(Path(selected.path), roots):
                raise NotFoundError("Media file not found", code="file_not_found")
            hls_session_id = await _start_audio_hls_session(
                settings, item, selected, start_ticks=StartTimeTicks
            )
            if hls_session_id is not None:
                token = parse_jellyfin_auth_header(request).token or ""
                return RedirectResponse(
                    url=(
                        f"/Audio/{item.id}/hls/{hls_session_id}/stream.m3u8"
                        f"?api_key={quote(token)}"
                    ),
                    status_code=status.HTTP_302_FOUND,
                )
        viewer = Viewer(user=user, item_id=item.id)
        return await stream_media_file(
            selected.id,
            request.method,
            request.headers,
            viewer,
            settings.stream_chunk_bytes,
            session,
        )

    @router.get("/Audio/{item_id}/hls/{session_id}/{filename}")
    async def stream_jellyfin_audio_hls(
        item_id: str,
        session_id: str,
        filename: str,
        request: Request,
        user: OptionalJellyfinUser,
        db_session: SessionDep,
    ) -> Response:
        cfg = _get_config(request)
        if user is None and not cfg.allow_unauthenticated_streams:
            raise UnauthorizedError("Authentication required", code="unauthorized")
        if user is not None:
            await _load_authorized_item(db_session, user, item_id)
        session = await _get_audio_hls_session(session_id, item_id)
        if session is None:
            raise NotFoundError("Transcode session not found", code="file_not_found")
        output_dir = Path(session["dir"])
        if filename == "stream.m3u8":
            playlist = output_dir / "stream.m3u8"
            if not await asyncio.to_thread(playlist.is_file):
                raise NotFoundError("Transcode playlist not found", code="file_not_found")
            return FileResponse(
                playlist,
                media_type="application/x-mpegURL",
                headers={"Cache-Control": "no-store"},
            )
        if _AUDIO_HLS_SEGMENT_RE.fullmatch(filename):
            segment = output_dir / filename
            if not await asyncio.to_thread(segment.is_file):
                raise NotFoundError("Transcode segment not found", code="file_not_found")
            return FileResponse(segment, media_type="video/MP2T")
        raise NotFoundError("Transcode segment not found", code="file_not_found")

    @router.websocket("/socket")
    async def jellyfin_socket(websocket: WebSocket) -> None:
        # Jellyfin clients (Jamfish, Wholphin) open /socket for server events
        # and drop into a reconnect loop when the upgrade is rejected. Resolve
        # the token from every location clients use — query string and the
        # MediaBrowser Authorization header — and hold the connection with
        # keep-alives. A token-less socket is accepted: it carries no user data,
        # and rejecting it is what caused the endless 403 retries.
        token = (
            websocket.query_params.get("api_key")
            or websocket.query_params.get("ApiKey")
            or websocket.headers.get("x-emby-token")
            or parse_jellyfin_auth_header(websocket).token  # type: ignore[arg-type]
        )
        if token:
            try:
                settings = websocket.app.state.settings
                keys = get_keys(websocket, settings)  # type: ignore[arg-type]
                decode_jellyfin_token(token, settings=settings, key=keys.jwt)
            except Exception:
                await websocket.close(code=1008)
                return
        await websocket.accept()
        try:
            await websocket.send_json(_force_keep_alive_message())
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            return

    @router.get("/Videos/{item_id}/master.m3u8")
    async def stream_jellyfin_hls(
        item_id: str,
        request: Request,
        user: JellyfinUser,
        settings: SettingsDep,
        keys: KeysDep,
        session: SessionDep,
        MediaSourceId: str | None = None,
        StartTimeTicks: int = 0,
        SubtitleStreamIndex: int | None = None,
        SubtitleMethod: str | None = None,
    ) -> RedirectResponse:
        cfg = _get_config(request)
        if not cfg.allow_transcoding or not user.allow_transcode:
            raise NotFoundError("Transcoding disabled", code="transcode_disabled")

        item = await _load_authorized_item(session, user, item_id)
        files = _item_files_for_playback(item)
        if not files:
            raise NotFoundError("Media file not found", code="file_not_found")
        media_file = next((f for f in files if f.id == MediaSourceId), files[0])

        roots = list(
            await session.scalars(
                select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
            )
        )
        if not path_is_within_roots(Path(media_file.path), roots):
            raise NotFoundError("Media file not found", code="file_not_found")

        probe_res = ProbeResult.model_validate(
            {"container": media_file.container or "mp4", **(media_file.streams_json or {})}
        )
        server_caps = await probe_transcode_capabilities(settings)
        client_caps = ClientCapabilities(
            video_codecs=["h264"],
            audio_codecs=["aac"],
            containers=["mp4"],
        )
        limits = UserLimits(
            max_bitrate=user.max_bitrate,
            allow_transcode=user.allow_transcode,
        )
        start_seconds = max(0.0, ticks_to_ms(StartTimeTicks) / 1000.0)
        burn_index: int | None = None
        if SubtitleStreamIndex is not None and SubtitleStreamIndex >= 0:
            method = (SubtitleMethod or "").lower()
            if method in {"", "encode", "burnin", "burn_in"}:
                burn_index = SubtitleStreamIndex
        playback_options = PlaybackOptions(
            quality="auto",
            subtitle_track_index=burn_index,
            force_burn_in_subtitles=burn_index is not None,
        )
        if burn_index is not None:
            # Pre-extract the styled ASS so Hearth's burn-in uses it (and the
            # container fonts) instead of falling back to plain WebVTT.
            subtitle_streams = [
                s for s in probe_res.streams if s.codec_type == "subtitle"
            ]
            ordinal = next(
                (
                    idx
                    for idx, s in enumerate(subtitle_streams)
                    if s.index == burn_index
                ),
                None,
            )
            track = next(
                (
                    t
                    for t in text_subtitle_tracks(probe_res.streams)
                    if t.ordinal == ordinal
                ),
                None,
            )
            if track is not None:
                try:
                    stat = Path(media_file.path).stat()
                    burn_cache = embedded_subtitle_cache_dir(
                        Path(settings.transcode_dir) / "subtitles",
                        media_file.id,
                        stat.st_mtime,
                        stat.st_size,
                    )
                    await ensure_embedded_subtitles(
                        media_file.path,
                        [track],
                        burn_cache,
                        ffmpeg_binary=settings.ffmpeg_binary,
                    )
                except Exception:  # noqa: BLE001 - burn-in can fall back to VTT
                    logger.warning("failed preparing ASS for subtitle burn-in")
        plan = evaluate_playback_plan(
            probe_res,
            client_caps,
            limits,
            server_caps,
            playback_options,
            user_agent=request.headers.get("user-agent"),
            file_extension=Path(media_file.path).suffix,
        )
        manager = get_session_manager(settings)
        # Reuse an existing session for the same playback when the client
        # re-requests master.m3u8 (some clients retry after a transient error).
        # Creating a new session each time exhausts the concurrency limit and
        # the server starts answering 503.
        transcode_session = None
        req_burn_in = getattr(plan, "subtitle_burn_in_index", None)
        for existing in list(manager.sessions.values()):
            existing_plan = getattr(existing, "plan", None)
            existing_burn_in = getattr(existing_plan, "subtitle_burn_in_index", None)
            if (
                not existing.is_stopped
                and existing.user_id == user.id
                and existing.item_id == item.id
                and existing.file_id == media_file.id
                and abs((existing.start_offset or 0.0) - start_seconds) < 1.0
                and existing_burn_in == req_burn_in
            ):
                transcode_session = existing
                break
        if transcode_session is None:
            transcode_session = await manager.create_session(
                user_id=user.id,
                item_id=item.id,
                file_id=media_file.id,
                input_path=Path(media_file.path),
                plan=plan,
                start_offset=start_seconds,
                duration_seconds=media_file.duration_seconds or probe_res.duration_seconds or 0.0,
                source_video=probe_res.primary_video,
                source_audio=probe_res.audio_streams[0] if probe_res.audio_streams else None,
                font_attachments=probe_res.font_attachments,
            )
        media_token, _ = create_media_token(
            user_id=user.id,
            token_version=user.token_version,
            settings=settings,
            key=keys.media,
            item_id=item.id,
            session_id=transcode_session.id,
        )
        return RedirectResponse(
            url=f"/api/v1/hls/{transcode_session.id}/master.m3u8?token={quote(media_token)}",
            status_code=status.HTTP_302_FOUND,
        )

    @router.get("/Videos/{item_id}/{media_source_id}/Subtitles/{index}/Stream.{fmt}")
    @router.get("/Videos/{item_id}/{media_source_id}/Subtitles/{index}/{start_ticks}/Stream.{fmt}")
    async def get_jellyfin_subtitle(
        item_id: str,
        media_source_id: str,
        index: int,
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
        start_ticks: int = 0,
        fmt: str = "vtt",
        subId: str | None = None,
    ) -> Response:
        item = await _load_authorized_item(session, user, item_id)
        files = _item_files_for_playback(item)
        media_file = next((f for f in files if f.id == media_source_id), None)
        if media_file is None:
            raise NotFoundError("Subtitle not found", code="subtitle_not_found")

        roots = list(
            await session.scalars(
                select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
            )
        )
        if not path_is_within_roots(Path(media_file.path), roots):
            raise NotFoundError("Subtitle not found", code="subtitle_not_found")

        target_fmt = fmt.lower().lstrip(".")
        wants_srt = target_fmt == "srt"
        wants_ass = target_fmt == "ass"

        if subId:
            sub_ref = decode_subtitle_id(subId)
            if sub_ref is None or sub_ref.file_id != media_file.id:
                raise NotFoundError("Subtitle not found", code="subtitle_not_found")
            sub_path = Path(media_file.path).parent / sub_ref.name
            if not path_is_within_roots(sub_path, roots) or not sub_path.is_file():
                raise NotFoundError("Subtitle not found", code="subtitle_not_found")
            raw_bytes = sub_path.read_bytes()
            text = decode_subtitle_bytes(raw_bytes)
            src_suffix = sub_path.suffix.lower() or ".srt"
            if wants_ass and src_suffix in {".ass", ".ssa"}:
                return Response(content=text, media_type="text/x-ssa; charset=utf-8")
            if wants_srt and src_suffix == ".srt":
                return Response(content=text, media_type="application/x-subrip; charset=utf-8")
            vtt = text if src_suffix == ".vtt" else convert_to_webvtt(text, src_suffix)
            return Response(content=vtt, media_type="text/vtt; charset=utf-8")

        probe_res = ProbeResult.model_validate(
            {"container": media_file.container or "mp4", **(media_file.streams_json or {})}
        )
        subtitle_streams = [s for s in probe_res.streams if s.codec_type == "subtitle"]
        ordinal = next(
            (ord_idx for ord_idx, s in enumerate(subtitle_streams) if s.index == index),
            None,
        )
        tracks = text_subtitle_tracks(probe_res.streams)
        track = next((t for t in tracks if t.ordinal == ordinal), None)
        if track is None or ordinal is None:
            raise NotFoundError("Subtitle not found", code="subtitle_not_found")

        cache_dir = embedded_subtitle_cache_dir(
            settings.data_dir / "cache" / "subtitles",
            media_file.id,
            media_file.mtime,
            media_file.size_bytes,
        )
        if wants_ass:
            await ensure_embedded_subtitles(
                media_file.path,
                [track],
                cache_dir,
                ffmpeg_binary=settings.ffmpeg_binary,
            )
            cached_ass = await read_embedded_subtitle(cache_dir, track.ordinal, "ass")
            if cached_ass is None:
                cached_ass = await extract_embedded_subtitle(
                    media_file.path,
                    track.ordinal,
                    "ass",
                )
            if cached_ass is not None:
                return Response(content=cached_ass, media_type="text/x-ssa; charset=utf-8")
            # Fall through to WebVTT when ASS extraction is unavailable.

        if wants_srt:
            extracted_srt = await extract_embedded_subtitle(
                media_file.path,
                track.ordinal,
                "srt",
            )
            if not extracted_srt:
                raise NotFoundError("Subtitle not found", code="subtitle_not_found")
            return Response(content=extracted_srt, media_type="application/x-subrip; charset=utf-8")

        await ensure_embedded_subtitles(
            media_file.path,
            [track],
            cache_dir,
            ffmpeg_binary=settings.ffmpeg_binary,
        )
        cached = await read_embedded_subtitle(cache_dir, track.ordinal, "vtt")
        if cached is None:
            cached = await extract_embedded_subtitle(
                media_file.path,
                track.ordinal,
                "vtt",
            )
        if cached is None:
            raise NotFoundError("Subtitle not found", code="subtitle_not_found")
        return Response(content=cached, media_type="text/vtt; charset=utf-8")

    @router.get("/Videos/{item_id}/{media_source_id}/Attachments/{index}")
    async def get_media_attachment(
        item_id: str,
        media_source_id: str,
        index: int,
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
    ) -> FileResponse:
        """Serve an embedded container attachment (e.g. an ASS font)."""
        item = await _load_authorized_item(session, user, item_id)
        files = _item_files_for_playback(item)
        media_file = next((f for f in files if f.id == media_source_id), None)
        if media_file is None:
            raise NotFoundError("Attachment not found", code="attachment_not_found")
        roots = list(
            await session.scalars(
                select(LibraryPath.path).where(LibraryPath.library_id == item.library_id)
            )
        )
        if not path_is_within_roots(Path(media_file.path), roots):
            raise NotFoundError("Attachment not found", code="attachment_not_found")

        probe_res = _probe_from_file(media_file)
        attachment = next(
            (att for att in probe_res.all_attachments if att.index == index), None
        )
        if attachment is None:
            raise NotFoundError("Attachment not found", code="attachment_not_found")

        media_type = attachment.mime_type or "application/octet-stream"
        if media_type.lower() == "application/octet-stream" and attachment.filename:
            media_type = {
                ".ttf": "font/ttf",
                ".otf": "font/otf",
                ".ttc": "font/collection",
                ".woff": "font/woff",
                ".woff2": "font/woff2",
            }.get(Path(attachment.filename).suffix.lower(), media_type)

        fonts_dir = Path(settings.transcode_dir) / "fonts"
        cache_path = attachment_cache_path(fonts_dir, media_file.id, index)
        try:
            await extract_attachment(
                Path(media_file.path),
                attachment,
                cache_path,
                ffmpeg_binary=settings.ffmpeg_binary,
            )
        except AttachmentExtractionError as exc:
            raise NotFoundError(
                "Attachment could not be extracted", code="attachment_not_found"
            ) from exc
        return FileResponse(
            cache_path,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # ------------------------------------------------------------------
    # Sessions & Playback Progress / UserData
    # ------------------------------------------------------------------

    @router.post("/Sessions/Capabilities", status_code=status.HTTP_204_NO_CONTENT)
    @router.post("/Sessions/Capabilities/Full", status_code=status.HTTP_204_NO_CONTENT)
    async def sessions_capabilities(_user: JellyfinUser) -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/Sessions")
    async def list_sessions(
        request: Request,
        user: JellyfinUser,
    ) -> list[dict[str, Any]]:
        header = parse_jellyfin_auth_header(request)
        activity_dt = format_jf_datetime(user.last_login_at or user.updated_at or utcnow())
        return [
            {
                "Id": header.device_id,
                "UserId": user.id,
                "UserName": user.username,
                "Client": header.client,
                "DeviceName": header.device,
                "DeviceId": header.device_id,
                "ApplicationVersion": header.version,
                "LastActivityDate": activity_dt,
                "LastPlaybackCheckIn": activity_dt,
                "IsActive": True,
                "SupportsMediaControl": False,
                "SupportsRemoteControl": False,
                "HasCustomDeviceName": False,
                "PlayableMediaTypes": ["Audio", "Video"],
                "SupportedCommands": [],
            }
        ]

    async def _update_playback_state(
        *,
        session: AsyncSession,
        user: User,
        item_id: str,
        position_ticks: int | None,
        watched_threshold: float,
        playback_session_gap_seconds: int,
        is_start: bool = False,
        is_stop: bool = False,
    ) -> None:
        async with _STATE_LOCK:
            await session.rollback()
            await session.refresh(user)
            item = await _load_authorized_item(session, user, item_id)
            state = await _load_or_create_state(session, user.id, item.id)
            now = utcnow()

            if is_start:
                gap_exceeded = (
                    state.last_played_at is None
                    or (now - state.last_played_at).total_seconds() >= playback_session_gap_seconds
                )
                if gap_exceeded:
                    # Rows created outside this plugin can have a NULL count.
                    state.play_count = int(state.play_count or 0) + 1

            files = _item_files_for_playback(item)
            primary_file = files[0] if files else None
            duration_s = item.runtime_seconds or (
                primary_file.duration_seconds if primary_file else None
            )
            duration_ms = int(duration_s * 1000) if duration_s else None
            chapters = chapters_from_streams(primary_file.streams_json if primary_file else None)

            pos_ms = ticks_to_ms(position_ticks)
            decision = resolve_watch_state(
                position_ms=pos_ms,
                duration_ms=duration_ms,
                chapters=chapters,
                threshold=watched_threshold,
            )
            state.position_ms = 0 if (is_stop and decision.watched) else decision.position_ms
            if decision.watched:
                state.played = True
            state.last_played_at = now
            await session.commit()

    @router.post("/Sessions/Playing", status_code=status.HTTP_204_NO_CONTENT)
    async def report_playing_start(
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
        body: Annotated[dict[str, Any], Body()],
    ) -> Response:
        item_id = str(body.get("ItemId") or "").strip()
        if item_id:
            await _update_playback_state(
                session=session,
                user=user,
                item_id=item_id,
                position_ticks=body.get("PositionTicks"),
                watched_threshold=settings.watched_threshold,
                playback_session_gap_seconds=settings.playback_session_gap_seconds,
                is_start=True,
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/Sessions/Playing/Progress", status_code=status.HTTP_204_NO_CONTENT)
    async def report_playing_progress(
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
        body: Annotated[dict[str, Any], Body()],
    ) -> Response:
        item_id = str(body.get("ItemId") or "").strip()
        if item_id:
            await _update_playback_state(
                session=session,
                user=user,
                item_id=item_id,
                position_ticks=body.get("PositionTicks"),
                watched_threshold=settings.watched_threshold,
                playback_session_gap_seconds=settings.playback_session_gap_seconds,
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/Sessions/Playing/Stopped", status_code=status.HTTP_204_NO_CONTENT)
    async def report_playing_stopped(
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
        body: Annotated[dict[str, Any], Body()],
    ) -> Response:
        item_id = str(body.get("ItemId") or "").strip()
        if item_id:
            await _update_playback_state(
                session=session,
                user=user,
                item_id=item_id,
                position_ticks=body.get("PositionTicks"),
                watched_threshold=settings.watched_threshold,
                playback_session_gap_seconds=settings.playback_session_gap_seconds,
                is_stop=True,
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/UserItems/{item_id}/UserData")
    async def get_item_user_data(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
    ) -> dict[str, Any]:
        item = await _load_authorized_item(session, user, item_id)
        state = await session.get(UserItemState, (user.id, item.id))
        return user_data_dto(item.id, state)

    @router.post("/UserPlayedItems/{item_id}")
    @router.post("/Users/{user_id}/PlayedItems/{item_id}")
    async def mark_item_played(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        async with _STATE_LOCK:
            await session.rollback()
            await session.refresh(user)
            item = await _load_authorized_item(session, user, item_id)
            state = await _load_or_create_state(session, user.id, item.id)
            state.played = True
            state.position_ms = 0
            state.play_count = max(1, int(state.play_count or 0))
            state.last_played_at = utcnow()
            await session.commit()
            return user_data_dto(item.id, state)

    @router.delete("/UserPlayedItems/{item_id}")
    @router.delete("/Users/{user_id}/PlayedItems/{item_id}")
    async def mark_item_unplayed(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        async with _STATE_LOCK:
            await session.rollback()
            await session.refresh(user)
            item = await _load_authorized_item(session, user, item_id)
            state = await _load_or_create_state(session, user.id, item.id)
            state.played = False
            state.position_ms = 0
            await session.commit()
            return user_data_dto(item.id, state)

    @router.post("/UserFavoriteItems/{item_id}")
    @router.post("/Users/{user_id}/FavoriteItems/{item_id}")
    async def mark_item_favorite(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        async with _STATE_LOCK:
            await session.rollback()
            await session.refresh(user)
            item = await _load_authorized_item(session, user, item_id)
            state = await _load_or_create_state(session, user.id, item.id)
            state.favorite = True
            await session.commit()
            return user_data_dto(item.id, state)

    @router.delete("/UserFavoriteItems/{item_id}")
    @router.delete("/Users/{user_id}/FavoriteItems/{item_id}")
    async def unmark_item_favorite(
        item_id: str,
        user: JellyfinUser,
        session: SessionDep,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        if user_id is not None:
            _resolve_target_user_id(user_id, user)
        async with _STATE_LOCK:
            await session.rollback()
            await session.refresh(user)
            item = await _load_authorized_item(session, user, item_id)
            state = await _load_or_create_state(session, user.id, item.id)
            state.favorite = False
            await session.commit()
            return user_data_dto(item.id, state)

    # ------------------------------------------------------------------
    # Additional 12.4.0 Read / Browsing / Session Endpoints
    # ------------------------------------------------------------------

    @router.get("/GetUtcTime")
    async def get_utc_time() -> dict[str, str]:
        now_str = format_jf_datetime(utcnow()) or "1970-01-01T00:00:00.0000000Z"
        return {
            "RequestReceptionTime": now_str,
            "ResponseTransmissionTime": now_str,
        }

    @router.get("/Users")
    async def list_users(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> list[dict[str, Any]]:
        server_id = server_id_for_keys(keys)
        if user.role == "admin":
            users = list(await session.scalars(select(User).order_by(User.username.asc())))
            return [user_to_dto(u, server_id) for u in users]
        return [user_to_dto(user, server_id)]

    @router.get("/Library/MediaFolders")
    async def get_media_folders(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        libs = (
            list(
                await session.scalars(
                    select(Library).where(Library.id.in_(lib_ids)).order_by(Library.name.asc())
                )
            )
            if lib_ids
            else []
        )
        server_id = server_id_for_keys(keys)
        items = [library_to_view_dto(lib, server_id) for lib in libs]
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    @router.get("/Items/{item_id}/Ancestors")
    async def get_item_ancestors(
        item_id: str,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> list[dict[str, Any]]:
        item = await _load_authorized_item(session, user, item_id)
        server_id = server_id_for_keys(keys)
        ancestors: list[dict[str, Any]] = []

        if item.type == "episode" and item.episode:
            if item.episode.season_id:
                season_item = await session.scalar(
                    select(MediaItem)
                    .options(*_item_load_options())
                    .where(MediaItem.id == item.episode.season_id)
                )
                if season_item is not None:
                    ancestors.append(media_item_to_dto(season_item, server_id))
            series_item = await session.scalar(
                select(MediaItem)
                .options(*_item_load_options())
                .where(MediaItem.id == item.episode.series_id)
            )
            if series_item is not None:
                ancestors.append(media_item_to_dto(series_item, server_id))
        elif item.type == "season" and item.season:
            series_item = await session.scalar(
                select(MediaItem)
                .options(*_item_load_options())
                .where(MediaItem.id == item.season.series_id)
            )
            if series_item is not None:
                ancestors.append(media_item_to_dto(series_item, server_id))
        elif item.type == "track" and item.track:
            if item.track.album_id:
                album_item = await session.scalar(
                    select(MediaItem)
                    .options(*_item_load_options())
                    .where(MediaItem.id == item.track.album_id)
                )
                if album_item is not None:
                    ancestors.append(media_item_to_dto(album_item, server_id))
            if item.track.artist_id:
                artist_item = await session.scalar(
                    select(MediaItem)
                    .options(*_item_load_options())
                    .where(MediaItem.id == item.track.artist_id)
                )
                if artist_item is not None:
                    ancestors.append(media_item_to_dto(artist_item, server_id))
        elif item.type == "album" and item.album and item.album.artist_id:
            artist_item = await session.scalar(
                select(MediaItem)
                .options(*_item_load_options())
                .where(MediaItem.id == item.album.artist_id)
            )
            if artist_item is not None:
                ancestors.append(media_item_to_dto(artist_item, server_id))

        lib = await session.get(Library, item.library_id)
        if lib is not None:
            ancestors.append(library_to_view_dto(lib, server_id))
        return ancestors

    @router.get("/Items/{item_id}/Download")
    @router.get("/Items/{item_id}/File")
    async def download_item_file(
        item_id: str,
        request: Request,
        user: JellyfinUser,
        settings: SettingsDep,
        session: SessionDep,
    ) -> Response:
        item = await _load_authorized_item(session, user, item_id)
        files = _item_files_for_playback(item)
        if not files:
            raise NotFoundError("Media file not found", code="file_not_found")
        selected = files[0]
        viewer = Viewer(user=user, item_id=item.id)
        response = await stream_media_file(
            selected.id,
            request.method,
            request.headers,
            viewer,
            settings.stream_chunk_bytes,
            session,
        )
        if request.url.path.endswith("/Download"):
            filename = Path(selected.path).name.replace('"', "")
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @router.get("/Items/{item_id}/Collections")
    async def get_item_collections(
        item_id: str,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> list[dict[str, Any]]:
        item = await _load_authorized_item(session, user, item_id)
        server_id = server_id_for_keys(keys)
        collections = list(
            await session.scalars(
                select(Collection)
                .join(CollectionItem, CollectionItem.collection_id == Collection.id)
                .where(CollectionItem.media_item_id == item.id)
                .order_by(Collection.name.asc())
            )
        )
        return [
            {
                "Name": c.name,
                "Id": c.id,
                "ServerId": server_id,
                "Type": "BoxSet",
                "MediaType": "Unknown",
                "IsFolder": True,
                "Overview": c.overview,
            }
            for c in collections
        ]

    # ------------------------------------------------------------------
    # Client compatibility shims
    #
    # Wholphin (via the Jellyfin SDK) calls these endpoints. Unmatched paths
    # fall through to Hearth's single-page app and return 200 text/html, which
    # fails the SDK's JSON deserializer; answer them with valid empty payloads
    # (or 404 for media the plugin does not provide).
    # ------------------------------------------------------------------

    @router.get("/Items/{item_id}/Intros")
    async def get_item_intros(item_id: str, _user: JellyfinUser) -> dict[str, Any]:
        return _empty_item_result()

    @router.get("/Items/{item_id}/InstantMix")
    async def get_item_instant_mix(item_id: str, _user: JellyfinUser) -> dict[str, Any]:
        return _empty_item_result()

    @router.get("/Items/{item_id}/ThemeSongs")
    async def get_item_theme_songs(item_id: str, _user: JellyfinUser) -> dict[str, Any]:
        # ThemeMediaResult requires a non-null OwnerId UUID.
        try:
            owner_id = str(uuid.UUID(item_id))
        except ValueError:
            owner_id = str(uuid.uuid4())
        return {"Items": [], "TotalRecordCount": 0, "StartIndex": 0, "OwnerId": owner_id}

    @router.get("/Videos/{item_id}/AdditionalParts")
    async def get_video_additional_parts(item_id: str, _user: JellyfinUser) -> dict[str, Any]:
        return _empty_item_result()

    @router.get("/Items/{item_id}/RemoteSearch/Subtitles/{language}")
    async def search_remote_subtitles(
        item_id: str, language: str, _user: JellyfinUser
    ) -> list[Any]:
        return []

    @router.post("/Items/{item_id}/RemoteSearch/Subtitles/{subtitle_id}")
    async def download_remote_subtitle(
        item_id: str, subtitle_id: str, _user: JellyfinUser
    ) -> Response:
        raise NotFoundError("Remote subtitle provider not available", code="not_found")

    @router.get("/Localization/Cultures")
    async def get_localization_cultures() -> list[Any]:
        return []

    @router.get("/Localization/ParentalRatings")
    async def get_localization_parental_ratings() -> list[Any]:
        return []

    @router.get("/Studios")
    async def get_studios(
        user: JellyfinUser, keys: KeysDep, session: SessionDep
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        if not lib_ids:
            return _empty_item_result()
        networks = [
            name
            for name in await session.scalars(
                select(Series.network)
                .join(MediaItem, MediaItem.id == Series.item_id)
                .where(
                    MediaItem.library_id.in_(lib_ids),
                    Series.network.is_not(None),
                    Series.network != "",
                )
                .distinct()
                .order_by(Series.network.asc())
            )
            if name
        ]
        server_id = server_id_for_keys(keys)
        items = [
            {
                "Name": network,
                "Id": studio_id(network),
                "ServerId": server_id,
                "Type": "Studio",
                "IsFolder": False,
            }
            for network in networks
        ]
        return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}

    @router.get("/UserImage")
    async def get_user_image(_user: JellyfinUser) -> Response:
        # Hearth has no user avatars; 404 makes clients show their placeholder.
        raise NotFoundError("User image not available", code="not_found")

    @router.get("/Audio/{item_id}/Lyrics")
    async def get_audio_lyrics(item_id: str, _user: JellyfinUser) -> Response:
        raise NotFoundError("Lyrics not available", code="not_found")

    @router.post("/ClientLog/Document")
    async def post_client_log(request: Request, _user: JellyfinUser) -> dict[str, str]:
        # Accept client crash reports/logs; the body is intentionally discarded.
        await request.body()
        return {"FileName": "hearth-client-log.txt"}

    @router.get("/Shows/Upcoming")
    async def get_upcoming_episodes(_user: JellyfinUser) -> dict[str, Any]:
        return _empty_item_result()

    @router.delete(
        "/Videos/ActiveEncodings", status_code=status.HTTP_204_NO_CONTENT
    )
    async def stop_active_encodings(
        _user: JellyfinUser,
        deviceId: str | None = None,
        playSessionId: str | None = None,
    ) -> Response:
        # Android TV cancels its transcode before switching streams; there is
        # nothing to stop server-side, but it must answer so playback continues.
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/Branding/Splashscreen")
    async def get_branding_splashscreen() -> Response:
        raise NotFoundError("Splashscreen not available", code="not_found")

    @router.get("/FallbackFont/Fonts")
    async def get_fallback_fonts(_user: JellyfinUser) -> list[Any]:
        # No admin-configured fallback font library. Embedded fonts are served
        # per media via MediaAttachments/Attachments instead.
        return []

    @router.get("/FallbackFont/Fonts/{name}")
    async def get_fallback_font(name: str, _user: JellyfinUser) -> Response:
        raise NotFoundError("Fallback font not found", code="not_found")

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    @router.get("/Playlists/{playlist_id}")
    async def get_playlist(
        playlist_id: str,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
            raise NotFoundError("Playlist not found", code="playlist_not_found")
        lib_ids = await _accessible_library_ids(session, user)
        visible_count = sum(
            1
            for entry in playlist.items
            if entry.item is not None
            and entry.item.library_id in lib_ids
            and is_rating_permitted(entry.item.content_rating, user.max_rating)
        )
        return {
            "Name": playlist.name,
            "Id": playlist.id,
            "ServerId": server_id_for_keys(keys),
            "Type": "Playlist",
            "MediaType": "Unknown",
            "IsFolder": True,
            "Overview": playlist.description,
            "ChildCount": visible_count,
        }

    @router.get("/Playlists/{playlist_id}/Items")
    async def get_playlist_items(
        playlist_id: str,
        request: Request,
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 100,
        limit: int | None = None,
    ) -> dict[str, Any]:
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != user.id and user.role != "admin"):
            raise NotFoundError("Playlist not found", code="playlist_not_found")

        cfg = _get_config(request)
        server_id = server_id_for_keys(keys)
        header = parse_jellyfin_auth_header(request)
        lib_ids = set(await _accessible_library_ids(session, user))

        rows = list(
            await session.scalars(
                select(MediaItem)
                .join(PlaylistItem, PlaylistItem.item_id == MediaItem.id)
                .where(PlaylistItem.playlist_id == playlist_id)
                .options(*_item_load_options())
                .order_by(PlaylistItem.position.asc())
            )
        )
        permitted = [
            it
            for it in rows
            if it.library_id in lib_ids and is_rating_permitted(it.content_rating, user.max_rating)
        ]
        start = max(0, startIndex if startIndex is not None else StartIndex)
        page_limit = max(1, min(limit if limit is not None else Limit, 500))
        page = permitted[start : start + page_limit]
        states = await _load_states_map(session, user.id, [it.id for it in page])
        dtos = [
            media_item_to_dto(
                it,
                server_id,
                user_state=states.get(it.id),
                include_media_sources=True,
                token=header.token,
                allow_transcoding=cfg.allow_transcoding,
            )
            for it in page
        ]
        return {"Items": dtos, "TotalRecordCount": len(permitted), "StartIndex": start}

    @router.get("/Playlists/{playlist_id}/Users/{user_id}")
    async def get_playlist_user(
        playlist_id: str,
        user_id: str,
        user: JellyfinUser,
        session: SessionDep,
    ) -> dict[str, Any]:
        target_id = _resolve_target_user_id(user_id, user)
        playlist = await session.get(Playlist, playlist_id)
        if playlist is None or (playlist.user_id != target_id and user.role != "admin"):
            raise NotFoundError("Playlist not found", code="playlist_not_found")
        return {"UserId": target_id, "CanEdit": True}

    @router.post("/Playlists")
    async def create_playlist(
        user: JellyfinUser,
        session: SessionDep,
        body: Annotated[dict[str, Any] | None, Body()] = None,
    ) -> dict[str, Any]:
        data = body or {}
        name = str(data.get("Name") or "").strip()
        if not name:
            raise ValidationError("Playlist name cannot be empty", code="empty_playlist_name")
        item_ids = [str(item) for item in (data.get("Ids") or []) if str(item).strip()]
        resolved_ids: list[str] = []
        if item_ids:
            for item_id in item_ids:
                resolved = await _load_authorized_item(session, user, item_id)
                resolved_ids.append(resolved.id)
        now = utcnow()
        playlist = Playlist(
            user_id=user.id,
            name=name,
            created_at=now,
            updated_at=now,
        )
        session.add(playlist)
        await session.flush()
        for position, item_id in enumerate(resolved_ids):
            session.add(
                PlaylistItem(playlist_id=playlist.id, item_id=item_id, position=position)
            )
        await session.commit()
        return {"Id": playlist.id}

    @router.post("/Playlists/{playlist_id}/Items", status_code=status.HTTP_204_NO_CONTENT)
    async def add_playlist_items(
        playlist_id: str,
        user: JellyfinUser,
        session: SessionDep,
        ids: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        playlist = await _load_editable_playlist(session, playlist_id, user)
        item_ids = _split_query_ids(ids)
        if not item_ids:
            raise ValidationError("No item IDs provided", code="no_item_ids")
        resolved_ids: list[str] = []
        for item_id in item_ids:
            resolved = await _load_authorized_item(session, user, item_id)
            resolved_ids.append(resolved.id)
        max_position = await session.scalar(
            select(func.max(PlaylistItem.position)).where(
                PlaylistItem.playlist_id == playlist.id
            )
        )
        next_position = (max_position if max_position is not None else -1) + 1
        for item_id in resolved_ids:
            session.add(
                PlaylistItem(playlist_id=playlist.id, item_id=item_id, position=next_position)
            )
            next_position += 1
        playlist.updated_at = utcnow()
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/Playlists/{playlist_id}/Items", status_code=status.HTTP_204_NO_CONTENT)
    async def remove_playlist_items(
        playlist_id: str,
        user: JellyfinUser,
        session: SessionDep,
        entryIds: Annotated[list[str] | None, Query()] = None,
    ) -> Response:
        playlist = await _load_editable_playlist(session, playlist_id, user)
        entry_ids = _split_query_ids(entryIds)
        if entry_ids:
            # Wholphin passes media item IDs; Jellyfin clients may pass entry IDs.
            entries = list(
                await session.scalars(
                    select(PlaylistItem).where(
                        PlaylistItem.playlist_id == playlist.id,
                        (PlaylistItem.id.in_(entry_ids))
                        | (PlaylistItem.item_id.in_(entry_ids)),
                    )
                )
            )
            for entry in entries:
                await session.delete(entry)
            await session.flush()
        await _compact_playlist_positions(session, playlist.id)
        playlist.updated_at = utcnow()
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post(
        "/Playlists/{playlist_id}/Items/{item_id}/Move/{new_index}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def move_playlist_item(
        playlist_id: str,
        item_id: str,
        new_index: int,
        user: JellyfinUser,
        session: SessionDep,
    ) -> Response:
        playlist = await _load_editable_playlist(session, playlist_id, user)
        entries = list(
            await session.scalars(
                select(PlaylistItem)
                .where(PlaylistItem.playlist_id == playlist.id)
                .order_by(PlaylistItem.position.asc())
            )
        )
        target = next(
            (entry for entry in entries if entry.id == item_id or entry.item_id == item_id),
            None,
        )
        if target is None:
            raise NotFoundError("Playlist item not found", code="item_not_found")
        entries.remove(target)
        entries.insert(max(0, min(new_index, len(entries))), target)
        for index, entry in enumerate(entries):
            entry.position = -(index + 1)
        await session.flush()
        for position, entry in enumerate(entries):
            entry.position = position
        playlist.updated_at = utcnow()
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get("/Persons")
    async def list_persons(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        SearchTerm: str | None = None,
        searchTerm: str | None = None,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 100,
        limit: int | None = None,
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        start = max(0, startIndex if startIndex is not None else StartIndex)
        page_limit = max(1, min(limit if limit is not None else Limit, 500))
        if not lib_ids:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start}
        stmt = (
            select(Person)
            .join(ItemPerson, ItemPerson.person_id == Person.id)
            .join(MediaItem, MediaItem.id == ItemPerson.item_id)
            .where(MediaItem.library_id.in_(lib_ids))
            .distinct()
            .order_by(Person.name.asc())
        )
        term = SearchTerm or searchTerm
        if term:
            stmt = stmt.where(Person.name.ilike(f"%{term.strip()}%"))
        rows = list(await session.scalars(stmt))
        server_id = server_id_for_keys(keys)
        page = rows[start : start + page_limit]
        items = [
            {
                "Name": p.name,
                "Id": p.id,
                "ServerId": server_id,
                "Type": "Person",
                "MediaType": "Unknown",
                "IsFolder": True,
            }
            for p in page
        ]
        return {"Items": items, "TotalRecordCount": len(rows), "StartIndex": start}

    @router.get("/Persons/{name}")
    async def get_person_by_name(
        name: str,
        _user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        person = await session.scalar(select(Person).where(func.lower(Person.name) == name.lower()))
        if person is None:
            raise NotFoundError("Person not found", code="person_not_found")
        return {
            "Name": person.name,
            "Id": person.id,
            "ServerId": server_id_for_keys(keys),
            "Type": "Person",
            "MediaType": "Unknown",
            "IsFolder": True,
        }

    @router.get("/Genres/{genre_name}")
    async def get_genre_by_name(
        genre_name: str,
        _user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
    ) -> dict[str, Any]:
        genre = await session.scalar(
            select(Genre).where(func.lower(Genre.name) == genre_name.lower())
        )
        if genre is None:
            raise NotFoundError("Genre not found", code="genre_not_found")
        return _genre_to_dto(
            genre,
            server_id_for_keys(keys),
            await _genre_detail_type(session, genre.id),
        )

    @router.get("/Years")
    async def list_years(
        user: JellyfinUser,
        keys: KeysDep,
        session: SessionDep,
        StartIndex: int = 0,
        startIndex: int | None = None,
        Limit: int = 100,
        limit: int | None = None,
    ) -> dict[str, Any]:
        lib_ids = await _accessible_library_ids(session, user)
        start = max(0, startIndex if startIndex is not None else StartIndex)
        page_limit = max(1, min(limit if limit is not None else Limit, 500))
        if not lib_ids:
            return {"Items": [], "TotalRecordCount": 0, "StartIndex": start}
        years = list(
            await session.scalars(
                select(MediaItem.year)
                .where(MediaItem.library_id.in_(lib_ids), MediaItem.year.is_not(None))
                .distinct()
                .order_by(MediaItem.year.desc())
            )
        )
        server_id = server_id_for_keys(keys)
        page = years[start : start + page_limit]
        items = [
            {
                "Name": str(y),
                # BaseItemDto.Id must parse as a UUID in the Kotlin SDK.
                "Id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hearth:year:{y}")),
                "ServerId": server_id,
                "Type": "Year",
                "MediaType": "Unknown",
                "IsFolder": True,
                "ProductionYear": y,
            }
            for y in page
        ]
        return {"Items": items, "TotalRecordCount": len(years), "StartIndex": start}

    @router.get("/Years/{year}")
    async def get_year(
        year: int,
        _user: JellyfinUser,
        keys: KeysDep,
    ) -> dict[str, Any]:
        return {
            "Name": str(year),
            "Id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hearth:year:{year}")),
            "ServerId": server_id_for_keys(keys),
            "Type": "Year",
            "MediaType": "Unknown",
            "IsFolder": True,
            "ProductionYear": year,
        }

    @router.post("/Sessions/Playing/Ping", status_code=status.HTTP_204_NO_CONTENT)
    @router.post("/Sessions/Viewing", status_code=status.HTTP_204_NO_CONTENT)
    async def sessions_ping_or_viewing(_user: JellyfinUser) -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
