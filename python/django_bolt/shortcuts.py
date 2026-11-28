from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django.http import HttpResponse
from django.template import loader
from django.utils.module_loading import import_string

from ._view_context import _current_api
from .enums import MediaType
from .middleware.django_adapter import (
    DjangoMiddleware,
    DjangoMiddlewareStack,
    _to_bolt_response,
    _to_django_request,
    _to_django_response,
)
from .middleware.django_loader import get_django_middleware_stack
from .middleware_response import _BODY_BYTES
from .responses import HTMLResponse, Response

if TYPE_CHECKING:
    from .error_handlers import BoltError


# Headers that describe one connection or the framing of a body. Rust or Actix
# sets the final values, so a header from a Django response must not override
# them after middleware changes the body.
_HOP_BY_HOP_HEADERS = frozenset(
    (
        "connection",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    )
)


def render(
    request, template_name: str, context=None, content_type: str | MediaType = MediaType.HTML, status=200, using=None
) -> HTMLResponse | Response:
    """Render a template and return a Bolt HTML response by default.

    A custom ``content_type`` that is not HTML uses the generic ``Response``.
    """
    content = loader.render_to_string(template_name, context, request, using=using)
    if content_type in (None, MediaType.HTML, "text/html") or str(content_type).startswith("text/html;"):
        return HTMLResponse(content, status_code=status)
    return Response(content=content, media_type=content_type, status_code=status)


def _resolve_middleware(middleware: Any):
    """
    Return a ``DjangoMiddlewareStack`` or None.

    - ``middleware=False`` / ``middleware=None`` -> no middleware.
    - ``middleware=True`` -> reuse the originating ``BoltAPI``'s
      ``DjangoMiddlewareStack`` (read lazily via the ``_current_api`` ContextVar).
      If the API has no Django middleware -> no middleware. NO ``settings.MIDDLEWARE``
      fallback. ``settings.MIDDLEWARE`` still arrives when
      ``BoltAPI(django_middleware=True)`` loads it into ``api._middleware``.
    - ``middleware=<DjangoMiddlewareStack>`` -> custom stack.
    - ``middleware=[...]`` -> explicit classes/dotted paths.

    No cloning ``middleware_classes``. No per-call re-spawn. Nothing stores
    anything across calls. ``DjangoMiddlewareStack`` builds a per-call
    ``_BoundChain`` without mutating the API's stack.
    """
    if middleware is False or middleware is None:
        return None

    if middleware is True:
        return get_django_middleware_stack(_current_api.get())

    if isinstance(middleware, DjangoMiddlewareStack):
        return middleware

    if isinstance(middleware, (list, tuple)):
        classes = []
        for entry in middleware:
            if isinstance(entry, DjangoMiddleware):
                entry = entry.middleware_class
            elif isinstance(entry, str):
                entry = import_string(entry)
            classes.append(entry)
        return DjangoMiddlewareStack(classes)

    raise TypeError(
        "middleware must be True, False, None, a DjangoMiddlewareStack, "
        "or a list of middleware classes or dotted paths, "
        f"not {type(middleware).__name__}"
    )


def _make_template_view(template_name: str, context: dict[str, Any], status: int, using: str | None):
    """Return the view that middleware runs for the error page."""

    def view(django_request):
        content = loader.render_to_string(template_name, context, django_request, using=using)
        return HttpResponse(content, status=status, content_type="text/html; charset=utf-8")

    return view


def _response_from_middleware(response) -> Response:
    """Convert the final MiddlewareResponse to a Bolt Response."""
    headers: dict[str, str] = {}
    content_type = "text/html; charset=utf-8"
    for name, value in response.headers.items():
        lower = name.lower()
        if lower == "content-type":
            content_type = value
        elif lower not in _HOP_BY_HOP_HEADERS:
            headers[name] = value

    if getattr(response, "_body_kind", _BODY_BYTES) != _BODY_BYTES:
        raise TypeError("cannot return a file or a stream body")

    result = Response(
        content=response.body,
        status_code=response.status_code,
        headers=headers,
        media_type=content_type,
    )
    for raw_cookie in getattr(response, "_raw_cookies", ()) or ():
        name, value, path, max_age, expires, domain, secure, httponly, samesite = raw_cookie
        result.set_cookie(
            name,
            value,
            max_age=max_age,
            expires=expires,
            path=path or "/",
            domain=domain,
            secure=secure,
            httponly=httponly,
            # None means that the middleware omitted SameSite. `set_cookie`
            # defaults to "Lax", so False keeps the cookie as the middleware
            # built it.
            samesite=samesite or False,
        )
    return result


