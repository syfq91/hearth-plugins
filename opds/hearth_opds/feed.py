"""OPDS 1.2 Atom feed generation, including PSE and progression links."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi.responses import Response

from app.db.models import BookProgress, MediaItem
from hearth_opds.catalog import cover_image_id, formats
from hearth_opds.config import OpdsConfig
from hearth_opds.constants import (
    ATOM_FEED_MEDIA_TYPE,
    ATOM_NAV_MEDIA_TYPE,
    ATOM_NS,
    DCTERMS_NS,
    OPDS_NS,
    OPENSEARCH_MEDIA_TYPE,
    OPENSEARCH_NS,
    PROGRESSION_MEDIA_TYPE,
    PROGRESSION_REL,
    PSE_NS,
    PSE_REL,
)
from hearth_opds.pages import last_read

FORMAT_MEDIA_TYPES = {
    "epub": "application/epub+zip",
    "pdf": "application/pdf",
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
    "azw3": "application/vnd.amazon.ebook",
    "mobi": "application/x-mobipocket-ebook",
}


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _feed(
    title: str, base_url: str, self_href: str, *, navigation: bool
) -> ET.Element:
    root = ET.Element("feed")
    ET.SubElement(root, "title").text = title
    ET.SubElement(root, "id").text = self_href
    ET.SubElement(root, "updated").text = _iso(datetime.now(UTC))
    author = ET.SubElement(root, "author")
    ET.SubElement(author, "name").text = "Hearth"
    ET.SubElement(
        root,
        "link",
        {
            "rel": "self",
            "href": self_href,
            "type": ATOM_NAV_MEDIA_TYPE if navigation else ATOM_FEED_MEDIA_TYPE,
        },
    )
    ET.SubElement(root, "link", {"rel": "start", "href": f"{base_url}/opds"})
    ET.SubElement(
        root,
        "link",
        {
            "rel": "search",
            "title": "Search books",
            "type": OPENSEARCH_MEDIA_TYPE,
            "href": f"{base_url}/opds/osd",
        },
    )
    return root


def _with_page(href: str, page: int) -> str:
    parts = urlsplit(href)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["page"] = str(page)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _nav_entry(title: str, href: str) -> ET.Element:
    entry = ET.Element("entry")
    ET.SubElement(entry, "title").text = title
    ET.SubElement(entry, "id").text = href
    ET.SubElement(entry, "updated").text = _iso(datetime.now(UTC))
    ET.SubElement(
        entry,
        "link",
        {"rel": "subsection", "href": href, "type": ATOM_NAV_MEDIA_TYPE},
    )
    return entry


def _book_entry(
    item: MediaItem,
    base_url: str,
    config: OpdsConfig,
    progress: BookProgress | None,
    page_count: int,
) -> ET.Element:
    entry = ET.Element("entry")
    ET.SubElement(entry, "title").text = item.title
    ET.SubElement(entry, "id").text = f"urn:hearth:book:{item.id}"
    ET.SubElement(entry, "updated").text = _iso(item.updated_at or item.created_at)
    if item.book and item.book.author:
        author = ET.SubElement(entry, "author")
        ET.SubElement(author, "name").text = item.book.author.name
    if item.overview:
        ET.SubElement(entry, "summary").text = item.overview
    if item.year:
        ET.SubElement(entry, "dcterms:issued").text = str(item.year)
    if item.book and item.book.language:
        ET.SubElement(entry, "dcterms:language").text = item.book.language
    if item.book and item.book.isbn:
        ET.SubElement(entry, "dcterms:identifier").text = item.book.isbn
    ET.SubElement(entry, "category", {"term": "book", "label": "Book"})

    cover_id = cover_image_id(item)
    if cover_id:
        ET.SubElement(
            entry,
            "link",
            {
                "rel": "http://opds-spec.org/image",
                "type": "image/jpeg",
                "href": f"{base_url}/opds/cover/{item.id}?width=800",
            },
        )
        ET.SubElement(
            entry,
            "link",
            {
                "rel": "http://opds-spec.org/image/thumbnail",
                "type": "image/jpeg",
                "href": f"{base_url}/opds/thumbnail/{item.id}",
            },
        )

    for container in formats(item):
        ET.SubElement(
            entry,
            "link",
            {
                "rel": "http://opds-spec.org/acquisition",
                "type": FORMAT_MEDIA_TYPES.get(container, "application/octet-stream"),
                "href": f"{base_url}/opds/download/{item.id}?format={container}",
            },
        )

    if config.enable_page_streaming and page_count > 0:
        attributes = {
            "rel": PSE_REL,
            "type": "image/jpeg",
            "href": (
                f"{base_url}/opds/stream/{item.id}"
                "?page={pageNumber}&width={maxWidth}"
            ),
            "pse:count": str(page_count),
        }
        last_page, last_date = last_read(progress, page_count)
        if last_page is not None:
            attributes["pse:lastRead"] = str(last_page)
        if last_date is not None:
            attributes["pse:lastReadDate"] = _iso(last_date)
        ET.SubElement(entry, "link", attributes)

    if config.enable_progression:
        ET.SubElement(
            entry,
            "link",
            {
                "rel": PROGRESSION_REL,
                "type": PROGRESSION_MEDIA_TYPE,
                "href": f"{base_url}/opds/progression/{item.id}",
            },
        )
    return entry


def serialize(root: ET.Element) -> str:
    """Serialize a feed with the namespace declarations PSE clients expect."""
    body = ET.tostring(root, encoding="unicode")
    declaration = (
        f'<feed xmlns="{ATOM_NS}" xmlns:opds="{OPDS_NS}" '
        f'xmlns:dcterms="{DCTERMS_NS}" xmlns:pse="{PSE_NS}" '
        f'xmlns:os="{OPENSEARCH_NS}" xml:lang="en">'
    )
    body = body.replace("<feed>", declaration, 1)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body


def xml_response(root: ET.Element, media_type: str) -> Response:
    return Response(content=serialize(root), media_type=f"{media_type}; charset=utf-8")


def root_feed(base_url: str) -> ET.Element:
    """Build the navigation feed Hearth exposes at /opds."""
    feed = _feed("Hearth OPDS Catalog", base_url, f"{base_url}/opds", navigation=True)
    for title, path in (
        ("All Books", "/opds/books"),
        ("Recently Added", "/opds/books?sort=-added"),
        ("Favorites", "/opds/books?favorite=true"),
    ):
        feed.append(_nav_entry(title, f"{base_url}{path}"))
    return feed


def books_feed(
    base_url: str,
    self_href: str,
    title: str,
    items: list[MediaItem],
    progress: dict[str, BookProgress],
    page_counts: dict[str, int],
    total: int,
    page: int,
    page_size: int,
    config: OpdsConfig,
) -> ET.Element:
    """Build an acquisition feed for one page of books."""
    feed = _feed(title, base_url, self_href, navigation=False)
    for item in items:
        feed.append(
            _book_entry(
                item,
                base_url,
                config,
                progress.get(item.id),
                page_counts.get(item.id, 0),
            )
        )
    if page > 1:
        ET.SubElement(
            feed,
            "link",
            {"rel": "previous", "href": _with_page(self_href, page - 1)},
        )
    if page * page_size < total:
        ET.SubElement(
            feed,
            "link",
            {"rel": "next", "href": _with_page(self_href, page + 1)},
        )
    return feed


def opensearch_description(base_url: str) -> Response:
    """Build the OpenSearch description advertised by every feed."""
    root = ET.Element("OpenSearchDescription")
    ET.SubElement(root, "ShortName").text = "Hearth Books"
    ET.SubElement(root, "Description").text = "Search books in Hearth"
    ET.SubElement(root, "InputEncoding").text = "UTF-8"
    ET.SubElement(
        root,
        "Url",
        {
            "type": ATOM_FEED_MEDIA_TYPE,
            "template": f"{base_url}/opds/search?q={{searchTerms}}",
        },
    )
    body = ET.tostring(root, encoding="unicode").replace(
        "<OpenSearchDescription>",
        f'<OpenSearchDescription xmlns="{OPENSEARCH_NS}">',
        1,
    )
    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?>\n' + body,
        media_type=OPENSEARCH_MEDIA_TYPE,
    )
