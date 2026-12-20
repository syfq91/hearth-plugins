"""HTTP routes for the OPDS catalog, PSE streaming and progression sync."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute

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
from hearth_opds.auth import SESSION_COOKIE_NAME, authentication_document, resolve_user
from hearth_opds.catalog import (
    cover_image_id,
    find_book,
    find_folder,
    find_genre,
    folder_child_id,
    folder_child_names,
    list_books,
    list_genres,
    list_root_folders,
    progress_map,
)
from hearth_opds.constants import (
    ATOM_FEED_MEDIA_TYPE,
    ATOM_NAV_MEDIA_TYPE,
    AUTH_DOC_MEDIA_TYPE,
    EPUB_MEDIA_TYPE,
)
from hearth_opds.epub import optimize_epub
from hearth_opds.feed import (
    books_feed,
    catalog_path,
    folders_feed,
    genres_feed,
    letters_feed,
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


def _forwarded(request: Request, header: str) -> str | None:
    """Return the first value of a proxy header, or ``None`` when empty."""
    value = request.headers.get(header, "").split(",")[0].strip()
    return value or None


def _mark_private(response: Response) -> None:
    """Keep authenticated responses out of shared caches."""
    response.headers.setdefault("Cache-Control", "private, no-store")
    vary = [part.strip() for part in response.headers.get("vary", "").split(",") if part.strip()]
    lowered = {part.lower() for part in vary}
    for name in ("Authorization", "Cookie"):
        if name.lower() not in lowered:
            vary.append(name)
            lowered.add(name.lower())
    response.headers["Vary"] = ", ".join(vary)


class OpdsRoute(APIRoute):
    """Attach the OPDS session cookie and private cache headers to responses."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def with_session(request: Request) -> Response:
            response = await handler(request)
            cookie = getattr(request.state, "opds_session", None)
            if cookie is not None and response.status_code < 400:
                response.set_cookie(
                    SESSION_COOKIE_NAME,
                    cookie.token,
                    max_age=cookie.max_age,
                    path="/opds",
                    httponly=True,
                    secure=cookie.secure,
                    samesite="strict",
                )
            if getattr(request.state, "opds_authenticated", False):
                _mark_private(response)
            return response

        return with_session


