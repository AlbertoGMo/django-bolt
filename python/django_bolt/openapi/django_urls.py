"""Best-effort OpenAPI discovery for Django URL patterns."""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.conf import settings as django_settings
from django.urls import URLPattern, URLResolver, get_resolver
from django.urls.resolvers import RegexPattern, RoutePattern
from django.views.generic import View

from .spec import OpenAPIResponse, Operation, Parameter, RequestBody, Schema

if TYPE_CHECKING:
    from .config import OpenAPIConfig

__all__ = ("DjangoOperation", "discover_django_operations")


_METHOD_ORDER = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UNKNOWN_INPUTS_NOTE = "Request parameters and response schemas are not described by the Django URLconf."
_UNKNOWN_BODY_NOTE = "Request body fields are not described by the Django URLconf."
_CONVERTER = re.compile(r"<(?:(?P<converter>[^:>]+):)?(?P<name>[^>]+)>")
_NAMED_GROUP = re.compile(r"\(\?P<(?P<name>[^>]+)>[^)]*\)")


@dataclass(frozen=True)
class DjangoOperation:
    """One operation discovered from a Django URL pattern."""

    method: str
    path: str
    operation: Operation


@dataclass(frozen=True)
class _Route:
    """A callback plus the path facts discovered for it."""

    path: str
    callback: Any
    url_name: str | None
    namespace: str | None
    parameters: tuple[Parameter, ...]


def _join_path(base: str, part: str) -> str:
    """Join URL parts without losing a trailing slash."""
    if not base:
        return "/" + part.lstrip("/")
    if not part:
        return base
    return base.rstrip("/") + "/" + part.lstrip("/")


def _path_under_prefix(path: str, prefix: str) -> bool:
    """Return whether a resolver path belongs to an ASGI mount prefix."""
    if prefix == "/":
        return True
    normalized = prefix.rstrip("/")
    return path == normalized or path.startswith(normalized + "/")


def _schema_for_converter(converter: str) -> Schema:
    """Return the inline schema for a Django path converter."""
    if converter == "int":
        return Schema(type="integer")
    if converter == "uuid":
        return Schema(type="string", format="uuid")
    return Schema(type="string")


def _parameter(name: str, schema: Schema) -> Parameter:
    """Build a required path parameter."""
    return Parameter(name=name, param_in="path", required=True, schema=schema)


def _pattern_to_openapi(pattern: Any) -> tuple[str, tuple[Parameter, ...]]:
    """Convert a Django URL pattern to an OpenAPI path fragment and parameters."""
    if isinstance(pattern, RoutePattern):
        route = getattr(pattern, "_route", None) or str(pattern)
        parameters: list[Parameter] = []

        def replace(match: re.Match[str]) -> str:
            name = match.group("name")
            converter = match.group("converter") or "str"
            parameters.append(_parameter(name, _schema_for_converter(converter)))
            return "{" + name + "}"

        return _CONVERTER.sub(replace, route), tuple(parameters)

    if isinstance(pattern, RegexPattern):
        expression = pattern.regex.pattern.removeprefix("^").removesuffix("$")
        parameters = [
            _parameter(name, Schema(type="string")) for name in pattern.regex.groupindex
        ]
        return _NAMED_GROUP.sub(lambda match: "{" + match.group("name") + "}", expression), tuple(parameters)

    return str(pattern), ()


def _namespace(resolver: URLResolver, parent: str | None) -> str | None:
    """Combine nested resolver namespaces."""
    part = resolver.namespace or resolver.app_name
    if not part:
        return parent
    return f"{parent}:{part}" if parent else str(part)


def _dedupe_parameters(parameters: list[Parameter]) -> tuple[Parameter, ...]:
    """Keep the first definition of each path parameter."""
    seen: set[str] = set()
    result: list[Parameter] = []
    for parameter in parameters:
        if parameter.name in seen:
            continue
        seen.add(parameter.name)
        result.append(parameter)
    return tuple(result)


def _iter_routes(resolver: URLResolver) -> Iterator[_Route]:
    """Yield callbacks with their full resolver-relative paths."""
    stack: list[tuple[URLResolver, str, str | None, tuple[Parameter, ...]]] = [
        (resolver, "", None, ())
    ]

    while stack:
        current, base, namespace, inherited_parameters = stack.pop()
        for entry in reversed(current.url_patterns):
            route, parameters = _pattern_to_openapi(entry.pattern)
            all_parameters = _dedupe_parameters([*inherited_parameters, *parameters])
            path = _join_path(base, route)

            if isinstance(entry, URLResolver):
                stack.append((entry, path, _namespace(entry, namespace), all_parameters))
                continue

            if isinstance(entry, URLPattern):
                yield _Route(
                    path=path,
                    callback=entry.callback,
                    url_name=entry.name,
                    namespace=namespace,
                    parameters=all_parameters,
                )


