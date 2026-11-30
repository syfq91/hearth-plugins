"""Unit tests for the optimized EPUB feed and repacking helpers."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from hearth_opds.config import OpdsConfig
from hearth_opds.constants import (
    ATOM_NS,
    OPTIMIZED_DOWNLOAD_PATH,
    OPTIMIZED_LINK_TITLE,
)
from hearth_opds.epub import optimize_epub
from hearth_opds.feed import books_feed, root_feed, serialize


def _jpeg(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, format="JPEG")
    return buffer.getvalue()


def _epub(
    *,
    image_size: tuple[int, int] = (400, 200),
    fixed_layout: bool = False,
    encrypted: bool = False,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        container = (
            "<container><rootfiles>"
            "<rootfile full-path='OEBPS/content.opf'/>"
            "</rootfiles></container>"
        )
        archive.writestr("META-INF/container.xml", container)
        opf = "<package><metadata/></package>"
        if fixed_layout:
            opf = (
                '<package><metadata><meta property="rendition:layout">'
                "pre-paginated</meta></metadata></package>"
            )
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/page.jpg", _jpeg(*image_size))
        archive.writestr("OEBPS/notes.txt", "hello")
        if encrypted:
            archive.writestr("META-INF/encryption.xml", "<encryption/>")
    return buffer.getvalue()


def _write_epub(path: Path, **kwargs: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_epub(**kwargs))  # type: ignore[arg-type]


def _cache_files(cache: Path) -> list[Path]:
    return sorted(cache.glob("*.epub"))


def test_optimize_downscales_oversized_images_and_keeps_structure(tmp_path: Path) -> None:
    source = tmp_path / "book.epub"
    _write_epub(source)
    cache = tmp_path / "cache"

    result = optimize_epub("book-1", source, cache, 80, 82)

    assert result is not None
    assert result.optimized is True
    assert result.path.parent == cache
    with zipfile.ZipFile(result.path) as archive:
        infos = archive.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert [info.filename for info in infos] == [
            "mimetype",
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/page.jpg",
            "OEBPS/notes.txt",
        ]
        assert archive.read("OEBPS/notes.txt") == b"hello"
        with Image.open(io.BytesIO(archive.read("OEBPS/page.jpg"))) as image:
            assert max(image.size) <= 80

    assert source.read_bytes() == _epub()
    cached = optimize_epub("book-1", source, cache, 80, 82)
    assert cached is not None
    assert cached.path == result.path
    assert cached.optimized is False
    assert len(_cache_files(cache)) == 1


def test_optimize_serves_original_when_no_image_is_oversized(tmp_path: Path) -> None:
    source = tmp_path / "book.epub"
    _write_epub(source, image_size=(40, 20))
    result = optimize_epub("book-1", source, tmp_path / "cache", 80, 82)

    assert result is not None
    assert result.path == source
    assert result.optimized is False
    assert not list(_cache_files(tmp_path / "cache"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fixed_layout": True},
        {"encrypted": True},
    ],
)
def test_optimize_serves_original_for_protected_or_fixed_layout_epubs(
    tmp_path: Path, kwargs: dict[str, object]
) -> None:
    source = tmp_path / "book.epub"
    _write_epub(source, **kwargs)
    result = optimize_epub("book-1", source, tmp_path / "cache", 80, 82)

    assert result is not None
    assert result.path == source
    assert result.optimized is False


def test_optimize_rejects_non_epub(tmp_path: Path) -> None:
    source = tmp_path / "book.txt"
    source.write_text("not an epub")
    assert optimize_epub("book-1", source, tmp_path / "cache", 80, 82) is None


def test_cache_key_includes_optimizer_settings(tmp_path: Path) -> None:
    source = tmp_path / "book.epub"
    _write_epub(source)
    cache = tmp_path / "cache"

    first = optimize_epub("book-1", source, cache, 80, 82)
    second = optimize_epub("book-1", source, cache, 40, 82)

    assert first is not None and second is not None
    assert first.path != second.path
    assert len(_cache_files(cache)) == 2


def test_root_feed_optimized_links_stay_under_prefix() -> None:
    xml = serialize(root_feed("https://hearth.example", optimized=True))
    root = ET.fromstring(xml)
    assert root.findtext(f"{{{ATOM_NS}}}title") == "Hearth Optimized EPUB Catalog"
    links = [node.attrib["href"] for node in root.findall(f"{{{ATOM_NS}}}link")]
    assert all(
        href.startswith("https://hearth.example/opds/optimized") for href in links
    )
    entries = root.findall(f"{{{ATOM_NS}}}entry")
    assert {entry.findtext(f"{{{ATOM_NS}}}title") for entry in entries} >= {
        "All Books",
        "Folders",
        "Genres",
    }
    assert all(
        entry.find(f"{{{ATOM_NS}}}link").attrib["href"].startswith(
            "https://hearth.example/opds/optimized/"
        )
        for entry in entries
    )


def _item(container: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="book-1",
        title="A Book",
        updated_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
        overview=None,
        year=None,
        sort_title="A Book",
        book=None,
        images=[],
        files=[SimpleNamespace(container=container, missing_since=None)],
    )


def test_books_feed_swaps_only_epub_acquisition_link() -> None:
    config = OpdsConfig(enable_optimized_epub=True)
    feed = books_feed(
        "https://hearth.example",
        "https://hearth.example/opds/optimized/books",
        "Optimized",
        [_item("epub"), _item("cbz")],
        {},
        {},
        2,
        1,
        50,
        config,
        optimized=True,
    )
    parsed = ET.fromstring(serialize(feed))
    entries = parsed.findall(f"{{{ATOM_NS}}}entry")
    epub_links = {
        link.attrib.get("href", ""): link.attrib
        for link in entries[0].findall(f"{{{ATOM_NS}}}link")
    }
    optimized_href = f"https://hearth.example{OPTIMIZED_DOWNLOAD_PATH}book-1"
    assert optimized_href in epub_links
    assert epub_links[optimized_href]["type"] == "application/epub+zip"
    assert epub_links[optimized_href]["title"] == OPTIMIZED_LINK_TITLE
    assert not any("/opds/download/" in href for href in epub_links)

    comic_links = [
        link.attrib.get("href", "")
        for link in entries[1].findall(f"{{{ATOM_NS}}}link")
    ]
    assert any("/opds/download/book-1?format=cbz" in href for href in comic_links)
    assert not any("/opds/optimized/download/" in href for href in comic_links)
