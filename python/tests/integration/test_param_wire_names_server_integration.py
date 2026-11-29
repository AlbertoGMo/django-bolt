"""Path and query type conversion by wire name through the production handlers.

`TestClient` reaches `src/testing.rs` only. These tests run `runbolt` and
reach `src/handler.rs` and the production WebSocket `build_scope`.
"""

from __future__ import annotations

import json

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, attempt_ws_upgrade, create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def param_wire_names_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("param_wire_names"),
        api_module=app_module("param_wire_names"),
    )
    with project.start() as server:
        yield server


def test_runbolt_converts_aliased_path_and_query(param_wire_names_server):
    query_ok = param_wire_names_server.get("/query?p=3")
    query_bad = param_wire_names_server.get("/query?p=abc")
    path_ok = param_wire_names_server.get("/items/5")
    path_bad = param_wire_names_server.get("/items/abc")

    assert query_ok.status_code == 200, query_ok.text
    assert query_ok.json() == {"page": 3, "type": "int"}
    assert query_bad.status_code == 422, query_bad.text
    assert path_ok.status_code == 200, path_ok.text
    assert path_ok.json() == {"item_id": 5, "type": "int"}
    assert path_bad.status_code == 422, path_bad.text


def test_runbolt_websocket_converts_aliased_path_and_query(param_wire_names_server):
    with SimpleWebSocketClient(
        param_wire_names_server.host, param_wire_names_server.port, "/ws/rooms/9?p=3"
    ) as websocket:
        message = json.loads(websocket.receive_text())

    assert message == {"room_id": "int", "page": "int"}


def test_runbolt_websocket_rejects_bad_typed_path_and_query(param_wire_names_server):
    """A bad typed path or query value rejects the upgrade with 400 and names the wire name."""
    query_status, query_body = attempt_ws_upgrade(
        param_wire_names_server.host, param_wire_names_server.port, "/ws/rooms/9?p=abc"
    )
    path_status, path_body = attempt_ws_upgrade(
        param_wire_names_server.host, param_wire_names_server.port, "/ws/rooms/abc?p=3"
    )

    assert "400" in query_status, f"status={query_status!r} body={query_body!r}"
    assert "Query parameter 'p': Invalid integer 'abc'" in query_body, f"body={query_body!r}"
    assert "400" in path_status, f"status={path_status!r} body={path_body!r}"
    assert "Path parameter 'id': Invalid integer 'abc'" in path_body, f"body={path_body!r}"


def test_runbolt_websocket_decodes_path_and_keeps_last_query_value(param_wire_names_server):
    """The handshake reads path and query values as HTTP does.

    `%34%32` converts to an int only after it is decoded. `p=abc&p=3` converts
    only when the last value wins and Bolt checks only that value.
    """
    with SimpleWebSocketClient(
        param_wire_names_server.host, param_wire_names_server.port, "/ws/rooms/%34%32?p=3"
    ) as websocket:
        encoded_path = json.loads(websocket.receive_text())
    with SimpleWebSocketClient(
        param_wire_names_server.host, param_wire_names_server.port, "/ws/rooms/9?p=abc&p=3"
    ) as websocket:
        repeated_key = json.loads(websocket.receive_text())

    assert encoded_path == {"room_id": "int", "page": "int"}
    assert repeated_key == {"room_id": "int", "page": "int"}
