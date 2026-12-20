"""Read-only catalog queries shared by the OPDS feed endpoints."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.books import _primary_image_id
from app.core.deps import (
    restrict_to_accessible_libraries as _restrict_to_accessible_libraries,
)
from app.core.deps import user_can_access_library
from app.db.models import (
    Author,
    Book,
    BookProgress,
    BookSeries,
    Genre,
    ItemGenre,
    Library,
    LibraryPath,
    MediaFile,
    MediaItem,
    User,
    UserItemState,
)
from app.services.media.availability import is_visible


def _base_query(user: User) -> Any:
    return (
        select(MediaItem)
        .where(is_visible())
        .join(Book, Book.item_id == MediaItem.id)
        .options(
            selectinload(MediaItem.book).selectinload(Book.author),
            selectinload(MediaItem.book).selectinload(Book.series),
            selectinload(MediaItem.files),
            selectinload(MediaItem.images),
        )
        .where(MediaItem.type == "book")
    )


def _apply_filters(
    query: Any,
    user: User,
    *,
    letter: str | None = None,
    library_id: str | None = None,
    author_id: str | None = None,
    series_id: str | None = None,
    term: str | None = None,
    favorite: bool = False,
    genre_id: str | None = None,
    folder_prefix: str | None = None,
) -> Any:
    query = _restrict_to_accessible_libraries(query, user)
    if library_id:
        query = query.where(MediaItem.library_id == library_id)
    if author_id:
        query = query.where(Book.author_id == author_id)
    if series_id:
        query = query.where(Book.series_id == series_id)
    if letter:
        query = query.where(
            func.upper(MediaItem.sort_title).startswith(letter.upper(), autoescape=True)
        )
    if term:
        pattern = f"%{term}%"
        query = query.outerjoin(Author, Book.author_id == Author.id).outerjoin(
            BookSeries, Book.series_id == BookSeries.id
        )
        query = query.where(
            or_(
                MediaItem.title.ilike(pattern),
                Author.name.ilike(pattern),
                Book.isbn.ilike(pattern),
                BookSeries.name.ilike(pattern),
            )
        )
    if favorite:
        query = query.join(
            UserItemState,
            (UserItemState.item_id == MediaItem.id)
            & (UserItemState.user_id == user.id)
            & (UserItemState.favorite.is_(True)),
        )
    if genre_id:
        query = query.join(ItemGenre, ItemGenre.item_id == MediaItem.id).where(
            ItemGenre.genre_id == genre_id
        )
    if folder_prefix:
        query = query.join(MediaFile, MediaFile.item_id == MediaItem.id).where(
            MediaFile.path.startswith(folder_prefix, autoescape=True),
            MediaFile.missing_since.is_(None),
        )
    return query


def _count_query(user: User, **filters: Any) -> Any:
    query = (
        select(func.count(MediaItem.id.distinct()))
        .where(is_visible())
        .join(Book, Book.item_id == MediaItem.id)
        .where(MediaItem.type == "book")
    )
    return _apply_filters(query, user, **filters)


def _order(query: Any, sort: str) -> Any:
    if sort == "-title":
        return query.order_by(MediaItem.sort_title.desc().nullslast())
    if sort == "author":
        return query.outerjoin(Author, Book.author_id == Author.id).order_by(
            Author.sort_name.asc().nullslast(), MediaItem.sort_title.asc()
        )
    if sort == "-author":
        return query.outerjoin(Author, Book.author_id == Author.id).order_by(
            Author.sort_name.desc().nullslast(), MediaItem.sort_title.asc()
        )
    if sort == "-added":
        return query.order_by(MediaItem.added_at.desc())
    if sort == "added":
        return query.order_by(MediaItem.added_at.asc())
    return query.order_by(MediaItem.sort_title.asc())


async def find_book(session: AsyncSession, user: User, book_id: str) -> MediaItem | None:
    """Return a visible book the user may access, or None."""
    query = _restrict_to_accessible_libraries(_base_query(user), user).where(
        MediaItem.id == book_id
    )
    return await session.scalar(query)


async def list_books(
    session: AsyncSession,
    user: User,
    *,
    page: int,
    page_size: int,
    sort: str = "title",
    letter: str | None = None,
    library_id: str | None = None,
    author_id: str | None = None,
    series_id: str | None = None,
    query: str | None = None,
    favorite: bool = False,
    genre_id: str | None = None,
    folder_prefix: str | None = None,
) -> tuple[list[MediaItem], int]:
    """Return one page of visible books plus the total matching count."""
    filters: dict[str, Any] = dict(
        letter=letter,
        library_id=library_id,
        author_id=author_id,
        series_id=series_id,
        term=query,
        favorite=favorite,
        genre_id=genre_id,
        folder_prefix=folder_prefix,
    )
    total = (await session.scalar(_count_query(user, **filters))) or 0
    statement = _order(_apply_filters(_base_query(user), user, **filters), sort)
    if genre_id or folder_prefix:
        statement = statement.distinct()
    statement = statement.offset(max(0, page - 1) * page_size).limit(page_size)
    items = list(await session.scalars(statement))
    return items, total


async def progress_map(
    session: AsyncSession, user: User, book_ids: list[str]
) -> dict[str, BookProgress]:
    """Load the user's reading progress for the given books."""
    if not book_ids:
        return {}
    rows = await session.scalars(
        select(BookProgress).where(
            BookProgress.user_id == user.id,
            BookProgress.book_id.in_(book_ids),
        )
    )
    return {row.book_id: row for row in rows}


def cover_image_id(item: MediaItem) -> str | None:
    """Return the primary cover image id for a book."""
    return _primary_image_id(item)


