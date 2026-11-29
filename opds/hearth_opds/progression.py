"""OPDS Progression 1.0 document mapping, validation and error responses."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter

from app.db.models import BookProgress, User
from hearth_opds.constants import ERROR_REGISTRY, PROBLEM_MEDIA_TYPE, PROGRESSION_MEDIA_TYPE

NO_STORE = {"Cache-Control": "no-store"}
_FLOAT = TypeAdapter(float)


class ProgressionError(Exception):
    """A spec-defined failure while applying an OPDS progression update."""

    def __init__(self, status: int, error: str, title: str) -> None:
        super().__init__(title)
        self.status = status
        self.error = error
        self.title = title


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def document(progress: BookProgress, user: User) -> dict[str, object]:
    """Convert stored Hearth reading progress into an OPDS progression document."""
    result: dict[str, object] = {
        "modified": _iso(progress.updated_at),
        "device": {
            "id": f"urn:hearth:user:{user.id}",
            "name": progress.device_name or "Hearth OPDS",
        },
        "progression": round(min(max(progress.percentage, 0.0), 100.0) / 100, 6),
    }
    locator = (progress.locator or "").strip()
    if locator.startswith("#"):
        result["references"] = [locator]
    return result


def progression_response(progress: BookProgress, user: User, status: int = 200) -> JSONResponse:
    """Return a progression document with the required media type."""
    return JSONResponse(
        status_code=status,
        content=document(progress, user),
        media_type=PROGRESSION_MEDIA_TYPE,
        headers=NO_STORE,
    )


def empty_response() -> Response:
    """Return a successful response for a book that has no known progression."""
    return Response(
        status_code=200,
        content=b"",
        media_type=PROGRESSION_MEDIA_TYPE,
        headers=NO_STORE,
    )


def problem(status: int, error: str, title: str) -> JSONResponse:
    """Return an RFC 7807 Problem Details object for a progression failure."""
    return JSONResponse(
        status_code=status,
        content={"type": f"{ERROR_REGISTRY}{error}", "title": title, "status": status},
        media_type=PROBLEM_MEDIA_TYPE,
        headers=NO_STORE,
    )


def parse_update(payload: object) -> dict[str, object]:
    """Validate an incoming progression document and return normalized values."""
    if not isinstance(payload, dict):
        raise _invalid("Progression document must be a JSON object.")

    raw_progression = payload.get("progression")
    if isinstance(raw_progression, bool) or raw_progression is None:
        raise _invalid("progression must be a number between 0 and 1.")
    try:
        progression = _FLOAT.validate_python(raw_progression)
    except Exception as exc:
        raise _invalid("progression must be a number between 0 and 1.") from exc
    if not 0.0 <= progression <= 1.0:
        raise _invalid("progression must be between 0 and 1.")

    raw_modified = payload.get("modified")
    if not isinstance(raw_modified, str):
        raise _invalid("modified must be an ISO 8601 timestamp.")
    modified = _parse_timestamp(raw_modified)
    if modified is None:
        raise _invalid("modified must be an ISO 8601 timestamp.")

    device_name: str | None = None
    device = payload.get("device")
    if device is not None:
        if not isinstance(device, dict):
            raise _invalid("device must be an object with id and name.")
        device_id = device.get("id")
        name = device.get("name")
        if not isinstance(device_id, str) or not device_id:
            raise _invalid("device.id must be a non-empty URI.")
        if not isinstance(name, str) or not name:
            raise _invalid("device.name must be a non-empty string.")
        device_name = name[:128]

    locator = ""
    references = payload.get("references")
    if references is not None:
        if not isinstance(references, list) or len(references) > 64:
            raise _invalid("references must be an array of at most 64 strings.")
        for reference in references:
            if not isinstance(reference, str) or len(reference) > 1000:
                raise _invalid("references must contain strings of at most 1000 characters.")
        if references:
            locator = references[0][:512]

    return {
        "percentage": round(progression * 100, 4),
        "modified": modified,
        "device_name": device_name,
        "locator": locator,
        "completed": progression >= 0.99,
    }


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _invalid(message: str) -> ProgressionError:
    return ProgressionError(
        status=400,
        error="progression-invalid-payload",
        title=message,
    )
