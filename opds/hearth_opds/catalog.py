"""Read-only catalog queries shared by the OPDS feed endpoints."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.books import _primary_image_id, _restrict_to_accessible_libraries
from app.db.models import (
    Author,
    Book,
    BookProgress,
    BookSeries,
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
) -> Any:
    query = _restrict_to_accessible_libraries(query, user)
    if library_id:
        query = query.where(MediaItem.library_id == library_id)
    if author_id:
        query = query.where(Book.author_id == author_id)
    if series_id:
        query = query.where(Book.series_id == series_id)
    if letter:
        query = query.where(func.upper(MediaItem.sort_title).startswith(letter.upper()))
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
    return query


def _count_query(user: User, **filters: Any) -> Any:
    query = (
        select(func.count(MediaItem.id))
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
) -> tuple[list[MediaItem], int]:
    """Return one page of visible books plus the total matching count."""
    filters: dict[str, Any] = dict(
        letter=letter,
        library_id=library_id,
        author_id=author_id,
        series_id=series_id,
        term=query,
        favorite=favorite,
    )
    total = (await session.scalar(_count_query(user, **filters))) or 0
    statement = _order(_apply_filters(_base_query(user), user, **filters), sort)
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
