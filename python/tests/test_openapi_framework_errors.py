"""Framework error statuses and bodies in the OpenAPI schema."""

from __future__ import annotations

from typing import Annotated

import msgspec
import pytest
from openapi_spec_validator import validate

from django_bolt import APIView, BoltAPI, HTMLResponse, ResponseSpec, Router, ViewSet
from django_bolt.auth import APIKeyAuthentication
from django_bolt.auth.guards import AllowAny, IsAuthenticated, Requires
from django_bolt.datastructures import UploadFile
from django_bolt.error_handlers import BoltError, error_schema, problem_details
from django_bolt.middleware import rate_limit
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi.schema_generator import OpenAPIStrictError, SchemaGenerator
from django_bolt.params import File, Form
from django_bolt.responses import PlainTextResponse, Response
from django_bolt.websocket.types import WebSocket


class UserModel(msgspec.Struct):
    id: int
    username: str


class ItemIn(msgspec.Struct):
    name: str


class Item(msgspec.Struct):
    id: int
    name: str


class ApiError(msgspec.Struct):
    code: str
    message: str


class AdminDenied(msgspec.Struct):
    reason: str


class Rejected(msgspec.Struct):
    reason: str


@error_schema(ApiError, media_type="application/vnd.error+json")
def vendor_error(error: BoltError, request) -> Response:
    return Response(
        {"code": error.kind, "message": error.detail},
        status_code=error.status,
        media_type="application/vnd.error+json",
    )


@error_schema(ApiError)
def json_error(error: BoltError, request) -> Response:
    return Response({"code": error.kind, "message": error.detail}, status_code=error.status)


@error_schema(
    {
        "json": ApiError,
        "html": ResponseSpec(str, media_type="text/html"),
    }
)
def conditional_error(error: BoltError, request) -> Response:
    return Response({"code": error.kind, "message": error.detail}, status_code=error.status)


@error_schema(ResponseSpec(str, media_type="text/html"))
def html_single_error(error: BoltError, request) -> Response:
    return Response("<p>error</p>", status_code=error.status, media_type="text/html")


@error_schema({"html": ResponseSpec(str, media_type="text/html")})
def html_only_error(error: BoltError, request) -> Response:
    return Response("<p>error</p>", status_code=error.status, media_type="text/html")


def plain_error(error: BoltError, request) -> PlainTextResponse:
    return PlainTextResponse(error.detail, status_code=error.status)


DETAIL_SCHEMA = {
    "type": "object",
    "properties": {"detail": {"type": "string"}},
    "required": ["detail"],
}
RETRY_SCHEMA = {
    "type": "object",
    "properties": {
        "detail": {"type": "string"},
        "retry_after": {"type": "integer"},
    },
    "required": ["detail", "retry_after"],
}
PROBLEM_CONTENT = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}}


def _api(*, formatter=None, strict: bool = False, include_errors: bool = True) -> BoltAPI:
    return BoltAPI(
        error_formatter=formatter,
        openapi_config=OpenAPIConfig(
            title="Framework errors",
            version="1.0.0",
            strict=strict,
            include_error_responses=include_errors,
        ),
    )


def _spec(api: BoltAPI) -> dict:
    spec = SchemaGenerator(api, api._openapi_config).generate().to_schema()
    validate(spec)
    return spec


def _responses(api: BoltAPI, path: str, method: str = "get") -> dict:
    return _spec(api)["paths"][path][method]["responses"]


def test_is_authenticated_documents_401_but_not_403():
    api = _api()

    @api.get("/me", guards=[IsAuthenticated()])
    async def me() -> UserModel:
        return UserModel(id=1, username="john")

    responses = _responses(api, "/me")

    assert set(responses) == {"200", "401"}
    assert responses["401"]["content"] == {"application/json": {"schema": DETAIL_SCHEMA}}


def test_requires_documents_401_and_403():
    api = _api()

    @api.get("/secure", guards=[Requires("role", "admin")])
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    responses = _responses(api, "/secure")

    assert set(responses) == {"200", "401", "403"}
    assert responses["401"]["content"] == {"application/json": {"schema": DETAIL_SCHEMA}}
    assert responses["403"]["content"] == {"application/json": {"schema": DETAIL_SCHEMA}}


def test_allow_any_adds_no_framework_errors():
    api = _api()

    @api.get("/public", guards=[AllowAny()])
    async def public() -> UserModel:
        return UserModel(id=1, username="john")

    assert set(_responses(api, "/public")) == {"200"}


def test_plain_route_adds_no_framework_errors():
    api = _api()

    @api.get("/ok")
    async def ok() -> str:
        return "ok"

    assert set(_responses(api, "/ok")) == {"200"}


