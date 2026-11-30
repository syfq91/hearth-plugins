"""Unit tests for OPDS feed generation, PSE helpers and progression mapping."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from app.core.plugins.manifest import load_manifest
from hearth_opds.auth import authentication_document
from hearth_opds.config import OpdsConfig
from hearth_opds.constants import (
    ATOM_NS,
    AUTH_DOC_MEDIA_TYPE,
    BASIC_AUTH_TYPE,
    PROGRESSION_REL,
    PSE_NS,
    PSE_REL,
)
from hearth_opds.feed import root_feed, serialize
from hearth_opds.pages import count_pages, last_read
from hearth_opds.progression import ProgressionError, document, parse_update
from opds.plugin import OpdsPlugin

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "opds"
STAMP = datetime(2026, 5, 1, 20, 0, tzinfo=UTC)


def _manifest() -> Any:
    return load_manifest(PLUGIN_DIR / "plugin.json")


def _progress(locator: str, percentage: float) -> Any:
    return SimpleNamespace(
        locator=locator,
        percentage=percentage,
        updated_at=STAMP,
        device_name="Panels",
    )


def test_manifest_declares_api_router_and_feature_toggles() -> None:
    manifest = _manifest()
    assert manifest.id == "org.hearth.plugins.opds"
    assert "api.router" in manifest.capabilities
    assert manifest.entrypoint == "plugin:OpdsPlugin"
    schema = manifest.config_schema or {}
    assert schema["properties"]["enable_page_streaming"]["default"] is True
    assert schema["properties"]["enable_progression"]["default"] is True
    assert schema["properties"]["session_cookie_days"]["default"] == 7


def test_plugin_applies_configuration() -> None:
    plugin = OpdsPlugin.__new__(OpdsPlugin)
    plugin.apply_configuration({"feed_page_size": 12, "public_url": "https://hearth.example/"})
    assert plugin.config.feed_page_size == 12
    assert plugin.config.public_url == "https://hearth.example/"


def test_root_feed_declares_pse_namespace_and_search_link() -> None:
    xml = serialize(root_feed("https://hearth.example"))
    assert "https://hearth.example/opds/books" in xml
    root = ET.fromstring(xml)
    assert root.tag == f"{{{ATOM_NS}}}feed"
    links = [node.attrib["rel"] for node in root.findall(f"{{{ATOM_NS}}}link")]
    assert "search" in links
    assert "start" in links


def test_authentication_document_advertises_basic_flow() -> None:
    document = authentication_document("https://hearth.example")
    assert document["id"] == "https://hearth.example/opds/authentication.json"
    assert document["authentication"][0]["type"] == BASIC_AUTH_TYPE
    assert AUTH_DOC_MEDIA_TYPE.startswith("application/opds-authentication")


def test_count_pages_uses_natural_order_and_ignores_metadata(tmp_path: Path) -> None:
    archive = tmp_path / "comic.cbz"
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(image, format="JPEG")
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("1.jpg", image.getvalue())
        zipped.writestr("10.jpg", image.getvalue())
        zipped.writestr("2.jpg", image.getvalue())
        zipped.writestr("ComicInfo.xml", "<ComicInfo/>")
    assert count_pages(archive) == 3


def test_last_read_prefers_locator_then_percentage() -> None:
    page, when = last_read(_progress("#page=2", 50), 10)
    assert page == 2
    assert when == STAMP
    page, _ = last_read(_progress("epubcfi(/6/4)", 50), 10)
    assert page == 5
    assert last_read(None, 10) == (None, None)


def test_parse_update_validates_payload() -> None:
    values = parse_update(
        {
            "modified": "2026-05-01T20:00:00Z",
            "device": {"id": "urn:uuid:1234", "name": "Reader"},
            "progression": 0.5,
            "references": ["#page=3"],
        }
    )
    assert values["percentage"] == 50.0
    assert values["locator"] == "#page=3"
    assert values["device_name"] == "Reader"
    assert values["completed"] is False

    with pytest.raises(ProgressionError) as invalid:
        parse_update({"modified": "2026-05-01T20:00:00Z", "progression": 1.2})
    assert invalid.value.status == 400


def test_document_maps_percentage_and_device() -> None:
    result = document(_progress("#page=3", 42.5), SimpleNamespace(id="user-1"))  # type: ignore[arg-type]
    assert result["progression"] == 0.425
    assert result["device"] == {"id": "urn:hearth:user:user-1", "name": "Panels"}
    assert result["modified"] == STAMP.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert result["references"] == ["#page=3"]


def test_progression_constants_match_draft() -> None:
    assert PROGRESSION_REL == "http://opds-spec.org/progression"
    assert PSE_NS == "http://vaemendis.net/opds-pse/ns"
    assert PSE_REL == "http://vaemendis.net/opds-pse/stream"
    assert OpdsConfig().max_page_width <= 4096
