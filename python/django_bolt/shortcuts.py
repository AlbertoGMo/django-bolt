from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.http import HttpResponse
from django.template import loader

from .enums import MediaType
from .middleware_response import _BODY_BYTES
from .responses import Response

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
):
    """
    Return an HttpResponse whose content is filled with the result of calling
    django.template.loader.render_to_string() with the passed arguments.
    """
    content = loader.render_to_string(template_name, context, request, using=using)
    return Response(content=content, media_type=content_type, status_code=status)


def _resolve_middleware(middleware: Any):
    """Return a fresh DjangoMiddlewareStack for the error render, or None.

    A stack of the API is cloned: the API stack is bound to the route chain, and
    binding it again for an error would change it for the requests in flight.
    """
    from .middleware.django_adapter import DjangoMiddleware, DjangoMiddlewareStack
    from .middleware.django_loader import load_django_middleware

    if middleware is False or middleware is None:
        return None

    if middleware is True:
        stacks = load_django_middleware(True)
        return stacks[0] if stacks else None

    if isinstance(middleware, DjangoMiddlewareStack):
        return DjangoMiddlewareStack(list(middleware.middleware_classes))

    if isinstance(middleware, (list, tuple)):
        from django.utils.module_loading import import_string

        classes = []
        for entry in middleware:
            if isinstance(entry, DjangoMiddleware):
                entry = entry.middleware_class
            elif isinstance(entry, str):
                entry = import_string(entry)
            classes.append(entry)
        return DjangoMiddlewareStack(classes)

    raise TypeError(
        "render_error_template() middleware must be True, False, None, a "
        "DjangoMiddlewareStack, or a list of middleware classes or dotted paths, "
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
        raise TypeError("render_error_template() cannot return a file or a stream body")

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


def _render_without_middleware(request, view) -> Response:
    """Render the template with a Django request, but no middleware."""
    from .middleware.django_adapter import _to_bolt_response, _to_django_request

    django_request = _to_django_request(request)
    return _response_from_middleware(_to_bolt_response(view(django_request)))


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
        middleware: ``True`` for ``settings.MIDDLEWARE``, ``False`` or ``None``
            for no middleware, a ``DjangoMiddlewareStack`` of the API to reuse,
            or a list of middleware classes or dotted paths. The API stack is
            cloned, never bound again.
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
    stack = _resolve_middleware(middleware)
    if stack is None:
        return _render_without_middleware(request, view)

    response = await stack.run_with_view(request, view)
    return _response_from_middleware(response)