def _closure_methods(callback: Any) -> tuple[str, ...]:
    """Read method names captured by Django's ``require_http_methods``."""
    method_names = {method.upper() for method in _METHOD_ORDER}
    seen: set[int] = set()
    current = callback
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for cell in getattr(current, "__closure__", None) or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            if not isinstance(value, (list, tuple, set, frozenset)) or not value:
                continue
            if all(isinstance(method, str) and method.upper() in method_names for method in value):
                captured = {method.upper() for method in value}
                return tuple(method.upper() for method in _METHOD_ORDER if method.upper() in captured)
        current = getattr(current, "__wrapped__", None)
    return ()


def _view_methods(callback: Any) -> tuple[str, ...]:
    """Detect methods without calling the Django view."""
    allowed = getattr(callback, "allowed_methods", None)
    if isinstance(allowed, (list, tuple, set, frozenset)) and allowed:
        allowed_lower = {str(method).lower() for method in allowed}
        return tuple(method.upper() for method in _METHOD_ORDER if method in allowed_lower)

    closure_methods = _closure_methods(callback)
    if closure_methods:
        return closure_methods

    view_class = getattr(callback, "view_class", None)
    if view_class is not None:
        allowed_names = getattr(view_class, "http_method_names", None)
        methods: list[str] = []
        for method in _METHOD_ORDER:
            if allowed_names is not None and method not in allowed_names:
                continue
            method_view = getattr(view_class, method, None)
            if callable(method_view) and method_view is not getattr(View, method, None):
                methods.append(method.upper())
        if methods:
            return tuple(methods)

    return ("GET",)


def _doc_parts(route: _Route, config: OpenAPIConfig) -> tuple[str | None, str | None]:
    """Read summary and description from a Django view docstring."""
    if not config.use_handler_docstrings:
        return None, None

    view_class = getattr(route.callback, "view_class", None)
    candidates = []
    if view_class is not None:
        doc = getattr(view_class, "__doc__", None)
        if doc and doc is not View.__doc__:
            candidates.append(doc)
    doc = getattr(route.callback, "__doc__", None)
    if doc:
        candidates.append(doc)

    for candidate in candidates:
        cleaned = inspect.cleandoc(candidate)
        if not cleaned:
            continue
        lines = cleaned.split("\n", 1)
        description = lines[1].strip() if len(lines) > 1 else None
        return lines[0], description

    return None, None


def _fallback_summary(route: _Route) -> str:
    """Build a readable summary from a URL name or callback name."""
    name = route.url_name or getattr(route.callback, "__qualname__", None) or getattr(route.callback, "__name__", None)
    if not name:
        name = route.path.strip("/") or "endpoint"
    words = [word for word in re.split(r"[^A-Za-z0-9]+", name) if word]
    if not words:
        return "Django endpoint"
    return " ".join(word[:1].upper() + word[1:] for word in words)


def _slug(value: str) -> str:
    """Turn a name into a stable operation ID fragment."""
    return re.sub(r"[^0-9A-Za-z]+", "_", value).strip("_").lower()


def _operation_id(route: _Route, method: str) -> str:
    """Build a unique operation ID for a discovered Django operation."""
    callback_name = getattr(route.callback, "__qualname__", None) or getattr(route.callback, "__name__", None)
    if route.url_name:
        identity = route.url_name
    elif callback_name:
        identity = f"{callback_name}_{_slug(route.path)}"
    else:
        identity = _slug(route.path)
    parts = [route.namespace, method.lower(), identity] if route.namespace else [method.lower(), identity]
    return _slug("_".join(part for part in parts if part))


def _operation(route: _Route, method: str, config: OpenAPIConfig) -> Operation:
    """Build a conservative OpenAPI operation for a Django callback."""
    summary, description = _doc_parts(route, config)
    if summary is None:
        summary = _fallback_summary(route)
    description = f"{description}\n\n{_UNKNOWN_INPUTS_NOTE}" if description else _UNKNOWN_INPUTS_NOTE

    request_body = None
    if method in _BODY_METHODS:
        request_body = RequestBody(description=_UNKNOWN_BODY_NOTE, content={})

    return Operation(
        summary=summary,
        description=description,
        parameters=list(route.parameters) or None,
        request_body=request_body,
        responses={"200": OpenAPIResponse(description="Successful response")},
        tags=[route.namespace] if route.namespace else None,
        operation_id=_operation_id(route, method),
        extensions={"django-openapi-unknown-inputs": True},
    )


def discover_django_operations(
    *,
    prefix: str,
    clear_root_path: bool,
    config: OpenAPIConfig,
    diagnostics: set[str],
) -> list[DjangoOperation]:
    """Discover operations from Django URL patterns mounted at ``prefix``."""
    try:
        resolver = get_resolver(getattr(django_settings, "ROOT_URLCONF", None))
        routes = list(_iter_routes(resolver))
    except Exception as exc:  # pragma: no cover - depends on project URLconf
        diagnostics.add(f"could not inspect Django URL patterns mounted at {prefix}: {exc}")
        return []

    result: list[DjangoOperation] = []
    for route in routes:
        if clear_root_path:
            if not _path_under_prefix(route.path, prefix):
                continue
            public_path = route.path
        else:
            public_path = _join_path(prefix, route.path)

        for method in _view_methods(route.callback):
            result.append(
                DjangoOperation(
                    method=method,
                    path=public_path,
                    operation=_operation(route, method, config),
                )
            )

    return result
