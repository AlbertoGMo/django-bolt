"""
Subprocess-based integration tests for token revocation.

Spins up a real ``runbolt`` server, hits it with httpx, and verifies that
revoking a JTI causes the auth pipeline to reject subsequent requests.
Complements the in-process TestClient suite (`test_revocation_e2e.py`):

- TestClient suite covers fine-grained wiring (sync vs async dispatch,
  multi-backend isolation, handler call counts) — fast, in-process.
- This suite validates the same behavior over real HTTP, including
  startup wiring (auth backend metadata flowing through the dispatch
  pipeline) and TCP-level request handling.
"""

from __future__ import annotations

import time

import jwt
import pytest

from .apps import app_module
from .apps.revocation import SECRET
from .helpers import create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def revocation_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("revocation_server"),
        api_module=app_module("revocation"),
    )
    with project.start() as server:
        yield server


def test_revoked_token_is_rejected_by_real_server(revocation_server):
    """Headline integration: real runbolt, real TCP, real revocation flow.

    1. POST /login → 200, returns a JWT.
    2. GET /protected with that token → 200.
    3. POST /logout with that token → 200, server revokes the JTI.
    4. GET /protected with the same token → 401.

    Verifies the auth metadata wiring (backends → middleware_meta →
    `meta["_revocation_handlers"]` → dispatch hook) is set up at server
    startup and that the dispatch hook actually rejects revoked tokens.
    """
    server = revocation_server
    login = server.request("POST", "/login")
    assert login.status_code == 200, login.text
    token = login.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    first = server.get("/protected", headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["ok"] is True

    logout = server.request("POST", "/logout", headers=headers)
    assert logout.status_code == 200, logout.text

    second = server.get("/protected", headers=headers)
    assert second.status_code == 401, second.text


def test_token_without_jti_rejected_by_real_server(revocation_server):
    """When ``revocation_store=`` is configured, ``require_jti`` is
    auto-enabled — a token without a ``jti`` claim must be rejected
    even on the very first request."""
    server = revocation_server
    # Issue a token without a jti claim — bypasses the /login helper.
    now = int(time.time())
    token_without_jti = jwt.encode(
        {
            "sub": "1",
            "iat": now,
            "exp": now + 3600,
            "is_staff": False,
            "is_superuser": False,
            "username": "subject",
        },
        SECRET,
        algorithm="HS256",
    )

    response = server.get(
        "/protected",
        headers={"Authorization": f"Bearer {token_without_jti}"},
    )

    assert response.status_code == 401, response.text


def test_unrevoked_token_works_across_many_requests(revocation_server):
    """A token that was never revoked must keep working across many
    requests — locks in that the dispatch hook doesn't accidentally
    invalidate valid tokens (e.g., via a stale per-request side
    effect)."""
    server = revocation_server
    token = server.request("POST", "/login").json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    for i in range(10):
        response = server.get("/protected", headers=headers)
        assert response.status_code == 200, f"request {i}: {response.text}"
