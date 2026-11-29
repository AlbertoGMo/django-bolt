from __future__ import annotations

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def websocket_auth_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("websocket_auth_server"),
        api_module=app_module("websocket_auth"),
    )
    with project.start() as server:
        yield server


def test_websocket_handshake_auth_and_close(websocket_auth_server):
    server = websocket_auth_server

    with SimpleWebSocketClient(
        server.host,
        server.port,
        "/ws/protected",
        headers={"Authorization": "Bearer secret-token"},
    ) as websocket:
        assert websocket.receive_text() == "authorized"
        websocket.send_text("hello")
        assert websocket.receive_text() == "echo:hello"
        websocket.send_text("bye")
        code, reason = websocket.receive_close()

    assert code == 1000
    assert reason == "done"


def test_websocket_rejects_missing_auth(websocket_auth_server):
    server = websocket_auth_server

    with SimpleWebSocketClient(server.host, server.port, "/ws/protected") as websocket:
        code, reason = websocket.receive_close()

    assert code == 1008
    assert reason == "unauthorized"
