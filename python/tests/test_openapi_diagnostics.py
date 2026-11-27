from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from django_bolt import BoltAPI, Depends
from django_bolt.openapi import OpenAPIConfig, SwaggerRenderPlugin
from django_bolt.openapi.diagnostics import OpenAPISchemaError, assert_json_safe
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.testing import TestClient


@dataclass(frozen=True)
class ForeignDepends:
    dependency: Callable[..., Any]


@dataclass(frozen=True)
class Options:
    mode: str = "classic"


def dependency() -> int:
    return 1


def api_with_bad_default() -> BoltAPI:
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Diagnostics", version="1", path="/docs"))

    @api.get("/games/{game_slug}")
    async def game_play(game_slug: str, game_type: int = ForeignDepends(dependency)):
        return {"game_slug": game_slug}

    return api


def test_openapi_reports_unsupported_parameter_default_with_route_context():
    with pytest.raises(OpenAPISchemaError) as exc_info:
        SchemaGenerator(api_with_bad_default(), OpenAPIConfig(title="Diagnostics", version="1")).generate()

    message = str(exc_info.value)
    assert "game_play" in message
    assert "GET /games/{game_slug}" in message
    assert "parameter 'game_type'" in message
    assert "source=query" in message
    assert "schema.default.dependency" in message
    assert "function" in message


def test_incompatible_default_does_not_change_request_handling():
    with TestClient(api_with_bad_default()) as client:
        response = client.get("/games/chess")

    assert response.status_code == 200
    assert response.json() == {"game_slug": "chess"}


@pytest.mark.parametrize(
    ("url", "prefix"),
    [
        ("/docs", "Failed to render OpenAPI UI"),
        ("/docs/openapi.json", "Failed to generate OpenAPI JSON schema"),
    ],
)
def test_docs_endpoints_report_route_context(url: str, prefix: str, caplog: pytest.LogCaptureFixture):
    api = api_with_bad_default()
    api._register_openapi_routes()

    with caplog.at_level(logging.ERROR), TestClient(api) as client:
        response = client.get(url)

    message = "".join(record.getMessage() for record in caplog.records)
    assert response.status_code == 500
    assert prefix in message
    assert "GET /games/{game_slug}" in message
    assert "parameter 'game_type'" in message
    assert "source=query" in message


def test_bolt_depends_is_not_reported_as_unsupported_default():
    api = BoltAPI()

    @api.get("/items")
    async def items(value: int = Depends(dependency)):
        return {"value": value}

    schema = SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate().to_schema()

    assert "/items" in schema["paths"]


def test_json_safe_defaults_are_unchanged():
    api = BoltAPI()

    @api.get("/items")
    async def items(mode: str = "classic", page: int = 1):
        return {"mode": mode, "page": page}

    schema = SchemaGenerator(api, OpenAPIConfig(title="Diagnostics", version="1")).generate().to_schema()
    parameters = schema["paths"]["/items"]["get"]["parameters"]
    defaults = {parameter["name"]: parameter["schema"].get("default") for parameter in parameters}

    assert defaults == {"mode": "classic", "page": 1}


def test_json_safe_dataclass_default_is_accepted():
    assert assert_json_safe(Options()) is None


def test_openapi_render_json_reports_schema_path():
    schema = {
        "openapi": "3.1.0",
        "info": {"title": "Diagnostics", "version": "1"},
        "paths": {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "value",
                            "in": "query",
                            "schema": {"default": {"dependency": lambda: None}},
                        }
                    ]
                }
            }
        },
    }

    with pytest.raises(OpenAPISchemaError) as exc_info:
        SwaggerRenderPlugin().render_json(schema)

    message = str(exc_info.value)
    assert "$.paths['/items'].get.parameters[0].schema.default.dependency" in message
    assert "function" in message
