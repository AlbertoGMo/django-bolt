"""Sequence, NewType and constrained parameters through the production handler.

`TestClient` reaches `src/testing.rs` only. These tests run `runbolt` and
reach `src/handler.rs` and `build_scope()` of `bolt-websocket`, which collect
each value of a repeated query key.
"""

from __future__ import annotations

import json

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, attempt_ws_upgrade, create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def param_rich_types_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("param_rich_types"),
        api_module=app_module("param_rich_types"),
    )
    with project.start() as server:
        yield server


def test_runbolt_converts_sequence_newtype_and_constrained_parameters(param_rich_types_server):
    tags = param_rich_types_server.get("/tags?tag=3&tag=1&tag=3")
    bad_tag = param_rich_types_server.get("/tags?tag=1&tag=x")
    user = param_rich_types_server.get("/users/7?page=2")
    bad_user = param_rich_types_server.get("/users/x")
    bad_page = param_rich_types_server.get("/users/7?page=0")

    assert tags.status_code == 200, tags.text
    assert tags.json() == {"tag": [1, 3], "type": "set"}
    assert bad_tag.status_code == 422, bad_tag.text
    assert user.status_code == 200, user.text
    assert user.json() == {"user_id": 7, "type": "int", "page": 2}
    assert bad_user.status_code == 422, bad_user.text
    assert bad_page.status_code == 422, bad_page.text


def test_runbolt_gives_a_websocket_sequence_parameter_each_value(param_rich_types_server):
    with SimpleWebSocketClient(
        param_rich_types_server.host, param_rich_types_server.port, "/ws/tags?tag=3&tag=1&tag=3"
    ) as websocket:
        response = json.loads(websocket.receive_text())

    assert response == {"tag": [3, 1, 3]}


def test_runbolt_rejects_an_oversized_earlier_value_of_a_websocket_sequence_key(param_rich_types_server):
    oversized = "1" * 9000  # over the default 8192-byte limit

    status_line, body = attempt_ws_upgrade(
        param_rich_types_server.host, param_rich_types_server.port, f"/ws/tags?tag={oversized}&tag=1"
    )

    assert "400" in status_line, f"status={status_line!r} body={body!r}"
    assert "Parameter too long" in body, f"body={body!r}"