async def run_view_with_middleware(
    request,
    view: Callable[..., Any],
    *,
    middleware: Any = True,
    **kwargs: Any,
) -> Response:
    """Run ``view`` through Django middleware. Nothing to do with errors.

    ``view`` is any request-to-response callable. It receives a Django
    ``HttpRequest`` and any ``**kwargs`` forwarded here, and may be sync or
    async. ``view`` must NOT be a response class itself; wrap it in a
    ``def``/``async def`` that returns a response. It can return a Bolt
    ``BoltResponse``, a Django ``HttpResponse``, ``MiddlewareResponse``, or
    bytes. The returned value is converted and, if middleware is present, run
    through Django middleware. ``run_view_with_middleware`` always returns a
    plain Bolt ``Response``. It preserves the HTTP status, Content-Type, body,
    headers, and cookies. It does not return a ``JSONResponse`` or an
    ``HTMLResponse`` instance. File or stream bodies are rejected with
    ``TypeError("cannot return a file or a stream body")``.

    ``middleware`` has the same meaning as elsewhere:
    ``True`` (default) reuses the originating ``BoltAPI``'s
    ``DjangoMiddlewareStack`` (read lazily via the ``_current_api`` ContextVar;
    NOT stored on ``request``); ``False`` or ``None`` runs no middleware; a
    ``DjangoMiddlewareStack`` uses that custom stack; a list of middleware
    classes or dotted paths builds a stack. No ``settings.MIDDLEWARE`` fallback;
    no cloning; no rebinding. The middleware ``process_request`` /
    ``process_view`` / ``process_response`` hooks run around ``view`` in order,
    and a middleware may short-circuit or replace the response, as in Django.

    The function stores nothing across calls.
    """
    stack = _resolve_middleware(middleware)

    async def wrapped_view(django_request):
        result = view(django_request, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    if stack is None:
        django_request = _to_django_request(request)
        response = await wrapped_view(django_request)
        return _response_from_middleware(_to_bolt_response(_to_django_response(response)))

    return _response_from_middleware(await stack.run_with_view(request, wrapped_view))


async def render_template_with_middleware(
    request,
    template_name: str,
    *,
    context: dict[str, Any] | None = None,
    middleware: Any = True,
    using: str | None = None,
) -> Response:
    """Render a Django template through ``run_view_with_middleware``.

    Uses :func:`shortcuts.render`. The template is rendered with the
    middleware-modified Django ``HttpRequest`` inside the middleware chain, so
    session, user, messages and ``{% csrf_token %}`` work. Not error-specific.
    """

    def view(django_request):
        return render(django_request, template_name, context, using=using)

    return await run_view_with_middleware(request, view, middleware=middleware)


async def render_error_template(
    request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    error: BoltError | None = None,
    status: int | None = None,
    middleware: Any = True,
    using: str | None = None,
) -> Response:
    """Render an error page as a Django template, with Django middleware.

    The helper runs the Django middleware of the API around a view that renders
    the template with the same ``HttpRequest`` that the middleware changed. The
    page therefore gets the session, the user, the messages, the context
    processors and the CSRF/session cookies of a normal Django render.

    Args:
        request: The Bolt request that the error formatter received.
        template_name: The template to render.
        context: The template context. ``error`` is added when it is not there.
        error: The error, for the context and the default status.
        status: The status of the response. Defaults to ``error.status``.
        middleware: ``True`` (default) reuses the originating ``BoltAPI``'s
            ``DjangoMiddlewareStack``; if it has no Django middleware, no
            middleware runs. ``False`` or ``None`` for no middleware; a
            ``DjangoMiddlewareStack`` to use a custom stack; or a list of
            middleware classes or dotted paths. No ``settings.MIDDLEWARE``
            fallback; no cloning; nothing is rebound.
        using: The template engine, as in ``render_to_string()``.

    Returns:
        A Bolt ``Response`` for the formatter to return.

    This is an async helper, so the formatter must be an async callable. An
    error while the template or the middleware runs propagates to the formatter
    pipeline, which logs it and sends the default error response.
    """
    template_context = dict(context or {})
    if error is not None and "error" not in template_context:
        template_context["error"] = error
    if status is None:
        status = error.status if error is not None else 500

    view = _make_template_view(template_name, template_context, status, using)
    return await run_view_with_middleware(request, view, middleware=middleware)
