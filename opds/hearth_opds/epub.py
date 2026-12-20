"""On-demand EPUB repacking with oversized raster images downscaled."""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from hearth_opds.constants import OPTIMIZED_CACHE_VERSION

logger = logging.getLogger("hearth.plugins.opds.epub")

MAX_ENTRY_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
MAX_IMAGE_PIXELS = 40_000_000
MAX_CACHE_ENTRIES = 256
MIMETYPE_ENTRY = "mimetype"
MIMETYPE_CONTENT = b"application/epub+zip"
ENCRYPTION_ENTRY = "META-INF/encryption.xml"

_IMAGE_FORMATS = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".gif": "GIF",
    ".webp": "WEBP",
    ".bmp": "BMP",
}
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class OptimizedEpubResult:
    """Path to serve and whether it is a newly repacked copy."""

    path: Path
    optimized: bool


def cache_key(
    book_id: str, source: Path, max_dimension: int, quality: int, stat: os.stat_result
) -> str:
    """Derive a stable cache key from source identity and optimizer settings."""
    raw = (
        f"{book_id}:{stat.st_size}:{stat.st_mtime_ns}:"
        f"{max_dimension}:{quality}:{OPTIMIZED_CACHE_VERSION}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def optimize_epub(
    book_id: str,
    source: Path,
    cache_dir: Path,
    max_dimension: int,
    quality: int,
) -> OptimizedEpubResult | None:
    """Return a cached or freshly repacked EPUB, or ``None`` when unsupported."""
    if source.suffix.lower() != ".epub":
        return None
    try:
        stat = source.stat()
    except OSError:
        return None

    key = cache_key(book_id, source, max_dimension, quality, stat)
    cached = cache_dir / f"{key}.epub"
    if _valid_cache(cached):
        with contextlib.suppress(OSError):
            os.utime(cached, None)
        return OptimizedEpubResult(cached, False)

    gate = _lock_for(key)
    with gate:
        try:
            if _valid_cache(cached):
                with contextlib.suppress(OSError):
                    os.utime(cached, None)
                return OptimizedEpubResult(cached, False)
            repacked = _repack(source, cached, max_dimension, quality)
            return repacked if repacked is not None else OptimizedEpubResult(source, False)
        finally:
            with _LOCKS_GUARD:
                if _LOCKS.get(key) is gate:
                    del _LOCKS[key]


def _lock_for(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _valid_cache(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        return path.stat().st_size > 0
    except OSError:
        return False


def _repack(
    source: Path, destination: Path, max_dimension: int, quality: int
) -> OptimizedEpubResult | None:
    cache_dir = destination.parent
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=cache_dir, suffix=".epub.tmp", delete=False
        ) as handle:
            temporary = Path(handle.name)
    except OSError:
        return None

    try:
        downscaled = _write_repacked(source, temporary, max_dimension, quality)
        if not downscaled or not _valid_cache(temporary):
            return None
        _evict_if_needed(cache_dir)
        temporary.replace(destination)
        return OptimizedEpubResult(destination, True)
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError):
        logger.debug("Could not repack EPUB %s", source, exc_info=True)
        return None
    finally:
        temporary.unlink(missing_ok=True)


def _write_repacked(
    source: Path, temporary: Path, max_dimension: int, quality: int
) -> bool:
    """Write a repacked EPUB to ``temporary``; return whether images changed."""
    with zipfile.ZipFile(source, "r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            return False
        mimetype = next((info for info in infos if info.filename == MIMETYPE_ENTRY), None)
        if mimetype is None:
            return False
        mimetype_data = _read_limited(archive, mimetype, 4096)
        if mimetype_data is None or mimetype_data.strip(b"\0\r\n ") != MIMETYPE_CONTENT:
            return False
        if any(
            info.filename.replace("\\", "/").upper() == ENCRYPTION_ENTRY.upper()
            for info in infos
        ):
            return False

        downscaled = False
        total = 0
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as output:
            _write_entry(output, MIMETYPE_ENTRY, mimetype_data, mimetype, stored=True)

            for info in infos:
                if info is mimetype:
                    continue
                name = info.filename
                if not name or info.flag_bits & 0x1:
                    return False
                data = _read_limited(archive, info, MAX_ENTRY_BYTES)
                if data is None:
                    return False
                if name.lower().endswith(".opf") and b"pre-paginated" in data.lower():
                    return False
                image_format = _IMAGE_FORMATS.get(Path(name).suffix.lower())
                if image_format:
                    data, changed = _downscale(data, image_format, max_dimension, quality)
                    downscaled = downscaled or changed
                total += len(data)
                if total > MAX_OUTPUT_BYTES:
                    return False
                _write_entry(output, name, data, info)
    return downscaled


def _read_limited(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int
) -> bytes | None:
    if info.file_size > limit:
        return None
    chunks: list[bytes] = []
    total = 0
    try:
        with archive.open(info, "r") as stream:
            while True:
                chunk = stream.read(min(65536, limit + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    return None
                chunks.append(chunk)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
        return None
    return b"".join(chunks)


def _write_entry(
    output: zipfile.ZipFile,
    name: str,
    data: bytes,
    original: zipfile.ZipInfo,
    *,
    stored: bool = False,
) -> None:
    info = zipfile.ZipInfo(name, date_time=original.date_time)
    info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    info.external_attr = original.external_attr
    info.internal_attr = original.internal_attr
    info.create_system = original.create_system
    output.writestr(info, data)


def _downscale(
    data: bytes, image_format: str, max_dimension: int, quality: int
) -> tuple[bytes, bool]:
    try:
        with Image.open(io.BytesIO(data)) as source:
            width, height = source.size
            if width * height > MAX_IMAGE_PIXELS:
                return data, False
            if getattr(source, "n_frames", 1) != 1 or max(width, height) <= max_dimension:
                return data, False
            source.draft(source.mode, (max_dimension, max_dimension))
            image = source.copy()
            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            if image_format == "JPEG" and image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            buffer = io.BytesIO()
            options: dict[str, object] = {"format": image_format}
            if image_format in ("JPEG", "WEBP"):
                options["quality"] = quality
            image.save(buffer, **options)
            return buffer.getvalue(), True
    except Exception:
        logger.debug("Could not downscale an EPUB image", exc_info=True)
        return data, False


def _evict_if_needed(cache_dir: Path) -> None:
    entries: list[tuple[float, Path]] = []
    try:
        candidates = list(cache_dir.glob("*.epub"))
    except OSError:
        return
    for path in candidates:
        try:
            if path.is_file():
                entries.append((path.stat().st_mtime, path))
        except OSError:
            continue
    if len(entries) < MAX_CACHE_ENTRIES:
        return
    entries.sort(key=lambda item: item[0])
    count = max(len(entries) - MAX_CACHE_ENTRIES + 1, MAX_CACHE_ENTRIES // 4)
    for _, path in entries[:count]:
        with contextlib.suppress(OSError):
            path.unlink()
