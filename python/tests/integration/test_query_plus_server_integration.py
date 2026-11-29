"""Query-string decoding through the production handlers.

`TestClient` reaches `src/testing.rs` only. These tests run `runbolt` and
reach `src/handler.rs` and the production WebSocket `build_scope`.
"""

from __future__ import annotations

import json

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, create_server_project

pytestmark = pytest.mark.server_integration


@pytest.fixture(scope="module")
def query_plus_server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("query_plus"),
        api_module=app_module("query_plus"),
    )
    with project.start() as server:
        yield server


def test_runbolt_decodes_plus_in_query_as_space(query_plus_server):
    plus = query_plus_server.get("/search?q=hello+world%2B1")
    params = query_plus_server.get("/search", params={"q": "x y"})
    path = query_plus_server.get("/items/a+b")

    assert plus.status_code == 200, plus.text
    assert plus.json() == {"q": "hello world+1"}
    assert params.status_code == 200, params.text
    assert params.json() == {"q": "x y"}
    assert path.status_code == 200, path.text
    assert path.json() == {"name": "a+b"}


def test_runbolt_query_matches_django_and_urls_keep_the_query(query_plus_server):
    query = "q=a+%FF&tag=a%2Bb&text=a%26b%3Dc&=v&flag"

    response = query_plus_server.get(f"/echo?{query}")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "query": {"q": "a \ufffd", "tag": "a+b", "text": "a&b=c", "": "v", "flag": ""},
        "full_path": f"/echo?{query}",
        "query_string": query,
    }


def test_runbolt_websocket_decodes_query_as_django(query_plus_server):
    with SimpleWebSocketClient(
        query_plus_server.host, query_plus_server.port, "/ws/search?q=hello+world%2B1%FF&flag"
    ) as websocket:
        message = json.loads(websocket.receive_text())

    assert message == {"q": "hello world+1\ufffd", "flag": ""}
