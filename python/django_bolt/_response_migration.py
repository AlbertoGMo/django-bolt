"""Migration errors for response names that were renamed or moved."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

_MIGRATED_RESPONSE_NAMES = {
    "CookieMixin": "BoltResponse",
    "File": "BufferedFileResponse",
    "HTML": "HTMLResponse",
    "JSON": "JSONResponse",
    "PlainText": "PlainTextResponse",
    "Redirect": "RedirectResponse",
}

_MIGRATION_HINTS = {
    "CookieMixin": "Import BoltResponse. Cookie methods are part of the response base.",
    "File": (
        "Import BufferedFileResponse for a file body. "
        "Import File from django_bolt.param_functions for an upload parameter."
    ),
    "HTML": "Import HTMLResponse.",
    "JSON": "Import JSONResponse.",
    "PlainText": "Import PlainTextResponse.",
    "Redirect": "Import RedirectResponse.",
}

_MOVED_NAMES = {
    "django_bolt.responses": {
        "UploadFile": (
            "django_bolt.UploadFile",
            "Import UploadFile from django_bolt or django_bolt.datastructures.",
        ),
    },
}


class _MigrationNameError(ImportError):
    """Error for a name that was renamed or moved."""


def _migration_message(module: str, name: str, replacement: str) -> str:
    """Return a migration error message for an old response class name."""
    return f"{module}.{name} was renamed to {replacement}. {_MIGRATION_HINTS[name]}"


def _make_module_getattr(module: str) -> Callable[[str], Any]:
    """Build a module __getattr__ that raises migration errors for old names."""

    def __getattr__(name: str) -> Any:
        moved = _MOVED_NAMES.get(module, {}).get(name)
        if moved is not None:
            target, hint = moved
            raise _MigrationNameError(f"{module}.{name} was moved to {target}. {hint}")
        replacement = _MIGRATED_RESPONSE_NAMES.get(name)
        if replacement is None:
            raise AttributeError(f"module {module!r} has no attribute {name!r}")
        raise _MigrationNameError(_migration_message(module, name, replacement))

    return __getattr__
