"""Integration tests for typed header and cookie values over real TCP.

These exercise the production request path in `src/handler.rs` (async and
sync dispatch) and the production WebSocket upgrade in
`crates/bolt-websocket/src/handler.rs::build_scope`. The in-process clients
reach only `src/testing.rs`.
"""

from __future__ import annotations

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, attempt_ws_upgrade, create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def typed_header_cookie_server(tmp_path_factory):
    """Share one stateless runbolt server across these checks."""
    project = create_server_project(
        tmp_path_factory.mktemp("typed_header_cookie_server"),
        api_module=app_module("typed_header_cookie"),
    )
    with project.start() as server:
        yield server


@pytest.mark.parametrize("path", ["/typed/async", "/typed/sync"])
def test_http_typed_header_and_cookie(typed_header_cookie_server, path):
    """Typed values arrive as ints, and bad values give 422 naming the source."""
    server = typed_header_cookie_server
    response = server.get(path, headers={"X-Count": "5", "Cookie": "page=3"})
    assert response.status_code == 200, response.text
    assert response.json() == {"x_count": 5, "page": 3, "types": ["int", "int"]}

    response = server.get(path, headers={"X-Count": "abc"})
    assert response.status_code == 422, response.text
    assert "Header 'x-count'" in response.json()["detail"]

    response = server.get(path, headers={"X-Count": "1", "Cookie": "page=last"})
    assert response.status_code == 422, response.text
    assert "Cookie 'page'" in response.json()["detail"]


def test_websocket_typed_header_and_cookie(typed_header_cookie_server):
    """Typed values arrive as ints, and bad values reject the upgrade with 400."""
    server = typed_header_cookie_server
    headers = {"X-Count": "5", "Cookie": "page=3"}
    with SimpleWebSocketClient(server.host, server.port, "/ws/typed", headers=headers) as websocket:
        assert websocket.receive_text() == "int:5 int:3"

    status_line, body = attempt_ws_upgrade(server.host, server.port, "/ws/typed", headers={"X-Count": "abc"})
    assert "400" in status_line, f"status={status_line!r} body={body!r}"
    assert "Header 'x-count'" in body, f"body={body!r}"

    status_line, body = attempt_ws_upgrade(
        server.host, server.port, "/ws/typed", headers={"X-Count": "1", "Cookie": "page=last"}
    )
    assert "400" in status_line, f"status={status_line!r} body={body!r}"
    assert "Cookie 'page'" in body, f"body={body!r}"


def test_a_cookie_is_read_as_django_reads_it(typed_header_cookie_server):
    """A quoted cookie loses its quotes, and spaces around `=` do not count."""
    server = typed_header_cookie_server
    for cookie in ['page="7"', "theme=dark;  page = 7"]:
        response = server.get("/typed/async", headers={"X-Count": "5", "Cookie": cookie})
        assert response.status_code == 200, response.text
        assert response.json()["page"] == 7

        headers = {"X-Count": "5", "Cookie": cookie}
        with SimpleWebSocketClient(server.host, server.port, "/ws/typed", headers=headers) as websocket:
            assert websocket.receive_text() == "int:5 int:7"


def test_repeated_cookie_lines_are_read_as_django_reads_them(typed_header_cookie_server):
    """Django joins the `Cookie` lines of a request with "; ", so each line counts."""
    server = typed_header_cookie_server
    lines = ["theme=dark", "page=7", "lang=en"]

    response = server.get("/typed/async", headers=[("X-Count", "5"), *(("Cookie", line) for line in lines)])
    assert response.status_code == 200, response.text
    assert response.json()["page"] == 7

    # Header names are not case-sensitive, so these three keys send three `Cookie` lines.
    headers = {"X-Count": "5", "Cookie": lines[0], "cookie": lines[1], "COOKIE": lines[2]}
    with SimpleWebSocketClient(server.host, server.port, "/ws/typed", headers=headers) as websocket:
        assert websocket.receive_text() == "int:5 int:7"
