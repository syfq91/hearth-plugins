"""Page counting and page extraction for the OPDS-PSE stream endpoint."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import threading
import zipfile
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BookProgress, MediaFile, MediaItem
from app.services.media.books import extract_comic_page, natural_sort_key

logger = logging.getLogger("hearth.plugins.opds.pages")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
STREAMABLE_CONTAINERS = ("cbz", "zip", "cbr", "pdf")
_COUNT_CACHE: OrderedDict[tuple[str, int, int], int] = OrderedDict()
_COUNT_CACHE_LOCK = threading.Lock()
_COUNT_CACHE_LIMIT = 512


def item_file(item: MediaItem) -> MediaFile | None:
    """Return a loaded book's streamable file, preferring the natural order."""
    files = [
        media_file
        for media_file in item.files
        if media_file.container in STREAMABLE_CONTAINERS and media_file.missing_since is None
    ]
    for container in STREAMABLE_CONTAINERS:
        for media_file in files:
            if media_file.container == container:
                return media_file
    return files[0] if files else None


async def comic_file(session: AsyncSession, item: MediaItem) -> MediaFile | None:
    """Return the first streamable file of a book, loading files when needed."""
    if not item.files:
        item.files = list(
            await session.scalars(
                select(MediaFile).where(
                    MediaFile.item_id == item.id,
                    MediaFile.container.in_(STREAMABLE_CONTAINERS),
                    MediaFile.missing_since.is_(None),
                )
            )
        )
    return item_file(item)


def count_pages(path: Path) -> int:
    """Count image pages in a comic archive or PDF, matching core extraction order."""
    try:
        stat = path.stat()
    except OSError:
        return 0
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _COUNT_CACHE_LOCK:
        if key in _COUNT_CACHE:
            _COUNT_CACHE.move_to_end(key)
            return _COUNT_CACHE[key]
    count, ok = _count_uncached(path)
    if ok:
        with _COUNT_CACHE_LOCK:
            _COUNT_CACHE[key] = count
            if len(_COUNT_CACHE) > _COUNT_CACHE_LIMIT:
                _COUNT_CACHE.popitem(last=False)
    return count


def _count_uncached(path: Path) -> tuple[int, bool]:
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            import pypdf

            with path.open("rb") as fh:
                return len(pypdf.PdfReader(fh).pages), True
        if suffix == ".cbr":
            import rarfile

            with rarfile.RarFile(path, "r") as archive:
                return len(_image_names(archive.namelist())), True
        if suffix in (".cbz", ".zip") or zipfile.is_zipfile(path):
            with zipfile.ZipFile(path, "r", metadata_encoding="utf-8") as archive:
                return len(_image_names(archive.namelist())), True
    except Exception as exc:
        logger.debug("Could not count pages for %s: %s", path, exc)
        return 0, False
    return 0, True


def _image_names(names: list[str]) -> list[str]:
    images = [
        name
        for name in names
        if name.startswith("__MACOSX/") is False
        and not os.path.basename(name).startswith(".")
        and os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS
    ]
    images.sort(key=natural_sort_key)
    return images


async def extract_jpeg(path: Path, zero_based_page: int, max_width: int | None) -> bytes:
    """Extract one PSE page and return JPEG bytes, optionally width-limited."""
    data, mime = await asyncio.to_thread(extract_comic_page, path, zero_based_page + 1)
    if max_width is None and mime == "image/jpeg":
        return data
    return await asyncio.to_thread(_to_jpeg, data, max_width)


def _to_jpeg(raw: bytes, max_width: int | None) -> bytes:
    with Image.open(io.BytesIO(raw)) as image:
        output: Image.Image = image
        if max_width is not None and image.width > max_width:
            ratio = max_width / image.width
            height = max(1, round(image.height * ratio))
            output = image.resize((max_width, height), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        output.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=True)
        return buffer.getvalue()


def last_read(
    progress: BookProgress | None, page_count: int
) -> tuple[int | None, datetime | None]:
    """Derive PSE lastRead/lastReadDate from Hearth's stored reading progress."""
    if progress is None or page_count < 1:
        return None, None
    locator = (progress.locator or "").strip()
    page: int | None = None
    if locator.startswith("#page="):
        try:
            page = int(locator.split("=", 1)[1])
        except ValueError:
            page = None
    if page is None and progress.percentage > 0:
        page = max(1, round(progress.percentage / 100 * page_count))
    if page is None:
        return None, None
    return min(max(1, page), page_count), progress.updated_at
