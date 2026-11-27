"""Clear diagnostics for values that cannot enter an OpenAPI JSON schema."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Any

from .. import _json

__all__ = (
    "OpenAPISchemaError",
    "assert_json_safe",
    "find_unsupported_value",
    "handler_label",
    "unsupported_json_error",
)


class OpenAPISchemaError(ValueError):
    """The OpenAPI schema contains a value that JSON cannot encode."""


def _format_path(parts: tuple[Any, ...]) -> str:
    """Build a JSON path from container keys and indexes."""
    path = "$"
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif isinstance(part, str) and part.isidentifier():
            path += f".{part}"
        else:
            path += f"[{part!r}]"
    return path


def _find_unsupported_value(value: Any, parts: tuple[Any, ...]) -> tuple[tuple[Any, ...], Any] | None:
    """Find the first value that the OpenAPI JSON encoder cannot encode."""
    if isinstance(value, dict):
        for key, item in value.items():
            found = _find_unsupported_value(item, (*parts, key))
            if found is not None:
                return found
        return None

    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _find_unsupported_value(item, (*parts, index))
            if found is not None:
                return found
        return None

    if is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            found = _find_unsupported_value(getattr(value, field.name), (*parts, field.name))
            if found is not None:
                return found
        return None

    try:
        _json.encode(value)
    except TypeError:
        return parts, value
    return None


def find_unsupported_value(value: Any) -> tuple[str, Any] | None:
    """Return the path and value of the first JSON-incompatible leaf."""
    found = _find_unsupported_value(value, ())
    if found is None:
        return None
    parts, bad_value = found
    return _format_path(parts), bad_value


def unsupported_json_error(path: str, value: Any) -> OpenAPISchemaError:
    """Build an error for a value that JSON cannot encode."""
    return OpenAPISchemaError(
        f"OpenAPI schema has a value that JSON cannot encode at {path}: "
        f"{type(value).__name__} {value!r}."
    )


def assert_json_safe(value: Any) -> None:
    """Raise ``OpenAPISchemaError`` when a schema value cannot encode as JSON."""
    bad = find_unsupported_value(value)
    if bad is None:
        return
    path, bad_value = bad
    raise unsupported_json_error(path, bad_value)


def handler_label(handler: Any) -> str:
    """Return a readable module and qualified name for a route handler."""
    module = getattr(handler, "__module__", None)
    name = getattr(handler, "__qualname__", None) or getattr(handler, "__name__", None) or repr(handler)
    return f"{module}.{name}" if module else name
