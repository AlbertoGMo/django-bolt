"""Response declarations for OpenAPI generation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import UnionType
from typing import Any, Union, get_args, get_origin

from django.http import HttpResponse as DjangoHttpResponse

from ..responses import (
    BoltResponse,
    BufferedFileResponse,
    EventSourceResponse,
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)

__all__ = ("ResponseSpec", "body_annotation_media", "is_response_annotation", "normalize_responses")


@dataclass(frozen=True, slots=True)
class ResponseSpec:
    """Describe one response body in the OpenAPI schema.

    Use a schema type for a JSON body. Use ``media_type`` for another body.
    The declaration does not add runtime validation.
    """

    schema: Any = None
    description: str | None = None
    media_type: str = "application/json"


# Each entry gives the wire media type and the body type of a native response.
# Order matters: a subclass must come before its base class.
_RESPONSE_CLASS_MEDIA: tuple[tuple[type, str, Any], ...] = (
    (HTMLResponse, "text/html", str),
    (PlainTextResponse, "text/plain", str),
    (EventSourceResponse, "text/event-stream", str),
    (StreamingResponse, "application/octet-stream", bytes),
    (BufferedFileResponse, "application/octet-stream", bytes),
    (FileResponse, "application/octet-stream", bytes),
    (JSONResponse, "application/json", None),
)


def _unwrap_optional(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def is_response_annotation(annotation: Any) -> bool:
    """Return whether ``annotation`` names a response object, not a body type."""
    if not isinstance(annotation, type):
        return False
    return issubclass(annotation, (BoltResponse, DjangoHttpResponse))


def response_class_media(annotation: Any) -> tuple[str, Any] | None:
    """Return the media type and body type of a native response annotation."""
    annotation = _unwrap_optional(annotation)
    if not is_response_annotation(annotation):
        return None
    for response_cls, media_type, body_type in _RESPONSE_CLASS_MEDIA:
        if issubclass(annotation, response_cls):
            return media_type, body_type
    return None


def body_annotation_media(annotation: Any) -> tuple[str, Any]:
    """Return the media type and schema type of a bare body annotation."""
    annotation = _unwrap_optional(annotation)
    if annotation is str:
        return "text/plain", str
    if annotation in (bytes, bytearray, memoryview):
        return "application/octet-stream", bytes
    return "application/json", annotation


def normalize_response_spec(value: Any) -> ResponseSpec:
    """Turn a bare schema or a response class into a ``ResponseSpec``."""
    if isinstance(value, ResponseSpec):
        return value

    media = response_class_media(value)
    if media is not None:
        media_type, body_type = media
        return ResponseSpec(schema=body_type, media_type=media_type)

    media_type, body_type = body_annotation_media(value)
    return ResponseSpec(schema=body_type, media_type=media_type)


def normalize_responses(responses: Mapping[Any, Any] | None) -> dict[str, ResponseSpec]:
    """Normalize a route ``responses`` mapping for lazy OpenAPI generation."""
    if responses is None:
        return {}
    if not isinstance(responses, Mapping):
        raise TypeError("responses must be a mapping of status codes to schemas or ResponseSpec values")

    normalized: dict[str, ResponseSpec] = {}
    for status, value in responses.items():
        if status is Ellipsis or status == "default":
            key = "default"
        elif isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            key = str(status)
        else:
            raise TypeError(f"responses key {status!r} must be an HTTP status code, 'default', or Ellipsis")
        normalized[key] = normalize_response_spec(value)
    return normalized