def formats(item: MediaItem) -> list[str]:
    """Return sorted, active container names for a book."""
    return sorted(
        {
            media_file.container
            for media_file in item.files
            if media_file.container and media_file.missing_since is None
        }
    )


@dataclass(frozen=True)
class FolderInfo:
    """A library root or directory reachable through folder navigation."""

    id: str
    name: str
    library_id: str
    root_index: int
    relative: str
    prefix: str
    parent_id: str | None


def _encode_folder(library_id: str, root_index: int, relative: str) -> str:
    raw = f"{library_id}:{root_index}:{relative}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_folder(folder_id: str) -> tuple[str, int, str] | None:
    try:
        padding = "=" * (-len(folder_id) % 4)
        raw = base64.urlsafe_b64decode(folder_id + padding).decode("utf-8")
        library_id, index, relative = raw.split(":", 2)
        if not library_id or not index.isdigit():
            return None
        if relative.startswith("/") or "\x00" in relative:
            return None
        if relative and any(part in ("", ".", "..") for part in relative.split("/")):
            return None
        return library_id, int(index), relative
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


async def list_genres(session: AsyncSession, user: User) -> list[Genre]:
    """Return genres assigned to books visible to ``user``."""
    query = (
        select(Genre)
        .join(ItemGenre, ItemGenre.genre_id == Genre.id)
        .join(MediaItem, MediaItem.id == ItemGenre.item_id)
        .join(Book, Book.item_id == MediaItem.id)
        .where(MediaItem.type == "book", is_visible())
        .distinct()
        .order_by(Genre.name.asc())
    )
    query = _restrict_to_accessible_libraries(query, user)
    return list(await session.scalars(query))


async def find_genre(session: AsyncSession, user: User, genre_id: str) -> Genre | None:
    """Return a genre with at least one book visible to ``user``."""
    query = (
        select(Genre)
        .join(ItemGenre, ItemGenre.genre_id == Genre.id)
        .join(MediaItem, MediaItem.id == ItemGenre.item_id)
        .join(Book, Book.item_id == MediaItem.id)
        .where(
            Genre.id == genre_id,
            MediaItem.type == "book",
            is_visible(),
        )
        .distinct()
    )
    query = _restrict_to_accessible_libraries(query, user)
    return await session.scalar(query)


async def list_root_folders(session: AsyncSession, user: User) -> list[FolderInfo]:
    """Return book library roots the user may browse."""
    rows = (
        await session.execute(
            select(LibraryPath, Library)
            .join(Library, Library.id == LibraryPath.library_id)
            .where(Library.type == "book")
            .order_by(Library.name.asc(), LibraryPath.path.asc())
        )
    ).all()
    indexes: dict[str, int] = {}
    access_cache: dict[str, bool] = {}
    folders: list[FolderInfo] = []
    for root, library in rows:
        index = indexes.get(root.library_id, 0)
        indexes[root.library_id] = index + 1
        allowed = access_cache.get(root.library_id)
        if allowed is None:
            allowed = await user_can_access_library(session, user, root.library_id)
            access_cache[root.library_id] = allowed
        if not allowed:
            continue
        label = Path(root.path).name or root.path
        name = label if index == 0 else f"{library.name} - {label}"
        path = Path(root.path)
        folders.append(
            FolderInfo(
                id=_encode_folder(root.library_id, index, ""),
                name=name,
                library_id=root.library_id,
                root_index=index,
                relative="",
                prefix=f"{path}{path_sep(path)}",
                parent_id=None,
            )
        )
    return folders


def path_sep(path: Path) -> str:
    """Return the separator needed after a directory path."""
    return "" if str(path).endswith("/") else "/"


async def find_folder(session: AsyncSession, user: User, folder_id: str) -> FolderInfo | None:
    """Resolve and authorize a folder id from the catalog."""
    decoded = _decode_folder(folder_id)
    if decoded is None:
        return None
    library_id, root_index, relative = decoded
    library = await session.get(Library, library_id)
    if library is None or library.type != "book":
        return None
    if not await user_can_access_library(session, user, library_id):
        return None
    roots = list(
        await session.scalars(
            select(LibraryPath)
            .where(LibraryPath.library_id == library_id)
            .order_by(LibraryPath.path.asc())
        )
    )
    if root_index >= len(roots):
        return None
    path = Path(roots[root_index].path) / relative if relative else Path(roots[root_index].path)
    if relative:
        parent = relative.rsplit("/", 1)[0] if "/" in relative else ""
        parent_id = _encode_folder(library_id, root_index, parent)
    else:
        parent_id = None
    label = path.name or str(path)
    return FolderInfo(
        id=folder_id,
        name=label,
        library_id=library_id,
        root_index=root_index,
        relative=relative,
        prefix=f"{path}{path_sep(path)}",
        parent_id=parent_id,
    )


def folder_child_id(folder: FolderInfo, name: str) -> str:
    """Return the folder id for a child directory of ``folder``."""
    relative = f"{folder.relative}/{name}" if folder.relative else name
    return _encode_folder(folder.library_id, folder.root_index, relative)


async def folder_child_names(session: AsyncSession, folder: FolderInfo) -> list[str]:
    """Return immediate child directory names under a folder."""
    paths = await session.scalars(
        select(MediaFile.path)
        .join(MediaItem, MediaItem.id == MediaFile.item_id)
        .join(Book, Book.item_id == MediaItem.id)
        .where(
            MediaItem.library_id == folder.library_id,
            MediaItem.type == "book",
            MediaFile.missing_since.is_(None),
            MediaFile.path.startswith(folder.prefix, autoescape=True),
            is_visible(),
        )
        .distinct()
    )
    children: set[str] = set()
    for value in paths:
        remainder = value[len(folder.prefix) :]
        if "/" in remainder:
            children.add(remainder.split("/", 1)[0])
    return sorted(children)