def create_opds_router(plugin: OpdsPlugin) -> APIRouter:
    """Build the router mounted by Hearth at /opds."""
    router = APIRouter(prefix="/opds", tags=["opds"], route_class=OpdsRoute)

    def base_url(request: Request) -> str:
        configured = plugin.config.public_url.strip()
        if configured:
            return configured.rstrip("/")
        trusted = plugin.context.settings.trust_proxy_headers
        scheme = (_forwarded(request, "x-forwarded-proto") if trusted else None) or (
            request.url.scheme
        )
        host = (_forwarded(request, "x-forwarded-host") if trusted else None) or (
            request.headers.get("host")
        )
        if host:
            root_path = request.scope.get("root_path", "").rstrip("/")
            return f"{scheme}://{host}{root_path}"
        return str(request.base_url).rstrip("/")

    def request_href(request: Request) -> str:
        """Return this request's absolute URL on the catalog's canonical origin."""
        base = base_url(request)
        root_path = request.scope.get("root_path", "")
        path = request.url.path
        if root_path and path.startswith(root_path):
            path = path[len(root_path) :] or "/"
        query = request.url.query
        return f"{base}{path}" + (f"?{query}" if query else "")

    async def authenticate(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> User | Response:
        return await resolve_user(
            request,
            session,
            settings,
            keys,
            limiter,
            base_url(request),
            session_days=plugin.config.session_cookie_days,
        )

    def require_optimized() -> None:
        if not plugin.config.enable_optimized_epub:
            raise NotFoundError("Optimized catalog is disabled", code="optimized_disabled")

    async def _root_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        return xml_response(root_feed(base_url(request), optimized), ATOM_NAV_MEDIA_TYPE)

    @router.get("")
    @router.get("/")
    async def catalog_root(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _root_response(
            request, session, settings, keys, limiter, optimized=False
        )

    @router.get("/optimized")
    async def optimized_root(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _root_response(
            request, session, settings, keys, limiter, optimized=True
        )

    async def _osd_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        return opensearch_description(base_url(request), optimized)

    @router.get("/osd")
    async def open_search_description(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _osd_response(
            request, session, settings, keys, limiter, optimized=False
        )

    @router.get("/optimized/osd")
    async def optimized_search_description(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _osd_response(
            request, session, settings, keys, limiter, optimized=True
        )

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
        optimized: bool = False,
        genre_id: str | None = None,
        folder_prefix: str | None = None,
        up_href: str | None = None,
        children: tuple[tuple[str, str], ...] = (),
        user: User | None = None,
    ) -> Response:
        if optimized:
            require_optimized()
        if user is None:
            user = await authenticate(request, session, settings, keys, limiter)
        if isinstance(user, Response):
            return user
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
            genre_id=genre_id,
            folder_prefix=folder_prefix,
        )
        progress = await progress_map(session, user, [item.id for item in items])
        counts: dict[str, int] = {}
        if plugin.config.enable_page_streaming:
            semaphore = asyncio.Semaphore(6)

            async def _count_item(item_id: str, path_str: str) -> tuple[str, int]:
                async with semaphore:
                    return item_id, await asyncio.to_thread(count_pages, Path(path_str))

            targets = [
                (item.id, media_file.path)
                for item in items
                if (media_file := item_file(item)) is not None
            ]
            if targets:
                results = await asyncio.gather(
                    *(_count_item(item_id, path_str) for item_id, path_str in targets)
                )
                counts = dict(results)
        feed = books_feed(
            base_url(request),
            request_href(request),
            title,
            items,
            progress,
            counts,
            total,
            page,
            page_size,
            plugin.config,
            optimized=optimized,
            up_href=up_href,
            children=children,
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

    @router.get("/optimized/books")
    async def optimized_books(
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
            title="Hearth Optimized Books",
            query=None,
            page=page,
            page_size=page_size or plugin.config.feed_page_size,
            sort=sort,
            letter=letter,
            library_id=library_id,
            author_id=author_id,
            series_id=series_id,
            favorite=favorite,
            optimized=True,
            up_href=f"{base_url(request)}{catalog_path(True)}",
        )

    @router.get("/optimized/search")
    @router.get("/optimized/search/{terms}")
    async def optimized_search(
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
            optimized=True,
            up_href=f"{base_url(request)}{catalog_path(True)}",
        )

    async def _letters_index_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        return xml_response(letters_feed(base_url(request), optimized), ATOM_NAV_MEDIA_TYPE)

    @router.get("/books/letters")
    async def books_letters(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _letters_index_response(
            request, session, settings, keys, limiter, optimized=False
        )

    @router.get("/optimized/books/letters")
    async def optimized_books_letters(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _letters_index_response(
            request, session, settings, keys, limiter, optimized=True
        )

    async def _letters_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        letter: str,
        page: int,
        page_size: int,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        if letter != "00" and len(letter) != 1:
            raise NotFoundError("Invalid letter", code="invalid_letter")
        return await _books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            title="All Books" if letter == "00" else f"Books starting with {letter}",
            query=None,
            page=page,
            page_size=page_size,
            sort="title",
            letter=None if letter == "00" else letter,
            library_id=None,
            author_id=None,
            series_id=None,
            favorite=False,
            optimized=optimized,
            up_href=f"{base_url(request)}{catalog_path(optimized)}/books",
        )

    @router.get("/books/letter/{letter}")
    async def books_by_letter(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        letter: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _letters_response(
            request,
            session,
            settings,
            keys,
            limiter,
            letter,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=False,
        )

    @router.get("/optimized/books/letter/{letter}")
    async def optimized_books_by_letter(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        letter: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _letters_response(
            request,
            session,
            settings,
            keys,
            limiter,
            letter,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=True,
        )

    async def _genres_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        genres = await list_genres(session, authenticated)
        return xml_response(
            genres_feed(base_url(request), genres, optimized), ATOM_NAV_MEDIA_TYPE
        )

    @router.get("/genres")
    async def genres(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _genres_response(
            request, session, settings, keys, limiter, optimized=False
        )

    @router.get("/optimized/genres")
    async def optimized_genres(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _genres_response(
            request, session, settings, keys, limiter, optimized=True
        )

    async def _genre_books_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        genre_id: str,
        page: int,
        page_size: int,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        genre = await find_genre(session, authenticated, genre_id)
        if genre is None:
            raise NotFoundError("Genre not found", code="genre_not_found")
        return await _books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            title=f"Books in {genre.name}",
            query=None,
            page=page,
            page_size=page_size,
            sort="title",
            letter=None,
            library_id=None,
            author_id=None,
            series_id=None,
            favorite=False,
            optimized=optimized,
            genre_id=genre.id,
            up_href=f"{base_url(request)}{catalog_path(optimized)}/genres",
            user=authenticated,
        )

    @router.get("/genres/{genre_id}")
    async def genre_books(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        genre_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _genre_books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            genre_id,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=False,
        )

    @router.get("/optimized/genres/{genre_id}")
    async def optimized_genre_books(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        genre_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _genre_books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            genre_id,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=True,
        )

    async def _folders_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        folders = await list_root_folders(session, authenticated)
        return xml_response(
            folders_feed(base_url(request), folders, optimized), ATOM_NAV_MEDIA_TYPE
        )

    @router.get("/folders")
    async def folders(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _folders_response(
            request, session, settings, keys, limiter, optimized=False
        )

    @router.get("/optimized/folders")
    async def optimized_folders(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
    ) -> Response:
        return await _folders_response(
            request, session, settings, keys, limiter, optimized=True
        )

    async def _folder_response(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        folder_id: str,
        page: int,
        page_size: int,
        *,
        optimized: bool,
    ) -> Response:
        if optimized:
            require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        folder = await find_folder(session, authenticated, folder_id)
        if folder is None:
            raise NotFoundError("Folder not found", code="folder_not_found")
        names = await folder_child_names(session, folder)
        path = catalog_path(optimized)
        children = tuple(
            (name, f"{base_url(request)}{path}/folders/{folder_child_id(folder, name)}")
            for name in names
        )
        up_href = f"{base_url(request)}{path}"
        if folder.parent_id:
            up_href = f"{base_url(request)}{path}/folders/{folder.parent_id}"
        return await _books_response(
            request,
            session,
            settings,
            keys,
            limiter,
            title=folder.name,
            query=None,
            page=page,
            page_size=page_size,
            sort="title",
            letter=None,
            library_id=folder.library_id,
            author_id=None,
            series_id=None,
            favorite=False,
            optimized=optimized,
            folder_prefix=folder.prefix,
            up_href=up_href,
            children=children,
            user=authenticated,
        )

    @router.get("/folders/{folder_id}")
    async def folder_books(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        folder_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _folder_response(
            request,
            session,
            settings,
            keys,
            limiter,
            folder_id,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=False,
        )

    @router.get("/optimized/folders/{folder_id}")
    async def optimized_folder_books(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        folder_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=500),
    ) -> Response:
        return await _folder_response(
            request,
            session,
            settings,
            keys,
            limiter,
            folder_id,
            page,
            page_size or plugin.config.feed_page_size,
            optimized=True,
        )

    async def _cover(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        width: int,
        *,
        optimized: bool = False,
    ) -> Response:
        if optimized:
            require_optimized()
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
        if not await asyncio.to_thread(original.is_file):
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

    @router.get("/optimized/cover/{book_id}")
    async def optimized_cover(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        width: int = Query(default=800, ge=50, le=4096),
    ) -> Response:
        return await _cover(
            request, session, settings, keys, limiter, book_id, width, optimized=True
        )

    @router.get("/optimized/thumbnail/{book_id}")
    async def optimized_thumbnail(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        return await _cover(
            request,
            session,
            settings,
            keys,
            limiter,
            book_id,
            plugin.config.thumbnail_width,
            optimized=True,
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

    @router.get("/optimized/download/{book_id}")
    async def optimized_download(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        require_optimized()
        authenticated = await authenticate(request, session, settings, keys, limiter)
        if isinstance(authenticated, Response):
            return authenticated
        book = await find_book(session, authenticated, book_id)
        if book is None:
            raise NotFoundError("Book not found", code="book_not_found")
        source = next(
            (
                Path(item.path)
                for item in book.files
                if item.missing_since is None and item.container == "epub"
            ),
            None,
        )
        if source is None or not await asyncio.to_thread(source.is_file):
            raise NotFoundError("Optimized EPUB not found", code="optimized_epub_not_found")
        cache_dir = settings.data_dir / "cache" / "opds-optimized"
        result = await asyncio.to_thread(
            optimize_epub,
            book.id,
            source,
            cache_dir,
            plugin.config.optimized_max_image_size,
            plugin.config.optimized_image_quality,
        )
        if result is None:
            raise NotFoundError("Optimized EPUB not found", code="optimized_epub_not_found")
        return FileResponse(
            result.path,
            media_type=EPUB_MEDIA_TYPE,
            filename=f"{book.title}.epub",
            headers={"Cache-Control": "private, max-age=604800"},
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
        *,
        optimized: bool = False,
    ) -> Response:
        if optimized:
            require_optimized()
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

    @router.get("/optimized/stream/{book_id}")
    async def optimized_stream_page(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        page: int = Query(default=0, ge=0),
        width: int | None = Query(default=None, ge=50, le=4096),
    ) -> Response:
        return await stream_page(
            request,
            session,
            settings,
            keys,
            limiter,
            book_id,
            page,
            width,
            optimized=True,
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
        *,
        optimized: bool = False,
    ) -> Response:
        if optimized:
            require_optimized()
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

    @router.get("/optimized/progression/{book_id}")
    async def optimized_get_progression(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        return await get_progression(
            request, session, settings, keys, limiter, book_id, optimized=True
        )

    @router.put("/progression/{book_id}")
    async def put_progression(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
        *,
        optimized: bool = False,
    ) -> Response:
        if optimized:
            require_optimized()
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

        from sqlalchemy.exc import IntegrityError

        modified: datetime = values["modified"]  # type: ignore[assignment]
        created = False
        existing: BookProgress | None = None
        for attempt in range(2):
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
                new_locator = values["locator"]
                if new_locator:
                    existing.locator = new_locator  # type: ignore[assignment]
                elif values["percentage"] != existing.percentage:
                    existing.locator = ""
                existing.percentage = values["percentage"]  # type: ignore[assignment]
                existing.device_name = values["device_name"] or existing.device_name  # type: ignore[assignment]
                existing.completed = bool(values["completed"])
                existing.updated_at = modified

            state = await session.get(UserItemState, (user.id, book_id))
            completed = bool(values["completed"])
            if state is None:
                session.add(
                    UserItemState(
                        user_id=user.id,
                        item_id=book_id,
                        played=completed,
                        last_played_at=datetime.now(UTC),
                    )
                )
            else:
                if completed:
                    state.played = True
                state.last_played_at = datetime.now(UTC)

            try:
                await session.commit()
                break
            except IntegrityError:
                await session.rollback()
                if attempt == 1:
                    raise
        assert existing is not None
        return progression_response(existing, user, status=201 if created else 200)

    @router.put("/optimized/progression/{book_id}")
    async def optimized_put_progression(
        request: Request,
        session: SessionDep,
        settings: SettingsDep,
        keys: KeysDep,
        limiter: LoginLimiterDep,
        book_id: str,
    ) -> Response:
        return await put_progression(
            request, session, settings, keys, limiter, book_id, optimized=True
        )

    return router