def test_auth_backend_alone_adds_no_framework_errors():
    api = _api()

    @api.get("/key", auth=[APIKeyAuthentication(api_keys={"secret"})])
    async def key() -> UserModel:
        return UserModel(id=1, username="john")

    assert set(_responses(api, "/key")) == {"200"}


def test_form_and_file_parameters_document_422():
    api = _api()

    @api.post("/form")
    async def submit(name: Annotated[str, Form()]) -> Item:
        return Item(id=1, name=name)

    @api.post("/upload")
    async def upload(document: Annotated[UploadFile, File()]) -> Item:
        return Item(id=1, name=document.name)

    assert "422" in _responses(api, "/form", "post")
    assert "422" in _responses(api, "/upload", "post")


def test_websocket_keeps_its_own_error_statuses():
    api = _api()

    @api.websocket("/live", guards=[Requires("role", "admin")])
    async def live(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.close()

    responses = _responses(api, "/live")

    assert set(responses) == {"101", "400", "403"}


def test_rate_limit_documents_429():
    api = _api()

    @api.get("/limited")
    @rate_limit(rps=5)
    async def limited() -> str:
        return "ok"

    responses = _responses(api, "/limited")

    assert responses["429"]["content"] == {"application/json": {"schema": RETRY_SCHEMA}}


def test_body_route_documents_422():
    api = _api()

    @api.post("/items")
    async def create_item(data: ItemIn) -> Item:
        return Item(id=1, name=data.name)

    responses = _responses(api, "/items", "post")

    assert responses["422"]["content"]["application/json"]["schema"]["required"] == ["detail"]


def test_problem_details_applies_to_every_framework_error():
    api = _api(formatter=problem_details)

    @api.post("/items", guards=[Requires("role", "admin")])
    @rate_limit(rps=5)
    async def create_item(data: ItemIn) -> Item:
        return Item(id=1, name=data.name)

    responses = _responses(api, "/items", "post")

    assert set(responses) == {"200", "401", "403", "422", "429"}
    for status in ("401", "403", "422", "429"):
        assert responses[status]["content"] == PROBLEM_CONTENT


def test_handler_description_wins_and_bodies_merge():
    api = _api(formatter=vendor_error)

    @api.get(
        "/secure",
        guards=[Requires("role", "admin")],
        responses={403: ResponseSpec(schema=AdminDenied, description="Admin role required")},
    )
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/secure")["403"]

    assert response["description"] == "Admin role required"
    assert response["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/AdminDenied"}},
        "application/vnd.error+json": {"schema": {"$ref": "#/components/schemas/ApiError"}},
    }


def test_handler_response_merges_with_the_error_body_at_the_same_media_type():
    api = _api(formatter=json_error)

    @api.get(
        "/secure",
        guards=[Requires("role", "admin")],
        responses={403: ResponseSpec(AdminDenied, description="Admin role required")},
    )
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/secure")["403"]

    assert response["description"] == "Admin role required"
    assert response["content"] == {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/AdminDenied"},
                    {"$ref": "#/components/schemas/ApiError"},
                ]
            }
        }
    }


