"""Handler-owned response annotations and OpenAPI response bodies."""

from __future__ import annotations

import msgspec

from django_bolt import APIView, BoltAPI, HTMLResponse, PlainTextResponse, RedirectResponse, Router, ViewSet
from django_bolt import ResponseSpec as TopLevelResponseSpec
from django_bolt.openapi import ResponseSpec
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.responses import JSONResponse
from django_bolt.shortcuts import render
from django_bolt.testing import TestClient


class Item(msgspec.Struct):
    name: str


class ErrorOut(msgspec.Struct):
    detail: str


def _spec(api: BoltAPI) -> dict:
    return SchemaGenerator(api, api._openapi_config).generate().to_schema()


def _responses(api: BoltAPI, path: str, method: str = "get") -> dict:
    return _spec(api)["paths"][path][method]["responses"]


def test_response_spec_is_available_from_both_import_paths():
    assert TopLevelResponseSpec is ResponseSpec


def test_render_annotation_documents_html_string():
    api = BoltAPI()

    @api.get("/")
    async def home_page(request) -> HTMLResponse:
        return render(request, "test_dashboard.html", {"title": "Dashboard"})

    api._register_openapi_routes()
    with TestClient(api) as client:
        response = client.get("/")
        body = client.get("/docs/openapi.json").json()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert body["paths"]["/"]["get"]["responses"]["200"] == {
        "description": "Successful response",
        "content": {"text/html": {"schema": {"type": "string"}}},
    }
    assert "HTMLResponse" not in str(body)


def test_unannotated_render_has_no_json_guess():
    api = BoltAPI()

    @api.get("/faq")
    async def faq(request):
        return render(request, "test_dashboard.html", {"title": "FAQ"})

    api._register_openapi_routes()
    with TestClient(api) as client:
        response = client.get("/faq")
        body = client.get("/docs/openapi.json").json()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert body["paths"]["/faq"]["get"]["responses"]["200"] == {"description": "Successful response"}


def test_body_annotations_set_the_media_type():
    api = BoltAPI()

    @api.get("/text")
    async def text() -> str:
        return "hello"

    @api.get("/blob")
    async def blob() -> bytes:
        return b"binary"

    responses = _spec(api)["paths"]
    assert responses["/text"]["get"]["responses"]["200"]["content"] == {"text/plain": {"schema": {"type": "string"}}}
    assert responses["/blob"]["get"]["responses"]["200"]["content"] == {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
    }


def test_response_class_maps_to_wire_media_type_not_component_name():
    api = BoltAPI()

    @api.get("/plain")
    async def plain() -> PlainTextResponse:
        return PlainTextResponse("hello")

    assert _responses(api, "/plain")["200"]["content"] == {"text/plain": {"schema": {"type": "string"}}}
    assert "PlainTextResponse" not in str(_spec(api))


def test_explicit_responses_are_openapi_only():
    api = BoltAPI()

    @api.get(
        "/items/{item_id}",
        validate_response=True,
        responses={
            404: ErrorOut,
            409: ResponseSpec(schema=str, media_type="text/plain", description="Conflict"),
        },
    )
    async def get_item(item_id: int) -> Item:
        if item_id == 0:
            return JSONResponse({"detail": "missing"}, status_code=404)
        if item_id == 1:
            return PlainTextResponse("conflict", status_code=409)
        return {"name": "ok"}

    responses = _responses(api, "/items/{item_id}")
    assert responses["200"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}}
    assert responses["404"]["description"] == "Not Found"
    assert responses["404"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}}}
    assert responses["409"] == {
        "description": "Conflict",
        "content": {"text/plain": {"schema": {"type": "string"}}},
    }

    with TestClient(api) as client:
        missing = client.get("/items/0")
        conflict = client.get("/items/1")
        ok = client.get("/items/2")

    assert missing.status_code == 404
    assert missing.json() == {"detail": "missing"}
    assert conflict.status_code == 409
    assert conflict.text == "conflict"
    assert ok.status_code == 200
    assert ok.json() == {"name": "ok"}


def test_router_responses_are_documented():
    api = BoltAPI()
    router = Router()

    @router.get("/items/{item_id}", responses={404: ErrorOut})
    async def get_item(item_id: int) -> Item:
        return {"name": "ok"}

    api.include_router(router)
    responses = _responses(api, "/items/{item_id}")

    assert responses["200"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}}
    assert responses["404"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}}}


def test_api_view_responses_are_documented():
    api = BoltAPI()

    @api.view("/things", responses={404: ErrorOut})
    class ThingView(APIView):
        async def get(self) -> Item:
            return {"name": "ok"}

    responses = _responses(api, "/things")
    assert responses["404"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}}}


def test_viewset_responses_are_documented():
    api = BoltAPI()

    @api.viewset("/things", responses={404: ErrorOut})
    class ThingViewSet(ViewSet):
        async def list(self) -> list[Item]:
            return [Item(name="ok")]

    responses = _responses(api, "/things")
    assert responses["404"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}}}


def test_native_responses_are_never_validated():
    api = BoltAPI()

    @api.get("/native", validate_response=True)
    async def native() -> Item:
        return JSONResponse({"not": "the declared body"})

    @api.get("/bare", validate_response=True)
    async def bare() -> Item:
        return {"name": 1}

    @api.get("/redirect", validate_response=True)
    async def redirect() -> Item:
        return RedirectResponse("/target", status_code=302)

    with TestClient(api) as client:
        assert client.get("/native").json() == {"not": "the declared body"}
        assert client.get("/bare").status_code == 500
        redirect_response = client.get("/redirect", follow_redirects=False)
        assert redirect_response.status_code == 302
        assert redirect_response.headers["location"] == "/target"
