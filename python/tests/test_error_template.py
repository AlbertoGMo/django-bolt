"""``render_error_template`` runs the Django middleware of the originating API.

The helper must reuse the API stack for ``middleware=True`` (no
``settings.MIDDLEWARE`` fallback, no ``get_django_middleware_stack(api)`` call),
treat ``False`` and ``None`` the same, and accept an explicit stack or a list.
"""

from __future__ import annotations

import pytest
from django.utils.deprecation import MiddlewareMixin

from django_bolt import BoltAPI
from django_bolt.error_handlers import BoltError
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.responses import Response
from django_bolt.shortcuts import render_error_template
from django_bolt.testing import TestClient


class ProofCallMiddleware:
    """A ``__call__``-only middleware that tags the response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Proof"] = "call"
        return response


class ProofHookMiddleware(MiddlewareMixin):
    """A hook middleware that tags the response and counts its instances."""

    instances = 0

    def __init__(self, get_response):
        type(self).instances += 1
        super().__init__(get_response)

    def process_request(self, request):
        request.proof = "hook"

    def process_response(self, request, response):
        response["X-Proof"] = getattr(request, "proof", "hook")
        return response


def _formatter(middleware):
    """Make an async formatter that renders an error template."""

    async def formatter(error: BoltError, request) -> Response:
        return await render_error_template(
            request,
            "test_dashboard.html",
            {"title": "error"},
            error=error,
            middleware=middleware,
        )

    return formatter


def _api_with_stack(stack: DjangoMiddlewareStack) -> BoltAPI:
    """An API whose Django middleware stack is the one that the test gives."""
    return BoltAPI(middleware=[stack], error_formatter=_formatter(True))


@pytest.mark.parametrize("how", [True, "stack", "list"])
def test_middleware_runs_for_the_originating_api(how):
    """``True`` reuses the API stack; an explicit stack and a list also run it."""
    stack = DjangoMiddlewareStack([ProofCallMiddleware])
    if how is True:
        api = _api_with_stack(stack)
    elif how == "stack":
        api = BoltAPI(error_formatter=_formatter(stack))
    else:
        api = BoltAPI(error_formatter=_formatter([ProofCallMiddleware]))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.headers.get("x-proof") == "call"


@pytest.mark.parametrize("middleware", [False, None])
def test_false_and_none_run_no_middleware(middleware):
    """``False`` and ``None`` are identical: no middleware runs."""
    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([ProofCallMiddleware])],
        error_formatter=_formatter(middleware),
    )

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert "x-proof" not in response.headers


def test_true_without_an_api_stack_runs_no_middleware():
    """``True`` with no Django middleware of the API runs no middleware."""
    api = BoltAPI(error_formatter=_formatter(True))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert "x-proof" not in response.headers


def test_true_spawns_the_plan_once_and_does_not_mutate_the_stack():
    """The stack is reused, not cloned, and the helper does not bind it."""
    stack = DjangoMiddlewareStack([ProofHookMiddleware])
    stack_instance = stack
    api = _api_with_stack(stack)

    with TestClient(api) as client:
        first = client.get("/nowhere")
        second = client.get("/nowhere")

    assert first.status_code == 404
    assert second.status_code == 404
    assert first.headers.get("x-proof") == "hook"
    assert second.headers.get("x-proof") == "hook"
    # The hook instance is spawned once per stack, not per render.
    assert ProofHookMiddleware.instances == 1
    # The helper built a per-call bound chain and left the stack untouched.
    assert stack_instance.get_response is None
    assert stack_instance._bound_chain is None


def test_true_uses_the_stack_of_a_python_exception_route():
    """A handler error reaches the formatter with the same API context."""
    stack = DjangoMiddlewareStack([ProofCallMiddleware])
    api = _api_with_stack(stack)

    @api.get("/boom")
    async def boom():
        raise ValueError("boom")

    with TestClient(api) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert response.headers.get("x-proof") == "call"