def test_handler_description_wins_without_a_handler_body():
    api = _api(formatter=json_error)

    @api.get(
        "/secure",
        guards=[Requires("role", "admin")],
        responses={403: ResponseSpec(description="Admin role required")},
    )
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/secure")["403"]

    assert response["description"] == "Admin role required"
    assert response["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}}


def test_named_error_bodies_are_selected_per_route():
    api = _api(formatter=conditional_error)

    @api.get("/api", error_body="json", guards=[Requires("role", "admin")])
    async def api_user() -> UserModel:
        return UserModel(id=1, username="john")

    @api.get("/page", error_body="html", guards=[Requires("role", "admin")], response_class=HTMLResponse)
    async def page() -> HTMLResponse:
        return HTMLResponse("<p>ok</p>")

    api_responses = _responses(api, "/api")
    page_responses = _responses(api, "/page")

    assert api_responses["403"]["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}
    }
    assert page_responses["403"]["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_router_selects_the_error_body():
    api = _api(formatter=conditional_error)
    router = Router()

    @router.get(
        "/page",
        error_body="html",
        guards=[Requires("role", "admin")],
        response_class=HTMLResponse,
    )
    async def page() -> HTMLResponse:
        return HTMLResponse("<p>ok</p>")

    api.include_router(router)

    assert _responses(api, "/page")["403"]["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_api_view_selects_the_error_body():
    api = _api(formatter=conditional_error)

    @api.view(
        "/page",
        error_body="html",
        guards=[Requires("role", "admin")],
    )
    class PageView(APIView):
        async def get(self) -> HTMLResponse:
            return HTMLResponse("<p>ok</p>")

    assert _responses(api, "/page")["403"]["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_viewset_selects_the_error_body():
    api = _api(formatter=conditional_error)

    @api.viewset("/pages", error_body="html", guards=[Requires("role", "admin")])
    class PageViewSet(ViewSet):
        async def list(self) -> HTMLResponse:
            return HTMLResponse("<p>ok</p>")

    assert _responses(api, "/pages")["403"]["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_named_error_bodies_default_to_json():
    api = _api(formatter=conditional_error)

    @api.get("/plain", guards=[Requires("role", "admin")])
    async def plain() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/plain")["403"]

    assert response["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}}


def test_single_error_schema_still_documents_every_framework_error():
    api = _api(formatter=vendor_error)

    @api.get("/secure", guards=[Requires("role", "admin")])
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    responses = _responses(api, "/secure")

    for status in ("401", "403"):
        assert responses[status]["content"] == {
            "application/vnd.error+json": {"schema": {"$ref": "#/components/schemas/ApiError"}}
        }


def test_single_response_spec_declaration_selects_the_media_type():
    api = _api(formatter=html_single_error)

    @api.get("/html", guards=[IsAuthenticated()])
    async def html_page() -> UserModel:
        return UserModel(id=1, username="john")

    assert _responses(api, "/html")["401"]["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_formatter_without_error_schema_documents_no_content():
    api = _api(formatter=plain_error)

    @api.get("/secure", guards=[Requires("role", "admin")])
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    responses = _responses(api, "/secure")

    assert responses["401"] == {"description": "Unauthorized - Authentication required"}
    assert responses["403"] == {"description": "Forbidden - Permission denied"}


def test_strict_mode_reports_a_formatter_without_error_schema():
    api = _api(formatter=plain_error, strict=True)

    @api.get("/secure", guards=[Requires("role", "admin")])
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    with pytest.raises(OpenAPIStrictError, match="framework error responses have no body schema"):
        _spec(api)


def test_strict_diagnostics_are_lazy_generic_and_reported_once():
    api = _api(formatter=plain_error, strict=True)

    @api.get("/one", guards=[Requires("role", "admin")])
    async def one() -> UserModel:
        return UserModel(id=1, username="john")

    @api.get("/two", guards=[IsAuthenticated()])
    async def two() -> UserModel:
        return UserModel(id=1, username="john")

    with pytest.raises(OpenAPIStrictError) as exc_info:
        _spec(api)

    message = str(exc_info.value)
    assert message.count("plain_error has no error_schema") == 1
    assert "FastAPI" not in message
    assert "Pydantic" not in message


def test_error_schema_rejects_an_empty_named_body_mapping():
    with pytest.raises(ValueError, match="at least one named body"):
        error_schema({})


def test_error_schema_rejects_an_empty_body_name():
    with pytest.raises(ValueError, match="non-empty strings"):
        error_schema({"": ApiError})


def test_missing_named_body_is_reported_in_strict_mode():
    api = _api(formatter=html_only_error, strict=True)

    @api.get("/secure", guards=[Requires("role", "admin")])
    async def admin() -> UserModel:
        return UserModel(id=1, username="john")

    with pytest.raises(OpenAPIStrictError, match="has no error body 'json'"):
        _spec(api)


def test_missing_named_body_documents_the_declared_body_without_strict_mode():
    api = _api(formatter=html_only_error)

    @api.get("/page", guards=[Requires("role", "admin")])
    async def page() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/page")["403"]

    assert response["content"] == {"text/html": {"schema": {"type": "string"}}}


def test_unknown_selected_body_documents_all_declared_bodies_without_strict_mode():
    api = _api(formatter=conditional_error)

    @api.get("/api", error_body="xml", guards=[Requires("role", "admin")])
    async def api_user() -> UserModel:
        return UserModel(id=1, username="john")

    response = _responses(api, "/api")["403"]

    assert response["content"] == {
        "application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}},
        "text/html": {"schema": {"type": "string"}},
    }


def test_unknown_selected_body_is_reported_in_strict_mode():
    api = _api(formatter=conditional_error, strict=True)

    @api.get("/api", error_body="xml", guards=[Requires("role", "admin")])
    async def api_user() -> UserModel:
        return UserModel(id=1, username="john")

    with pytest.raises(OpenAPIStrictError, match="has no error body 'xml'"):
        _spec(api)


def test_include_error_responses_false_removes_framework_entries():
    api = _api(include_errors=False)

    @api.post("/items", guards=[Requires("role", "admin")], responses={422: Rejected})
    async def create_item(data: ItemIn) -> Item:
        return Item(id=1, name=data.name)

    responses = _responses(api, "/items", "post")

    assert set(responses) == {"200", "422"}
    assert responses["422"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/Rejected"}}}
