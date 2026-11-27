"""``run_view_with_middleware`` runs any request→response view through Django middleware.

Purely middleware execution. No error/status/``api`` coupling. Callable-only core;
templates go through ``render_template_with_middleware``.
"""

from __future__ import annotations

import pytest
from django.http import HttpResponse

from django_bolt import BoltAPI
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from django_bolt.shortcuts import render_template_with_middleware, run_view_with_middleware
from django_bolt.testing import TestClient


class ProofCallMiddleware:
    """A ``__call__``-only middleware that tags the response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Proof"] = "ran"
        return response


class RedirectResponseMiddleware:
    """A hook middleware that replaces a view response with a Bolt redirect."""

    def __init__(self, get_response):
        self.get_response = get_response

    def process_response(self, request, response):
        return RedirectResponse("/fixed/page", status_code=302, headers={"X-Own": "1"})


def test_callable_view_with_kwargs_no_middleware():
    api = BoltAPI()

    async def my_view(django_request, kind="not_found", status_code=404):
        return HttpResponse(f'{{"kind":"{kind}"}}', status=status_code, content_type="application/json")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(
            request,
            view=my_view,
            middleware=False,
            kind="not_found",
            status_code=404,
        )

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 404
    assert response.json() == {"kind": "not_found"}
    assert "x-proof" not in response.headers


def test_sync_callable_view_is_supported():
    api = BoltAPI()

    def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=None)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text == "ok"


def test_explicit_middleware_stack_runs_around_view():
    api = BoltAPI()
    stack = DjangoMiddlewareStack([ProofCallMiddleware])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_middleware_true_reuses_api_stack():
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        # NOTE: the outer route runs api middleware too; assert inner produced it.
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_middleware_can_replace_a_view_response_with_a_bolt_redirect():
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RedirectResponseMiddleware])])

    async def my_view(django_request):
        return HTMLResponse("ok")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers.get("location") == "/fixed/page"
    assert response.headers.get("x-own") == "1"
    assert response.content == b""


def test_render_template_with_middleware_reuses_shortcuts_render(settings):
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", {"hello.html": "hi {{ name }}"})]},
        }
    ]
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])])

    @api.get("/x")
    async def x(request):
        return await render_template_with_middleware(
            request, "hello.html", context={"name": "world"}, middleware=True
        )

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text.strip() == "hi world"
    assert response.headers.get("x-proof") == "ran"


def test_middleware_true_without_api_stack_runs_no_middleware():
    api = BoltAPI()  # no Django middleware

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert "x-proof" not in response.headers


def test_middleware_list_builds_stack():
    api = BoltAPI()  # no outer middleware

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=[ProofCallMiddleware])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_middleware_true_also_runs_inner_around_view():
    calls = []

    class CountingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("run")
            return self.get_response(request)

    api = BoltAPI(middleware=[DjangoMiddlewareStack([CountingMiddleware])])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        # Outer route middleware + inner `middleware=True`. `middleware=False` would be one.
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert len(calls) == 2  # inner `middleware=True` reuses the API stack; outer route also runs it


def test_view_returning_bolt_json_and_html():
    api = BoltAPI()

    def json_view(django_request):
        return JSONResponse({"kind": "not_found"}, status_code=404)

    def html_view(django_request):
        return HTMLResponse("<h1>not_found</h1>", status_code=404)

    @api.get("/j")
    async def j(request):
        out = await run_view_with_middleware(request, view=json_view, middleware=False)
        assert type(out) is Response  # plain Bolt Response, not JSONResponse/HTMLResponse
        assert not isinstance(out, (JSONResponse, HTMLResponse))
        assert out.status_code == 404
        return out

    @api.get("/h")
    async def h(request):
        return await run_view_with_middleware(request, view=html_view, middleware=False)

    with TestClient(api) as client:
        rj = client.get("/j")
        rh = client.get("/h")

    assert rj.status_code == 404 and rj.json() == {"kind": "not_found"}
    assert rh.status_code == 404 and rh.text.strip() == "<h1>not_found</h1>"


def test_view_class_itself_is_not_a_view():
    api = BoltAPI()

    @api.get("/j")
    async def j(request):
        with pytest.raises(TypeError):
            # `view` must be a request→response callable, not the JSONResponse class.
            await run_view_with_middleware(request, view=JSONResponse, middleware=False)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/j").status_code == 200


def test_file_or_stream_view_raises():
    api = BoltAPI()

    def stream_view(django_request):
        return StreamingResponse(iter([b"x"]), status_code=200)

    @api.get("/s")
    async def s(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=stream_view, middleware=False)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/s").status_code == 200
