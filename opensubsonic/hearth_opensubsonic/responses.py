"""Subsonic/OpenSubsonic response envelopes (JSON, JSONP, XML) and error types."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any

from fastapi import Response
from fastapi.responses import JSONResponse

from app import __version__

SUBSONIC_API_VERSION = "1.16.1"
SUBSONIC_XMLNS = "http://subsonic.org/restapi"

_CALLBACK_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$.]*$")

# Keys whose string value should be emitted as XML element text rather than an attribute.
_TEXT_VALUE_TAGS = {"genre", "lyrics"}


class SubsonicError(Exception):
    """Domain error mapped to a Subsonic error envelope."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _xml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _populate_xml(parent: ET.Element, data: dict[str, Any]) -> None:
    for key, val in data.items():
        if val is None:
            continue
        if (key == "value" and parent.tag in _TEXT_VALUE_TAGS) or key == "_text":
            parent.text = _xml_scalar(val)
        elif isinstance(val, dict):
            child = ET.SubElement(parent, key)
            _populate_xml(child, val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    child = ET.SubElement(parent, key)
                    _populate_xml(child, item)
                elif item is not None:
                    child = ET.SubElement(parent, key)
                    child.text = _xml_scalar(item)
        else:
            parent.set(key, _xml_scalar(val))


def _render_envelope(
    envelope: dict[str, Any],
    *,
    fmt: str = "json",
    callback: str | None = None,
) -> Response:
    norm_fmt = (fmt or "json").strip().lower()
    if norm_fmt == "xml":
        root = ET.Element("subsonic-response", xmlns=SUBSONIC_XMLNS)
        _populate_xml(root, envelope)
        xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        return Response(content=xml_bytes, media_type="application/xml; charset=utf-8")

    body = {"subsonic-response": envelope}
    if norm_fmt == "jsonp":
        cb = (callback or "callback").strip()
        if not _CALLBACK_RE.match(cb):
            cb = "callback"
        text = f"{cb}({json.dumps(body)});"
        return Response(content=text, media_type="application/javascript; charset=utf-8")

    return JSONResponse(content=body)


def subsonic_ok(
    payload: dict[str, Any] | None = None,
    *,
    fmt: str = "json",
    callback: str | None = None,
) -> Response:
    """Return a Subsonic status='ok' response in JSON, JSONP, or XML."""
    envelope: dict[str, Any] = {
        "status": "ok",
        "version": SUBSONIC_API_VERSION,
        "type": "hearth",
        "serverVersion": __version__,
        "openSubsonic": True,
    }
    if payload:
        envelope.update(payload)
    return _render_envelope(envelope, fmt=fmt, callback=callback)


def subsonic_error(
    code: int,
    message: str,
    *,
    fmt: str = "json",
    callback: str | None = None,
) -> Response:
    """Return a Subsonic status='failed' response in JSON, JSONP, or XML."""
    envelope: dict[str, Any] = {
        "status": "failed",
        "version": SUBSONIC_API_VERSION,
        "type": "hearth",
        "serverVersion": __version__,
        "openSubsonic": True,
        "error": {
            "code": code,
            "message": message,
        },
    }
    return _render_envelope(envelope, fmt=fmt, callback=callback)
