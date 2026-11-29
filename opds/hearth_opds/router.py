"""HTTP routes for the OPDS catalog, PSE streaming and progression sync."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from app.api.v1.stream import stream_media_file
from app.core.deps import (
    KeysDep,
    LoginLimiterDep,
    SessionDep,
    SettingsDep,
    Viewer,
    get_image_pipeline,
)
from app.core.errors import NotFoundError
from app.db.models import BookProgress, Image, User, UserItemState
from hearth_opds.auth import authentication_document, resolve_user
from hearth_opds.catalog import cover_image_id, find_book, list_books, progress_map
from hearth_opds.constants import (
    ATOM_FEED_MEDIA_TYPE,
    ATOM_NAV_MEDIA_TYPE,
    AUTH_DOC_MEDIA_TYPE,
)
from hearth_opds.feed import (
    books_feed,
    opensearch_description,
    root_feed,
    xml_response,
)
from hearth_opds.pages import comic_file, count_pages, extract_jpeg, item_file
from hearth_opds.progression import (
    ProgressionError,
    empty_response,
    parse_update,
    problem,
    progression_response,
)

if TYPE_CHECKING:
    from opds.plugin import OpdsPlugin


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def create_opds_router(plugin: OpdsPlugin) -> APIRouter:
    """Build the router mounted by Hearth at /opds."""
    router = APIRouter(prefix="/opds", tags=["opds"])

    def base_url(request: Request) -> str:
        configured = plugin.config.public_url.strip()
        return configured.rstrip("/") if configured else str(request.base_url).rstrip("/")

    async def authenticate(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> User | Response:
        return await resolve_user(request, session, settings, keys, limiter, base_url(request))

    @router.get("")
    @router.get("/")
    async def catalog_root(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        return xml_response(root_feed(base_url(request)), ATOM_NAV_MEDIA_TYPE)

    @router.get("/osd")
    async def open_search_description(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        return opensearch_description(base_url(request))

    async def _books_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        title: str,
        query: str | None,
        page: int,
        page_size: int,
        sort: str,
        letter: str | None,
        library_id: str | None,
        author_id: str | None,
        series_id: str | None,
        favorite: bool,
    ) -> Response:
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        items, total = await list_books(
            session,
            user,
            page=page,
            page_size=page_size,
            sort=sort,
            letter=letter,
            library_id=library_id,
            author_id=author_id,
            series_id=series_id,
            query=query,
            favorite=favorite,
        )
        progress = await progress_map(session, user, [item.id for item in items])
        counts: dict[str, int] = {}
        if plugin.config.enable_page_streaming:
            for item in items:
                media_file = item_file(item)
                if media_file is None:
                    continue
                counts[item.id] = await asyncio.to_thread(count_pages, Path(media_file.path))
        self_href = str(request.url)
        feed = books_feed(
            base_url(request),
            self_href,
            title,
            items,
            progress,
            counts,
            total,
            page,
            page_size,
            plugin.config,
        )
        return xml_response(feed, ATOM_FEED_MEDIA_TYPE)

    @router.get("/books")
    async def books(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
        sort: str = "title",
        letter: str | None = None,
        library_id: str | None = None,
        author_id: str | None = None,
        series_id: str | None = None,
        favorite: bool = False,
    ) -> Response:
        return await _books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            title="Hearth Books",
            query=None,
            page=page,
            page_size=page_size or plugin.config.feed_page_size,
            sort=sort,
            letter=letter,
            library_id=library_id,
            author_id=author_id,
            series_id=series_id,
            favorite=favorite,
        )

    @router.get("/search")
    @router.get("/search/{terms}")
    async def search(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        terms: str | None = None,
        q: str | None = Query(default=None, max_length=255),
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            title=f"Search results for {q or terms or ''}".strip(),
            query=(q or terms or "").strip() or None,
            page=page,
            page_size=page_size or plugin.config.feed_page_size,
            sort="title",
            letter=None,
            library_id=None,
            author_id=None,
            series_id=None,
            favorite=False,
        )

    async def _cover(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        width: int,
    ) -> Response:
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        book = await find_book(session, user, book_id)
        if book is None:
            raise NotFoundError("Book not found", code="book_not_found")
        image_id = cover_image_id(book)
        if image_id is None:
            raise NotFoundError("Cover not found", code="cover_not_found")
        image = await session.get(Image, image_id)
        if image is None or image.item_id != book_id:
            raise NotFoundError("Cover not found", code="cover_not_found")
        original = Path(image.local_path)
        if not original.is_file():
            raise NotFoundError("Cover not found", code="cover_not_found")
        pipeline = get_image_pipeline(request)
        variant = await pipeline.ensure_variant(
            image.id, image.local_path, width=width, image_format="jpeg"
        )
        return FileResponse(variant, media_type="image/jpeg")

    @router.get("/cover/{book_id}")
    async def cover(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        width: int = Query(default=800, ge=50, le=4096),
    ) -> Response:
        return await _cover(request, session, settings, keys, limiter, book_id, width)

    @router.get("/thumbnail/{book_id}")
    async def thumbnail(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        return await _cover(
            request, session, settings, keys, limiter, book_id, plugin.config.thumbnail_width
        )

    @router.get("/download/{book_id}")
    async def download(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        format: str | None = None,
    ) -> Response:
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        book = await find_book(session, user, book_id)
        if book is None:
            raise NotFoundError("Book not found", code="book_not_found")
        wanted = (format or "").lower().lstrip(".")
        active = [
            media_file
            for media_file in book.files
            if media_file.missing_since is None
            and (not wanted or media_file.container == wanted)
        ]
        if not active:
            raise NotFoundError("Format not available", code="format_not_found")
        media_file = active[0]
        return await stream_media_file(
            media_file.id,
            request.method,
            request.headers,
            Viewer(user=user),
            settings.stream_chunk_bytes,
            session,
            download_filename=f"{book.title}.{media_file.container}",
        )

    @router.get("/stream/{book_id}")
    async def stream_page(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        page: int = Query(default=0, ge=0),
        width: int | None = Query(default=None, ge=50, le=4096),
    ) -> Response:
        if not plugin.config.enable_page_streaming:
            raise NotFoundError("Page streaming is disabled", code="pse_disabled")
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        book = await find_book(session, user, book_id)
        if book is None:
            raise NotFoundError("Book not found", code="book_not_found")
        media_file = await comic_file(session, book)
        if media_file is None:
            raise NotFoundError("No streamable file found", code="comic_not_found")
        path = Path(media_file.path)
        count = await asyncio.to_thread(count_pages, path)
        if page >= count or count == 0:
            raise NotFoundError("Page not found", code="page_not_found")
        max_width = min(width, plugin.config.max_page_width, 4096) if width else None
        data = await extract_jpeg(path, page, max_width)
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @router.get("/authentication.json")
    async def authentication_json(request: Request) -> JSONResponse:
        return JSONResponse(
            content=authentication_document(base_url(request)),
            media_type=AUTH_DOC_MEDIA_TYPE,
        )

    @router.get("/progression/{book_id}")
    async def get_progression(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        if not plugin.config.enable_progression:
            raise NotFoundError("Progression is disabled", code="progression_disabled")
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        book = await find_book(session, user, book_id)
        if book is None:
            return problem(403, "progression-incorrect-user", "Book is not available to this user.")
        progress = await session.get(BookProgress, (user.id, book_id))
        if progress is None:
            return empty_response()
        return progression_response(progress, user)

    @router.put("/progression/{book_id}")
    async def put_progression(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        if not plugin.config.enable_progression:
            raise NotFoundError("Progression is disabled", code="progression_disabled")
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        user = authenticated
        book = await find_book(session, user, book_id)
        if book is None:
            return problem(403, "progression-incorrect-user", "Book is not available to this user.")

        try:
            payload = await request.json()
        except Exception:
            return problem(
                400, "progression-invalid-payload", "Request body must be valid JSON."
            )
        try:
            values = parse_update(payload)
        except ProgressionError as exc:
            return problem(exc.status, exc.error, exc.title)

        modified: datetime = values["modified"]  # type: ignore[assignment]
        existing = await session.get(BookProgress, (user.id, book_id))
        if existing is not None and modified < _aware(existing.updated_at):
            return problem(
                409, "progression-date", "A more recent progression point is already available."
            )

        created = existing is None
        if existing is None:
            existing = BookProgress(
                user_id=user.id,
                book_id=book_id,
                locator=values["locator"] or "",  # type: ignore[arg-type]
                percentage=values["percentage"],  # type: ignore[arg-type]
                device_name=values["device_name"],  # type: ignore[arg-type]
                completed=bool(values["completed"]),
                updated_at=modified,
            )
            session.add(existing)
        else:
            existing.locator = values["locator"] or existing.locator  # type: ignore[assignment]
            existing.percentage = values["percentage"]  # type: ignore[assignment]
            existing.device_name = values["device_name"] or existing.device_name  # type: ignore[assignment]
            existing.completed = bool(values["completed"])
            existing.updated_at = modified

        state = await session.get(UserItemState, (user.id, book_id))
        played = bool(values["completed"])
        if state is None:
            session.add(
                UserItemState(
                    user_id=user.id,
                    item_id=book_id,
                    played=played,
                    last_played_at=datetime.now(UTC),
                )
            )
        else:
            state.played = played
            state.last_played_at = datetime.now(UTC)

        await session.commit()
        return progression_response(existing, user, status=201 if created else 200)

    return router
