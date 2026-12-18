"""BoltAPI(error_formatter=...): one hook formats every error that the framework builds.

The errors come from the Rust core (guards, routing, parameter coercion, rate
limits, payload limits) and from Python (validation, HTTPException, unhandled
exceptions). Each test checks the HTTP response that a client gets.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import sys
import threading
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

import msgspec
import pytest
from bolt_mcp import MCP, mount_mcp
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import DisallowedHost, PermissionDenied
from django.core.management.base import CommandError
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import get_script_prefix
from django.utils.deprecation import MiddlewareMixin
from django.utils.safestring import SafeString
from msgspec import Meta

from django_bolt import BoltAPI, UploadFile
from django_bolt.api import _error_middleware_key, _wire_from_error_parts
from django_bolt.auth import AllowAny, APIKeyAuthentication, IsAuthenticated, JWTAuthentication
from django_bolt.concurrency import in_lane_mode
from django_bolt.error_handlers import BoltError, _response_parts, problem_details
from django_bolt.exceptions import HTTPException, RequestValidationError, ResponseValidationError
from django_bolt.management.commands.runbolt import Command
from django_bolt.middleware import BaseMiddleware, DjangoMiddleware, DjangoMiddlewareStack, rate_limit, skip_middleware
from django_bolt.param_functions import File, Form
from django_bolt.responses import HTML, JSON, FileResponse, PlainText, Redirect, Response
from django_bolt.serializers import Serializer
from django_bolt.testing import TestClient

from .test_exception_log_policy import _allow_file_paths
from .test_models import Article


class Body(Serializer):
    n: Annotated[int, Meta(ge=1)]


class Item(msgspec.Struct):
    id: int


def _record(error: BoltError, request) -> JSON:
    """Return every field of the error, so a test can check what the hook gets."""
    return JSON(
        {
            "status": error.status,
            "kind": error.kind,
            "detail": error.detail,
            "errors": error.errors,
            "headers": error.headers,
            "extra": error.extra,
            "exception": type(error.exception).__name__ if error.exception is not None else None,
            "method": request.method,
            "path": request.path,
            "probe": request.headers.get("x-probe"),
        },
        status_code=error.status,
    )


def _routes(api: BoltAPI) -> BoltAPI:
    @api.get("/items/{item_id}", guards=[AllowAny()])
    async def item(item_id: UUID) -> dict:
        return {}

    @api.get("/search", guards=[AllowAny()])
    async def search(limit: int) -> dict:
        return {}

    @api.get("/private", guards=[IsAuthenticated()])
    async def private() -> dict:
        return {}

    @api.get("/limited", guards=[AllowAny()])
    @rate_limit(rps=1, burst=1)
    async def limited() -> dict:
        return {}

    @api.post("/body", guards=[AllowAny()])
    async def body(body: Body) -> dict:
        return {}

    @api.post("/form", guards=[AllowAny()])
    async def form(age: Annotated[int, Form()]) -> dict:
        return {}

    @api.get("/conflict")
    async def conflict() -> dict:
        raise HTTPException(409, "Already exists", headers={"X-Reason": "dup"}, extra={"id": 3})

    @api.get("/conflict-sync")
    def conflict_sync() -> dict:
        raise HTTPException(409, "Already exists", extra={"id": 4})

    @api.get("/crash")
    async def crash() -> dict:
        raise RuntimeError("boom")

    @api.get("/crash-sync")
    def crash_sync() -> dict:
        raise RuntimeError("boom")

    @api.get("/bad-response")
    async def bad_response() -> Item:
        return {"id": "not-an-int"}

    return api


@pytest.fixture
def recorded():
    with TestClient(_routes(BoltAPI(error_formatter=_record)), raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def problems():
    with TestClient(_routes(BoltAPI(error_formatter=problem_details))) as client:
        yield client


# --- Errors that the Rust core builds -------------------------------------


def test_guard_401_reaches_the_formatter_with_its_challenge(recorded):
    response = recorded.get("/private", headers={"X-Probe": "p1"})
    assert response.status_code == 401
    data = response.json()
    assert data["kind"] == "not_authenticated"
    assert data["detail"] == "Authentication required"
    assert data["headers"] == {"www-authenticate": "Bearer"}
    assert data["method"] == "GET"
    assert data["path"] == "/private"
    assert data["probe"] == "p1"
    assert data["exception"] is None
    # The error headers stay on the response that the formatter returns.
    assert response.headers["www-authenticate"] == "Bearer"


def test_route_miss_404_reaches_the_formatter(recorded):
    response = recorded.get("/nowhere")
    assert response.status_code == 404
    data = response.json()
    assert (data["kind"], data["detail"], data["path"]) == ("not_found", "Not Found", "/nowhere")


def test_invalid_host_400_reaches_the_formatter(recorded):
    response = recorded.get("/conflict", headers={"Host": "user@example.com", "X-Probe": "p2"})
    assert response.status_code == 400
    data = response.json()
    assert (data["kind"], data["detail"], data["probe"]) == ("invalid_host", "Invalid Host header", "p2")
    assert data["exception"] is None


def test_path_coercion_422_gives_structured_errors(recorded):
    response = recorded.get("/items/not-a-uuid")
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    assert data["detail"] == "Request validation failed"
    [error] = data["errors"]
    assert error["loc"] == ["path", "item_id"]
    assert error["type"] == "validation_error"
    assert "UUID" in error["msg"]


def test_query_coercion_422_gives_structured_errors(recorded):
    response = recorded.get("/search?limit=abc")
    assert response.status_code == 422
    [error] = response.json()["errors"]
    assert error["loc"] == ["query", "limit"]


def test_form_coercion_422_gives_structured_errors(recorded):
    response = recorded.post("/form", data={"age": "old"})
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    # Rust coerces the form value, so no Python exception made this error.
    assert data["exception"] is None
    [error] = data["errors"]
    assert error["loc"] == ["body", "age"]


def test_rate_limit_429_keeps_retry_after(recorded):
    assert recorded.get("/limited").status_code == 200
    response = recorded.get("/limited")
    assert response.status_code == 429
    data = response.json()
    assert data["kind"] == "rate_limited"
    assert data["extra"] == {"retry_after": 1}
    assert data["headers"]["retry-after"] == "1"
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-ratelimit-limit"] == "1"


def test_payload_too_large_413_reaches_the_formatter(settings):
    settings.BOLT_MAX_UPLOAD_SIZE = 16
    with TestClient(_routes(BoltAPI(error_formatter=_record))) as client:
        response = client.post("/body", content=b'{"n": 1' + b" " * 64 + b"}")
    assert response.status_code == 413
    assert response.json()["kind"] == "payload_too_large"


def test_header_too_large_431_reaches_the_formatter(settings):
    settings.BOLT_MAX_HEADER_SIZE = 16
    with TestClient(_routes(BoltAPI(error_formatter=_record))) as client:
        response = client.get("/nowhere", headers={"X-Big": "x" * 17, "X-Probe": "p3"})
    assert response.status_code == 431
    data = response.json()
    assert (data["kind"], data["detail"]) == ("header_too_large", "Header value too large (max 16 bytes)")
    assert (data["probe"], data["exception"]) == ("p3", None)


# --- Errors that Python builds -------------------------------------------


def test_body_validation_422_reaches_the_formatter(recorded):
    response = recorded.post("/body", json={"n": 0})
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    assert data["exception"] is not None
    [error] = data["errors"]
    assert error["loc"] == ["body", "n"]


def test_http_exception_reaches_the_formatter(recorded):
    response = recorded.get("/conflict")
    assert response.status_code == 409
    data = response.json()
    assert data["kind"] == "conflict"
    assert data["detail"] == "Already exists"
    assert data["extra"] == {"id": 3}
    assert data["exception"] == "HTTPException"
    assert response.headers["x-reason"] == "dup"


@pytest.mark.parametrize("path", ["/crash", "/crash-sync"])
def test_unhandled_exception_reaches_the_formatter(recorded, path, caplog):
    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"):
        response = recorded.get(path)
    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "internal_error"
    assert data["detail"] == "Internal Server Error"
    assert data["exception"] == "RuntimeError"
    # The formatter does not stop the log of the server error. The access log also names
    # the exception, so only the records of the error handlers count.
    logged = [record.getMessage() for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert logged == ["Internal Server Error: RuntimeError - boom"]


def test_suspicious_operation_400_reaches_the_formatter(settings, caplog):
    """DisallowedHost gives 400 and one security record, with a formatter as without one."""
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI(error_formatter=_record)

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with caplog.at_level(logging.ERROR), TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})
    assert response.status_code == 400
    data = response.json()
    assert (data["kind"], data["detail"], data["exception"]) == ("bad_request", "Bad Request", "DisallowedHost")
    assert [record.name for record in caplog.records if record.levelno >= logging.ERROR] == [
        "django.security.DisallowedHost"
    ]


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_suspicious_operation_security_record_has_the_message_the_exception_and_the_status(settings, caplog, formatter):
    """Django logs a SuspiciousOperation as an ERROR record with status_code 400. Bolt does the same."""
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI(error_formatter=formatter)

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with caplog.at_level(logging.ERROR, logger="django.security.DisallowedHost"), TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})

    assert response.status_code == 400
    [record] = [record for record in caplog.records if record.name == "django.security.DisallowedHost"]
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith("Invalid HTTP_HOST header: 'evil.example'")
    assert record.status_code == 400
    assert isinstance(record.exc_info[1], DisallowedHost)


@pytest.mark.parametrize(("debug", "detail"), [(False, "Bad Request"), (True, "Invalid HTTP_HOST header")])
def test_suspicious_operation_detail_shows_the_message_only_in_debug_mode(settings, debug, detail):
    """The message of a SuspiciousOperation can name the input of the client. Production hides it."""
    settings.DEBUG = debug
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI()

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})

    assert response.status_code == 400
    assert response.json()["detail"].startswith(detail)


@pytest.mark.parametrize(("trusted_proxies", "port"), [([], "80"), (["127.0.0.1"], "443")])
def test_formatter_request_takes_the_scheme_from_a_trusted_proxy_only(settings, trusted_proxies, port):
    """The request of a Rust core error follows BOLT_TRUSTED_PROXIES, as a handler request does."""
    settings.BOLT_TRUSTED_PROXIES = trusted_proxies

    def formatter(error: BoltError, request) -> JSON:
        return JSON({"port": request.META["SERVER_PORT"]}, status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        response = client.get("/missing", headers={"Host": "example.com", "X-Forwarded-Proto": "https"})
    assert response.status_code == 404
    assert response.json() == {"port": port}


def test_response_validation_500_reaches_the_formatter(recorded, caplog, settings):
    # The formatter gets the field errors only when DEBUG is on.
    settings.DEBUG = True
    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"):
        response = recorded.get("/bad-response")
    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "response_validation"
    assert data["detail"] == "Response validation error"
    assert data["exception"] == "ResponseValidationError"
    [error] = data["errors"]
    assert error["loc"] == ["response", "id"]
    assert error["type"] == "validation_error"
    records = [record for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert len(records) == 1
    # The record is the one that Bolt writes without a formatter: the errors, and the exception.
    assert records[0].getMessage() == (
        f"Response Validation Error: Handler returned invalid response. Errors: {[error]}"
    )
    assert isinstance(records[0].exc_info[1], ResponseValidationError)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "bad_request"),
        (401, "not_authenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (405, "method_not_allowed"),
        (406, "not_acceptable"),
        (409, "conflict"),
        (410, "gone"),
        (413, "payload_too_large"),
        (422, "validation"),
        (431, "header_too_large"),
        (429, "rate_limited"),
        (500, "internal_error"),
        (501, "not_implemented"),
        (502, "bad_gateway"),
        (503, "service_unavailable"),
        (504, "gateway_timeout"),
        # A status with no name.
        (418, "http_error"),
    ],
)
def test_http_exception_gets_its_kind_from_its_status(status, kind):
    api = BoltAPI(error_formatter=_record)

    @api.get("/raise")
    async def raise_it() -> dict:
        raise HTTPException(status, "Short and stout")

    with TestClient(api) as client:
        response = client.get("/raise")

    assert response.status_code == status
    data = response.json()
    assert (data["kind"], data["detail"], data["errors"]) == (kind, "Short and stout", [])


@pytest.mark.parametrize(("message", "detail"), [("no access", "no access"), ("", "Permission denied")])
def test_permission_denied_reaches_the_formatter_as_forbidden(message, detail):
    api = BoltAPI(error_formatter=_record)

    @api.get("/denied")
    async def denied() -> dict:
        raise PermissionDenied(message)

    with TestClient(api) as client:
        response = client.get("/denied")

    assert response.status_code == 403
    data = response.json()
    assert (data["kind"], data["detail"], data["exception"]) == ("forbidden", detail, "PermissionDenied")
    assert (data["errors"], data["headers"], data["extra"]) == ([], {}, None)


def test_file_response_out_of_the_allowed_dirs_reaches_the_formatter_as_forbidden(settings, tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    _allow_file_paths(settings, public)
    api = BoltAPI(error_formatter=_record)

    @api.get("/outside")
    async def outside_file():
        return FileResponse(str(outside))

    with TestClient(api) as client:
        response = client.get("/outside")

    assert response.status_code == 403
    data = response.json()
    # The exception text has the path of the file. The detail for the client does not.
    assert (data["kind"], data["detail"], data["exception"]) == (
        "forbidden",
        "Permission denied",
        "ResponseFileNotAllowed",
    )
    assert str(tmp_path) not in response.text


def test_request_validation_error_of_a_handler_gives_each_error_a_location_under_body():
    api = BoltAPI(error_formatter=_record)

    @api.get("/invalid")
    async def invalid() -> dict:
        raise RequestValidationError(
            [{"loc": ["body", "a"], "msg": "m", "type": "t"}, "plain text", msgspec.ValidationError("Bad - at `$.x`")]
        )

    with TestClient(api) as client:
        response = client.get("/invalid")

    assert response.status_code == 422
    data = response.json()
    assert (data["kind"], data["detail"]) == ("validation", "Request validation failed")
    assert data["errors"] == [
        {"loc": ["body", "a"], "msg": "m", "type": "t"},
        {"loc": ["body"], "msg": "plain text", "type": "validation_error"},
        {"loc": ["body", "x"], "msg": "Bad", "type": "validation_error"},
    ]


def test_response_validation_error_of_a_handler_gives_each_error_a_location_under_response(settings):
    """A formatter gets the errors of a response validation error only in debug mode."""
    settings.DEBUG = True
    api = BoltAPI(error_formatter=_record)

    @api.get("/invalid")
    async def invalid() -> dict:
        raise ResponseValidationError(["plain text", msgspec.ValidationError("Bad - at `$.id`")])

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/invalid")

    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "response_validation"
    assert data["errors"] == [
        {"loc": ["response"], "msg": "plain text", "type": "validation_error"},
        {"loc": ["response", "id"], "msg": "Bad", "type": "validation_error"},
    ]


# --- The built-in RFC 9457 formatter ---------------------------------------


def test_problem_details_for_a_rust_error(problems):
    response = problems.get("/private")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "type": "about:blank",
        "title": "Unauthorized",
        "status": 401,
        "detail": "Authentication required",
        "instance": "/private",
    }


def test_problem_details_for_field_errors(problems):
    response = problems.get("/items/not-a-uuid")
    assert response.headers["content-type"] == "application/problem+json"
    data = response.json()
    assert data["status"] == 422
    # The RFC 9110 name. Python 3.12 calls it "Unprocessable Entity".
    assert data["title"] == "Unprocessable Content"
    assert data["errors"][0]["loc"] == ["path", "item_id"]


def test_problem_details_for_a_python_error(problems):
    response = problems.post("/body", json={"n": 0})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["errors"][0]["loc"] == ["body", "n"]


def test_problem_details_keeps_extra_as_extension_members(problems):
    """RFC 9457 extension members: the extra data of the error, under the standard members."""
    conflict = problems.get("/conflict")
    problems.get("/limited")
    limited = problems.get("/limited")

    assert conflict.json()["id"] == 3
    assert conflict.json()["detail"] == "Already exists"
    assert limited.status_code == 429
    assert limited.json()["retry_after"] >= 1


@pytest.mark.parametrize(
    ("status", "extra", "title", "members"),
    [
        # A key of the extra data does not replace a standard member, and "errors" holds only field errors.
        pytest.param(
            409,
            {"type": "t", "title": "t", "status": 1, "detail": "d", "instance": "i", "errors": ["e"], "id": 3},
            "Conflict",
            {"id": 3},
            id="extra-with-standard-names",
        ),
        # Extra data that is not a dict has no keys, so it is the "extra" member.
        pytest.param(409, ["a", "b"], "Conflict", {"extra": ["a", "b"]}, id="extra-list"),
        # The RFC 9110 names. Python 3.12 has older names for these.
        pytest.param(413, None, "Content Too Large", {}, id="title-413"),
        pytest.param(414, None, "URI Too Long", {}, id="title-414"),
        pytest.param(416, None, "Range Not Satisfiable", {}, id="title-416"),
        # A status that has no name.
        pytest.param(499, None, "Error", {}, id="title-of-an-unknown-status"),
    ],
)
def test_problem_details_body_of_an_http_exception(status, extra, title, members):
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/raise")
    async def raise_it() -> dict:
        raise HTTPException(status, "Not possible", extra=extra)

    with TestClient(api) as client:
        response = client.get("/raise")

    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": title,
        "status": status,
        "detail": "Not possible",
        "instance": "/raise",
        **members,
    }


# --- Formatter results ------------------------------------------------------


def test_formatter_header_wins_over_the_error_header():
    def formatter(error: BoltError, request) -> Response:
        return Response(
            {"kind": error.kind},
            status_code=error.status,
            headers={"WWW-Authenticate": 'Bearer realm="api"'},
            media_type="application/vnd.error+json",
        )

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        response = client.get("/private")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/vnd.error+json"
    assert response.headers.get_list("www-authenticate") == ['Bearer realm="api"']
    assert response.json() == {"kind": "not_authenticated"}


def test_formatter_can_return_plain_text():
    def formatter(error: BoltError, request) -> PlainText:
        return PlainText(f"{error.status} {error.kind}", status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")
    assert rust_error.text == "404 not_found"
    assert rust_error.headers["content-type"].startswith("text/plain")
    assert python_error.text == "409 conflict"


def test_formatter_can_return_html():
    def formatter(error: BoltError, request) -> HTML:
        return HTML(f"<p>{error.kind}</p>", status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert (rust_error.status_code, rust_error.text) == (404, "<p>not_found</p>")
    assert rust_error.headers["content-type"] == "text/html; charset=utf-8"
    assert (python_error.status_code, python_error.text) == (409, "<p>conflict</p>")
    assert python_error.headers["content-type"] == "text/html; charset=utf-8"


def test_formatter_content_type_header_replaces_the_content_type():
    def formatter(error: BoltError, request) -> JSON:
        return JSON({"kind": error.kind}, status_code=error.status, headers={"Content-Type": "application/vnd.x+json"})

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert rust_error.headers.get_list("content-type") == ["application/vnd.x+json"]
    assert python_error.headers.get_list("content-type") == ["application/vnd.x+json"]


def test_error_content_type_header_does_not_replace_the_content_type_of_the_formatter():
    api = BoltAPI(error_formatter=_record)

    @api.get("/typed-header")
    async def typed_header() -> dict:
        raise HTTPException(409, "Already exists", headers={"Content-Type": "text/plain", "X-Reason": "dup"})

    with TestClient(api) as client:
        response = client.get("/typed-header")

    assert response.headers.get_list("content-type") == ["application/json"]
    assert response.headers["x-reason"] == "dup"


@pytest.mark.parametrize("status", [400, 599])
def test_formatter_can_return_a_status_at_the_ends_of_the_error_range(status):
    def formatter(error: BoltError, request) -> JSON:
        return JSON({"kind": error.kind}, status_code=status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        assert client.get("/nowhere").status_code == status
        assert client.get("/conflict").status_code == status


def test_formatter_can_return_an_int_enum_status_and_a_str_subclass_header():
    def formatter(error: BoltError, request) -> JSON:
        return JSON(
            {"kind": error.kind},
            status_code=HTTPStatus(error.status),
            # A tab is valid in a header value.
            headers={"X-Kind": SafeString(error.kind), "X-Tab": "a\tb"},
        )

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert (rust_error.status_code, rust_error.headers["x-kind"]) == (404, "not_found")
    assert (python_error.status_code, python_error.headers["x-kind"]) == (409, "conflict")
    assert (rust_error.headers["x-tab"], python_error.headers["x-tab"]) == ("a\tb", "a\tb")


def _formatter_with_a_cookie(error: BoltError, _request) -> JSON:
    response = JSON({}, status_code=error.status)
    response.set_cookie("session", "x")
    return response


_STATUS_RANGE = "error_formatter must return a status from 300 to 599, not "
_RETURN_TYPES = "error_formatter must return Response, JSON, PlainText, HTML or Redirect, not "


@pytest.mark.parametrize(
    ("formatter", "reason"),
    [
        pytest.param(lambda _error, _request: 1 / 0, "division by zero", id="raises"),
        # A float is not a status, even when its value is 404.0.
        pytest.param(
            lambda error, _request: JSON({}, status_code=float(error.status)),
            _STATUS_RANGE + "404.0",
            id="float-status",
        ),
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=600), _STATUS_RANGE + "600", id="status-600"
        ),
        pytest.param(lambda _error, _request: {"not": "a response"}, _RETURN_TYPES + "dict", id="wrong-type"),
        # A header value must be a str. An int such as Retry-After: 30 is a common mistake.
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"Retry-After": 30}),
            "error_formatter returned a value that is not valid for the header 'Retry-After': 30",
            id="int-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\nb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\nb'",
            id="newline-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"Bad Name": "x"}),
            "error_formatter returned a header name that is not valid: 'Bad Name'",
            id="bad-header-name",
        ),
        # A carriage return, a NUL or a DEL in a value can split or corrupt the response headers.
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\rb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\rb'",
            id="carriage-return-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\x00b"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\x00b'",
            id="nul-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\x7fb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\x7fb'",
            id="del-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"": "x"}),
            "error_formatter returned a header name that is not valid: ''",
            id="empty-header-name",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X:Name": "x"}),
            "error_formatter returned a header name that is not valid: 'X:Name'",
            id="colon-in-header-name",
        ),
        # A 204 or a 304 has no body. Its body bytes would break a keep-alive connection.
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=204), _STATUS_RANGE + "204", id="status-204"
        ),
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=1000), _STATUS_RANGE + "1000", id="status-1000"
        ),
    ],
)
def test_broken_formatter_logs_and_sends_the_default_error(formatter, reason, caplog):
    with (
        caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"),
        TestClient(_routes(BoltAPI(error_formatter=formatter))) as client,
    ):
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")
    assert rust_error.status_code == 404
    assert rust_error.json() == {"detail": "Not Found"}
    assert python_error.status_code == 409
    assert python_error.json() == {"detail": "Already exists", "extra": {"id": 3}}
    failures = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert [record.getMessage() for record in failures] == [
        "error_formatter failed for a 404 not_found error. Bolt sends the default response.",
        "error_formatter failed for a 409 conflict error. Bolt sends the default response.",
    ]
    # logger.exception() adds the exception of the formatter to each record. The text tells the fix.
    assert str(failures[0].exc_info[1]) == reason


def test_three_xx_formatter_result_is_kept():
    """A formatter may redirect. Django middleware can return a 302."""
    api = _routes(BoltAPI(error_formatter=lambda _error, _request: JSON({"kind": "x"}, status_code=302)))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 302
    assert response.json() == {"kind": "x"}


def test_a_304_wire_has_no_body():
    """A 304 has no body (RFC 9110 §15.4.5): Actix writes the bytes that it gets.

    The client discards the body of a 304 by the spec, so only the wire can
    show this.
    """
    status, _meta, _body_kind, body = _wire_from_error_parts(304, [], b"cached")

    assert status == 304
    assert body == b""


def test_file_response_errors_reach_the_formatter(tmp_path):
    """FileResponse checks its file when the handler makes it, and Rust opens the file again to send it.

    A file that is missing at the first check gives a Python error. A file
    that goes away before Rust opens it gives a Rust error. Both reach the
    formatter.
    """
    path = tmp_path / "report.txt"
    api = BoltAPI(error_formatter=_record)

    @api.get("/missing")
    async def missing():
        return FileResponse(str(tmp_path / "absent.txt"))

    @api.get("/gone")
    async def gone():
        path.write_text("data")
        response = FileResponse(str(path))
        path.unlink()
        return response

    with TestClient(api) as client:
        missing_response = client.get("/missing")
        gone_response = client.get("/gone")

    assert missing_response.status_code == 404
    assert missing_response.json()["kind"] == "not_found"
    # A subclass of FileNotFoundError, so only a FileResponse error gives a 404.
    assert missing_response.json()["exception"] == "ResponseFileNotFound"
    # The exception text has the path of the file. The detail for the client does not.
    assert missing_response.json()["detail"] == "File not found"
    assert gone_response.status_code == 404
    assert gone_response.headers["content-type"] == "application/json"
    assert gone_response.json()["kind"] == "not_found"
    assert gone_response.json()["exception"] is None


def test_skip_cors_route_keeps_its_skip_after_the_formatter(tmp_path):
    """The formatter does not see the internal skip marker, and the route still gets no CORS headers."""
    api = BoltAPI(error_formatter=_record)

    @api.get("/gone")
    @skip_middleware("cors")
    async def gone():
        path = tmp_path / "report.txt"
        path.write_text("data")
        response = FileResponse(str(path))
        path.unlink()
        return response

    with TestClient(api, use_http_layer=True, cors_allowed_origins=["https://example.com"]) as client:
        response = client.get("/gone", headers={"Origin": "https://example.com"})

    assert response.status_code == 404
    assert response.json()["headers"] == {}
    assert "access-control-allow-origin" not in response.headers


class Conflict(msgspec.Struct):
    code: str


def test_typed_http_exception_body_skips_the_formatter():
    """A typed body is the response that the handler chose, and its route declares it."""
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/typed", response_model={409: Conflict})
    async def typed():
        raise HTTPException(409, body=Conflict(code="dup"))

    with TestClient(api) as client:
        response = client.get("/typed")

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"code": "dup"}


@pytest.mark.parametrize("handler_kind", ["async", "sync"])
def test_http_exception_below_400_skips_the_formatter(handler_kind, caplog):
    """A redirect is not an error: an HTTPException below 400 skips the formatter."""
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/async")
    async def moved_async():
        raise HTTPException(307, "Moved", headers={"Location": "/new"})

    @api.get("/sync")
    def moved_sync():
        raise HTTPException(307, "Moved", headers={"Location": "/new"})

    with caplog.at_level(logging.ERROR, logger="django_bolt"), TestClient(api) as client:
        response = client.get(f"/{handler_kind}", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/new"
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "Moved"}
    assert [record.getMessage() for record in caplog.records] == []


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_http_exception_500_is_not_logged_as_a_server_error(formatter, caplog):
    """An HTTPException is a planned response. Bolt logs it with a formatter as without one."""
    api = BoltAPI(error_formatter=formatter)

    @api.get("/planned")
    async def planned():
        raise HTTPException(500, "planned outage")

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/planned")

    assert response.status_code == 500
    assert [record for record in caplog.records if record.name == "django_bolt.error_handlers"] == []


def test_rust_server_error_keeps_its_reason_in_the_log(tmp_path, caplog):
    """The formatter replaces the body that tells the reason of a Rust 500. The log keeps the reason."""
    path = tmp_path / "report.txt"
    api = BoltAPI(error_formatter=_record)

    @api.get("/swapped")
    async def swapped():
        path.write_text("data")
        response = FileResponse(str(path))
        # Rust opens a directory, and reading it fails.
        path.unlink()
        path.mkdir()
        return response

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/swapped")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    messages = [record.getMessage() for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert len(messages) == 1
    assert messages[0].startswith("Internal Server Error: Failed to read file:"), messages


@pytest.mark.skipif(sys.platform == "win32", reason="Windows answers a directory read with a 403, not a 500")
def test_a_chained_error_page_keeps_the_rust_reason_in_the_log(tmp_path, caplog):
    """The error page chain replaces the body of a Rust 500 too, so the reason is still logged."""
    path = tmp_path / "report.txt"

    async def formatter(error, request):
        return JSON({"kind": error.kind}, status_code=error.status)

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    @api.get("/swapped")
    async def swapped():
        path.write_text("data")
        response = FileResponse(str(path))
        # Rust opens a directory, and reading it fails.
        path.unlink()
        path.mkdir()
        return response

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/swapped")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    messages = [record.getMessage() for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert len(messages) == 1
    assert messages[0].startswith("Internal Server Error: Failed to read file:"), messages


class _Escapes(BaseException):
    """Not an Exception. ``_dispatch`` does not catch it, so it reaches Rust."""


def test_exception_that_reaches_rust_reaches_the_formatter(caplog):
    api = BoltAPI(error_formatter=_record)

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes("boom")

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/escape")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "_Escapes"
    assert any(record.name == "django_bolt.error_handlers" for record in caplog.records)


def test_debug_body_of_an_exception_that_reaches_rust_escapes_control_characters(settings):
    """The DEBUG body holds the message. A control character in it stays valid JSON."""
    settings.DEBUG = True
    api = BoltAPI()
    message = "bell\x07 escape\x1b[31m nul\x00 form\x0c"

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes(message)

    with TestClient(api) as client:
        response = client.get("/escape")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == f"_Escapes: {message}"
    assert body["extra"]["exception"] == message
    assert message in body["extra"]["traceback"]


class ArchivedQuerySet(QuerySet):
    """Raise an HTTPException when the rows load."""

    def _fetch_all(self):
        raise HTTPException(410, "Archived")


def archived_articles():
    """Return a QuerySet from a helper, so that the sync dispatch defers it to the ORM pool."""
    return ArchivedQuerySet(model=Article)


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_http_exception_from_a_queryset_on_the_orm_pool(formatter):
    """A sync handler gives a QuerySet, and its rows load on the ORM pool.

    An HTTPException that the rows raise there keeps its status.
    """
    api = BoltAPI(error_formatter=formatter)

    @api.get("/articles")
    def listing(request):
        return archived_articles()

    with TestClient(api) as client:
        response = client.get("/articles")

    assert response.status_code == 410, response.text
    if formatter is None:
        assert response.json() == {"detail": "Archived"}
    else:
        assert response.json()["kind"] == "gone"
        assert response.json()["exception"] == "HTTPException"


@pytest.mark.parametrize("parent_formatter", [None, _record], ids=["parent-without", "parent-same"])
def test_mount_keeps_the_formatter_of_the_mounted_api(parent_formatter):
    """The server has one formatter. The parent takes the formatter of the mounted API."""
    child = BoltAPI(error_formatter=_record)

    @child.get("/conflict")
    async def conflict() -> dict:
        raise HTTPException(409, "Already exists")

    parent = BoltAPI(error_formatter=parent_formatter)
    parent.mount("/v2", child)

    with TestClient(parent) as client:
        mounted = client.get("/v2/conflict")
        miss = client.get("/nowhere")

    assert mounted.status_code == 409
    assert mounted.json()["kind"] == "conflict"
    assert miss.status_code == 404
    assert miss.json()["kind"] == "not_found"


def test_mount_rejects_a_different_formatter():
    parent = BoltAPI(error_formatter=problem_details)

    @parent.get("/parent")
    async def parent_route() -> dict:
        return {}

    child = BoltAPI(error_formatter=_record)

    @child.get("/child")
    async def child_route() -> dict:
        return {}

    with pytest.raises(ValueError, match="error_formatter"):
        parent.mount("/v2", child)

    # The failed mount leaves the parent as it was.
    with TestClient(parent) as client:
        assert client.get("/parent").status_code == 200
        miss = client.get("/v2/child")

    assert miss.status_code == 404
    assert miss.headers["content-type"] == "application/problem+json"


async def _asgi_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"asgi"})


def test_mount_that_fails_late_keeps_the_formatter_of_the_parent():
    """A duplicate ASGI prefix fails after the routes are copied. The parent keeps its formatter."""
    parent = BoltAPI()
    parent.mount_asgi("/v2/legacy", _asgi_app)
    child = BoltAPI(error_formatter=_record)
    child.mount_asgi("/legacy", _asgi_app)

    with pytest.raises(ValueError, match="Duplicate ASGI mount prefix"):
        parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/nowhere")

    assert response.json() == {"detail": "Not Found"}


def _raising_asgi_app(scope, receive, send):
    """An ASGI app that raises when Bolt calls it."""
    raise RuntimeError("boom")


def _mount_raising_asgi_app(api: BoltAPI) -> tuple[str, str]:
    api.mount_asgi("/legacy", _raising_asgi_app)
    return "GET", "/legacy/page"


def _mount_guarded_mcp(api: BoltAPI) -> tuple[str, str]:
    mcp = MCP("formatter-test", "1.0")

    @mcp.tool
    async def add(a: int, b: int) -> dict:
        return {"sum": a + b}

    mount_mcp(api, mcp, auth=[JWTAuthentication(secret="formatter-test-secret-0123456789")], guards=[IsAuthenticated()])
    return "POST", "/mcp"


@pytest.mark.parametrize("mount", [_mount_raising_asgi_app, _mount_guarded_mcp], ids=["asgi-raises", "mcp-guard"])
def test_formatter_does_not_change_the_errors_of_a_mount(mount):
    """An ASGI or an MCP mount keeps its own error responses."""
    responses = []
    for formatter in (None, _record):
        api = BoltAPI(error_formatter=formatter)
        method, path = mount(api)
        with TestClient(api) as client:
            responses.append(client.request(method, path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}))

    default, formatted = responses
    assert default.status_code >= 400
    assert (formatted.status_code, formatted.headers["content-type"], formatted.content) == (
        default.status_code,
        default.headers["content-type"],
        default.content,
    )


def test_without_formatter_the_errors_keep_the_detail_shape():
    with TestClient(_routes(BoltAPI())) as client:
        assert client.get("/private").json() == {"detail": "Authentication required"}
        assert client.get("/nowhere").json() == {"detail": "Not Found"}
        assert client.get("/conflict").json() == {"detail": "Already exists", "extra": {"id": 3}}


def test_error_formatter_must_be_callable():
    with pytest.raises(TypeError, match="error_formatter"):
        BoltAPI(error_formatter="problem_details")


# --- An async formatter ------------------------------------------------------

_seen: contextvars.ContextVar[str] = contextvars.ContextVar("seen", default="unset")
# The thread of each call of ``_async_record``, and whether that thread ran a request as a lane.
_formatter_threads: list[tuple[int, bool]] = []


async def _async_record(error: BoltError, request) -> JSON:
    """An async formatter with no await. It ends in one step."""
    _formatter_threads.append((threading.get_ident(), in_lane_mode()))
    return _record(error, request)


async def _suspending_record(error: BoltError, request) -> JSON:
    """An async formatter that gives control to the event loop."""
    await asyncio.sleep(0)
    await asyncio.sleep(0.001)
    return _record(error, request)


async def _orm_record(error: BoltError, request) -> JSON:
    """An async formatter that reads the database."""
    count = await Article.objects.acount()
    response = _record(error, request)
    response.headers["x-articles"] = str(count)
    return response


class _AsyncFormatter:
    async def __call__(self, error: BoltError, request) -> JSON:
        await asyncio.sleep(0)
        return _record(error, request)


def _marked_formatter(error: BoltError, request):
    return _suspending_record(error, request)


inspect.markcoroutinefunction(_marked_formatter)


async def _labelled_record(label: str, error: BoltError, request) -> JSON:
    response = _record(error, request)
    response.headers["x-label"] = label
    return response


_ASYNC_FORMS = {
    "function": _async_record,
    "suspends": _suspending_record,
    "instance": _AsyncFormatter(),
    "marked": _marked_formatter,
    "partial": functools.partial(_labelled_record, "one"),
}


@pytest.fixture(params=["function", "suspends"])
def async_recorded(request):
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[request.param])), raise_server_exceptions=False) as c:
        yield c


@pytest.mark.parametrize("form", sorted(_ASYNC_FORMS))
def test_each_form_of_an_async_formatter_formats_python_and_rust_errors(form):
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[form]))) as client:
        conflict = client.get("/conflict")
        missing = client.get("/nowhere")

    assert conflict.status_code == 409
    assert conflict.json()["kind"] == "conflict"
    assert conflict.json()["detail"] == "Already exists"
    assert missing.status_code == 404
    assert missing.json()["kind"] == "not_found"
    if form == "partial":
        assert conflict.headers["x-label"] == "one"
        assert missing.headers["x-label"] == "one"


def test_async_formatter_formats_an_http_exception_of_a_sync_and_an_async_route(async_recorded):
    assert async_recorded.get("/conflict").json()["kind"] == "conflict"
    sync_conflict = async_recorded.get("/conflict-sync")
    assert sync_conflict.status_code == 409
    assert sync_conflict.json()["extra"] == {"id": 4}
    assert sync_conflict.json()["exception"] == "HTTPException"


@pytest.mark.parametrize("path", ["/crash", "/crash-sync"])
def test_async_formatter_formats_an_unhandled_exception(async_recorded, path, caplog):
    with caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = async_recorded.get(path)

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "RuntimeError"
    assert "boom" not in response.text


def test_async_formatter_formats_the_errors_of_the_rust_core(async_recorded):
    missing = async_recorded.get("/nowhere", headers={"x-probe": "p"})
    assert (missing.status_code, missing.json()["kind"]) == (404, "not_found")
    assert missing.json()["probe"] == "p"
    assert missing.json()["path"] == "/nowhere"

    wrong_method = async_recorded.post("/conflict")
    assert (wrong_method.status_code, wrong_method.json()["kind"]) == (405, "method_not_allowed")

    invalid = async_recorded.get("/items/not-a-uuid")
    assert (invalid.status_code, invalid.json()["kind"]) == (422, "validation")
    assert invalid.json()["errors"][0]["loc"] == ["path", "item_id"]

    private = async_recorded.get("/private")
    assert (private.status_code, private.json()["kind"]) == (401, "not_authenticated")
    assert private.headers["www-authenticate"] == "Bearer"

    assert async_recorded.get("/limited").status_code == 200
    limited = async_recorded.get("/limited")
    assert (limited.status_code, limited.json()["kind"]) == (429, "rate_limited")
    assert limited.headers["retry-after"] == str(limited.json()["extra"]["retry_after"])


@pytest.mark.parametrize(
    ("headers", "status", "kind"),
    [({"Host": "user@example.com"}, 400, "invalid_host"), ({"X-Big": "x" * 33}, 431, "header_too_large")],
    ids=["invalid-host", "header-too-large"],
)
@pytest.mark.parametrize("form", ["function", "suspends"])
def test_async_formatter_formats_a_request_that_the_entry_checks_refuse(settings, form, headers, status, kind):
    """The entry checks answer before routing. The answer waits for a formatter that suspends."""
    settings.BOLT_MAX_HEADER_SIZE = 32
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[form]))) as client:
        response = client.get("/conflict", headers={**headers, "X-Probe": "p4"})
        assert client.get("/search?limit=1").json() == {}

    assert response.status_code == status
    data = response.json()
    assert (data["kind"], data["status"], data["path"]) == (kind, status, "/conflict")
    assert (data["probe"], data["exception"]) == ("p4", None)


def test_async_formatter_that_fails_on_a_refused_request_sends_the_default_error(caplog):
    api = _routes(BoltAPI(error_formatter=_async_raises_late))

    with TestClient(api) as client, caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = client.get("/conflict", headers={"Host": "user@example.com"})

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Host header"}
    records = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert len(records) == 1
    assert "formatter bug" in str(records[0].exc_info[1])


@pytest.mark.parametrize("form", ["function", "suspends"])
def test_async_formatter_formats_an_exception_that_reaches_rust(form, caplog):
    api = BoltAPI(error_formatter=_ASYNC_FORMS[form])

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes("out")

    with TestClient(api, raise_server_exceptions=False) as client, caplog.at_level(logging.ERROR):
        response = client.get("/escape")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "_Escapes"


def test_typed_http_exception_body_skips_an_async_formatter():
    api = BoltAPI(error_formatter=_suspending_record)

    @api.get("/typed")
    async def typed():
        raise HTTPException(409, body=Conflict(code="taken"))

    @api.get("/typed-sync")
    def typed_sync():
        raise HTTPException(409, body=Conflict(code="taken"))

    with TestClient(api) as client:
        assert client.get("/typed").json() == {"code": "taken"}
        assert client.get("/typed-sync").json() == {"code": "taken"}


# --- An async formatter that suspends, on each dispatch path ------------------


class _TenantMiddleware(MiddlewareMixin):
    """A sync Django middleware. It keeps the tenant in a thread-local, as django-tenants does."""

    def process_request(self, request):
        _tenant.name = "acme"
        _seen.set("in-middleware")

    def process_response(self, request, response):
        response["X-Tenant"] = getattr(_tenant, "name", "lost")
        response["X-Status-Seen"] = str(response.status_code)
        _tenant.name = None
        return response


_tenant = threading.local()

_KEY_AUTH = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]


def _dispatch_api(formatter, middleware=None) -> BoltAPI:
    """An API with a route for each dispatch path: async, sync, and sync with a QuerySet."""
    api = BoltAPI(error_formatter=formatter, middleware=middleware or [])

    @api.get("/ok")
    def ok(request):
        return {"ok": True}

    @api.get("/ok-async")
    async def ok_async(request):
        return {"ok": True}

    @api.get("/async")
    async def async_route(request):
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    @api.get("/trivial")
    async def trivial_route(request):
        raise HTTPException(409, "Taken")

    @api.get("/sync")
    def sync_route(request):
        raise HTTPException(409, "Taken")

    @api.get("/sync-crash")
    def sync_crash(request):
        raise RuntimeError("boom")

    @api.get("/private", auth=_KEY_AUTH, guards=[IsAuthenticated()])
    def private(request):
        return {"ok": True}

    return api


_MIDDLEWARE_LAYOUTS = {
    "wrapper": lambda: [DjangoMiddleware(_TenantMiddleware)],
    "stack": lambda: [DjangoMiddlewareStack([_TenantMiddleware])],
}


def _flags(api: BoltAPI) -> dict[str, tuple[bool, bool]]:
    """The compiled dispatch flags of each route: (can_sync_dispatch, can_lane_dispatch)."""
    return {
        f"{method} {path}": (
            api._handler_middleware[handler_id]["can_sync_dispatch"],
            api._handler_middleware[handler_id]["can_lane_dispatch"],
        )
        for method, path, handler_id, _ in api._routes
    }


@pytest.mark.parametrize("layout", [None, "wrapper", "stack"])
def test_a_formatter_does_not_change_the_dispatch_of_a_route(layout):
    def make(formatter):
        return _dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    without = _flags(make(None))

    assert _flags(make(_record)) == without
    assert _flags(make(_async_record)) == without
    assert _flags(make(_suspending_record)) == without
    assert _flags(make(_marked_formatter)) == without
    # The routes of this API use each dispatch path, so the check is not empty.
    if layout is None:
        assert without["GET /sync"] == (True, False)
        assert without["GET /async"] == (False, False)
    else:
        assert without["GET /sync"] == (False, True)
        assert without["GET /async"] == (False, False)


def test_a_formatter_does_not_change_the_dispatch_of_a_mounted_or_a_merged_route():
    def child(formatter):
        return _dispatch_api(formatter)

    def mounted(formatter):
        parent = BoltAPI()
        parent.mount("/child", child(formatter))
        return _flags(parent)

    def merged(formatter):
        return _flags(Command().merge_apis([("a.api", child(formatter)), ("b.api", _api_with_route("/b"))]))

    assert mounted(_suspending_record) == mounted(_record) == mounted(None)
    assert merged(_suspending_record) == merged(_record) == merged(None)


@pytest.mark.parametrize("path", ["/async", "/trivial", "/sync"])
def test_a_formatter_that_suspends_formats_the_error_of_each_dispatch_path(path):
    with TestClient(_dispatch_api(_suspending_record), raise_server_exceptions=False) as client:
        response = client.get(path)
        crash = client.get("/sync-crash") if path == "/sync" else None
        assert client.get("/ok").json() == {"ok": True}

    assert response.status_code == 409
    assert response.json()["detail"] == "Taken"
    assert response.json()["exception"] == "HTTPException"
    if crash is not None:
        assert crash.status_code == 500
        assert crash.json()["kind"] == "internal_error"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["/async", "/sync", "/nowhere", "/private"])
def test_a_formatter_that_reads_the_database_formats_the_error_of_each_dispatch_path(path):
    Article.objects.create(title="a", content="c", author="x")

    with TestClient(_dispatch_api(_orm_record)) as client:
        response = client.get(path)

    assert response.status_code in (401, 404, 409)
    assert response.headers["x-articles"] == "1"
    assert response.json()["status"] == response.status_code


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("formatter", [_suspending_record, _orm_record], ids=["sleep", "orm"])
@pytest.mark.parametrize("layout", ["wrapper", "stack"])
@pytest.mark.parametrize(
    ("path", "status"),
    [("/sync", 409), ("/sync-crash", 500), ("/async", 409), ("/private", 401), ("/nowhere", 404)],
)
def test_a_formatter_that_suspends_behind_sync_django_middleware(formatter, layout, path, status):
    """A sync route runs on a request lane. The lane waits for the formatter, and the middleware gets the response."""
    Article.objects.create(title="a", content="c", author="x")

    with TestClient(_dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]()), raise_server_exceptions=False) as client:
        response = client.get(path)
        again = client.get(path)
        assert client.get("/ok").json() == {"ok": True}

    for answer in (response, again):
        assert answer.status_code == status, answer.text
        assert answer.json()["status"] == status
        # process_response got the formatted response, on the thread of process_request.
        assert answer.headers["x-status-seen"] == str(status)
        assert answer.headers["x-tenant"] == "acme"
        if formatter is _orm_record:
            assert answer.headers["x-articles"] == "1"


def test_a_request_phase_failure_on_a_lane_renders_a_fresh_chain(settings):
    """The lane defers the error page to its loop, as a plain sync dispatch does."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    _RaisesOnceInRequest.calls = 0
    seen = []

    async def formatter(error, request):
        await asyncio.sleep(0)
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, _RaisesOnceInRequest])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/sync")
    def sync_route():
        return {}

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/sync")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    # The failing hook ran in the request chain and again in the fresh chain.
    assert _RaisesOnceInRequest.calls == 2
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_request_phase_failure_in_separate_wrappers_runs_no_second_chain(settings):
    """The chain of wrappers answers the error inside itself, so its hooks run once."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    _RaisesOnceInRequest.calls = 0
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddleware(SessionMiddleware), DjangoMiddleware(_RaisesOnceInRequest)],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/x")
    async def x():
        return {}

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    # The chain answers inside itself: the raising hook does not run again and
    # the formatter runs once.
    assert _RaisesOnceInRequest.calls == 1
    assert len(seen) == 1


class _CountingMiddleware(MiddlewareMixin):
    calls = 0

    def process_response(self, request, response):
        type(self).calls += 1
        return response


class _RaisesInBoltMiddleware(BaseMiddleware):
    async def process_request(self, request):
        raise RuntimeError("bolt middleware failed")


def test_a_bolt_middleware_failure_inside_a_stack_runs_no_second_chain():
    """The stack answers the failure inside its chain, so the hooks run once."""
    _CountingMiddleware.calls = 0
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([_CountingMiddleware]), _RaisesInBoltMiddleware],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/x")
    async def x():
        return {}

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    # The request state is not synced here, so only the inside-chain guard
    # keeps the error page from running the stack a second time.
    assert _CountingMiddleware.calls == 1
    assert len(seen) == 1


def test_a_lane_stack_runs_no_error_chain_off_its_lane(monkeypatch):
    """A copied lane context off the lane cannot start a chain: the lane waits for the call."""
    api = BoltAPI(
        error_formatter=_async_record,
        error_formatter_middleware=DjangoMiddlewareStack([_RaisesOnceInRequest]),
    )
    monkeypatch.setattr("django_bolt.api.in_lane_request_context", lambda: True)
    monkeypatch.setattr("django_bolt.api.in_lane_mode", lambda: False)
    rendered = []

    async def render(_request):
        rendered.append(1)
        return None

    async def main():
        return await api._formatter_chain_response(object(), render)

    assert asyncio.run(main()) is None
    assert rendered == []


@pytest.mark.parametrize("layout", ["wrapper", "stack"])
def test_an_async_formatter_with_no_await_runs_on_the_lane_of_the_request(layout):
    """Such a formatter ends in one step, so it needs no event loop and no other thread."""
    handler_threads = []
    api = BoltAPI(error_formatter=_async_record, middleware=_MIDDLEWARE_LAYOUTS[layout]())

    @api.get("/sync")
    def sync_route(request):
        handler_threads.append((threading.get_ident(), in_lane_mode()))
        raise HTTPException(409, "Taken")

    _formatter_threads.clear()
    with TestClient(api) as client:
        response = client.get("/sync")

    assert response.status_code == 409
    assert response.json()["kind"] == "conflict"
    assert handler_threads[0][1] is True
    assert _formatter_threads == handler_threads


def test_an_async_formatter_with_no_await_runs_on_the_thread_of_a_sync_route():
    handler_threads = []
    api = BoltAPI(error_formatter=_async_record)

    @api.get("/sync")
    def sync_route(request):
        handler_threads.append((threading.get_ident(), in_lane_mode()))
        raise HTTPException(409, "Taken")

    _formatter_threads.clear()
    with TestClient(api) as client:
        assert client.get("/sync").status_code == 409

    assert handler_threads[0][1] is False
    assert _formatter_threads == handler_threads


async def _context_formatter(error: BoltError, request) -> JSON:
    before = _seen.get()
    await asyncio.sleep(0)
    return JSON({"before": before, "after": _seen.get()}, status_code=error.status)


@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/async", "/sync"])
def test_the_context_variables_of_the_request_are_visible_in_an_async_formatter(layout, path):
    api = BoltAPI(error_formatter=_context_formatter, middleware=_MIDDLEWARE_LAYOUTS[layout]() if layout else [])

    @api.get("/async")
    async def async_route(request):
        _seen.set("in-handler")
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    @api.get("/sync")
    def sync_route(request):
        _seen.set("in-handler")
        raise HTTPException(409, "Taken")

    with TestClient(api) as client:
        first = client.get(path)
        second = client.get("/nowhere")

    assert first.json() == {"before": "in-handler", "after": "in-handler"}
    assert second.json()["before"] == second.json()["after"]
    if (layout, path) != (None, "/sync"):
        # A request with a task or a lane of its own has its own context.
        assert second.json()["before"] in ("unset", "in-middleware")


async def _prefix_formatter(error: BoltError, request) -> JSON:
    before = get_script_prefix()
    await asyncio.sleep(0)
    return JSON({"before": before, "after": get_script_prefix()}, status_code=error.status)


@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/async", "/sync", "/nowhere", "/private"])
def test_an_async_formatter_keeps_the_script_prefix(settings, layout, path):
    settings.FORCE_SCRIPT_NAME = "/prefix"
    api = _dispatch_api(_prefix_formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    with TestClient(api) as client:
        response = client.get(path)

    assert response.json() == {"before": "/prefix/", "after": "/prefix/"}


def _returns_a_coroutine(error: BoltError, request):
    return _async_record(error, request)


@pytest.mark.parametrize("path", ["/sync", "/async", "/nowhere"])
def test_a_plain_function_that_returns_a_coroutine_gives_the_default_response(path, caplog):
    """Bolt reads the kind of the formatter one time. It does not look for a coroutine on each error."""
    with (
        TestClient(_dispatch_api(_returns_a_coroutine)) as client,
        caplog.at_level(logging.ERROR, logger="django_bolt"),
    ):
        response = client.get(path)

    assert response.json() == {"detail": "Not Found" if path == "/nowhere" else "Taken"}
    records = [record for record in caplog.records if "error_formatter" in record.getMessage()]
    assert len(records) == 1
    assert "inspect.markcoroutinefunction" in str(records[0].exc_info[1])


async def _async_raises(error: BoltError, request) -> JSON:
    raise ValueError("formatter bug")


async def _async_raises_late(error: BoltError, request) -> JSON:
    await asyncio.sleep(0)
    raise ValueError("formatter bug")


async def _async_wrong_type(error: BoltError, request):
    await asyncio.sleep(0)
    return {"not": "a response"}


@pytest.mark.parametrize(
    ("formatter", "reason"),
    [
        (_async_raises, "formatter bug"),
        (_async_raises_late, "formatter bug"),
        (_async_wrong_type, "must return Response"),
    ],
    ids=["raises", "raises-late", "wrong-type"],
)
@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/sync", "/async", "/nowhere", "/private"])
def test_an_async_formatter_that_fails_logs_and_sends_the_default_error(formatter, reason, layout, path, caplog):
    api = _dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    with TestClient(api) as client, caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = client.get(path)

    detail = {"/nowhere": "Not Found", "/private": "Authentication required"}.get(path, "Taken")
    assert response.json() == {"detail": detail}
    records = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert len(records) == 1
    assert reason in str(records[0].exc_info[1])


def test_mount_with_an_async_formatter_formats_the_errors_of_both_apis():
    parent = BoltAPI()

    @parent.get("/parent")
    def parent_route(request):
        raise HTTPException(409, "Parent")

    parent.mount("/child", _dispatch_api(_suspending_record))

    with TestClient(parent) as client:
        assert client.get("/parent").json()["detail"] == "Parent"
        assert client.get("/parent").json()["kind"] == "conflict"
        assert client.get("/child/sync").json()["kind"] == "conflict"
        assert client.get("/child/async").json()["kind"] == "conflict"
        assert client.get("/nowhere").json()["kind"] == "not_found"


def test_merge_with_an_async_formatter_formats_the_errors_of_each_api():
    merged = Command().merge_apis(
        [("a.api", _dispatch_api(None)), ("b.api", _api_with_route("/b", _suspending_record))]
    )

    with TestClient(merged) as client:
        assert client.get("/sync").json()["kind"] == "conflict"
        assert client.get("/async").json()["kind"] == "conflict"
        assert client.get("/nowhere").json()["kind"] == "not_found"


# --- runbolt merges the APIs of a project -----------------------------------


def _api_with_route(path: str, formatter=None) -> BoltAPI:
    api = BoltAPI(error_formatter=formatter)

    @api.get(path)
    async def view() -> dict:
        return {}

    return api


def test_merge_keeps_the_one_formatter_of_the_project():
    merged = Command().merge_apis([("a.api", _api_with_route("/a", problem_details)), ("b.api", _api_with_route("/b"))])

    with TestClient(merged) as client:
        response = client.get("/nowhere")

    assert response.headers["content-type"] == "application/problem+json"


@dataclass
class _TypedProblems:
    """A formatter with its own settings. A dataclass with ``eq=True`` cannot be hashed."""

    type_base: str

    def __call__(self, error: BoltError, request) -> JSON:
        return JSON({"type": f"{self.type_base}/{error.kind}"}, status_code=error.status)

    def format(self, error: BoltError, request) -> JSON:
        return self(error, request)


_PROBLEMS = _TypedProblems("https://errors.example")


@pytest.mark.parametrize(
    "first,second",
    [
        (_TypedProblems("https://errors.example"), _TypedProblems("https://errors.example")),
        # Each attribute access makes a new bound method. The two are equal, not identical.
        (_PROBLEMS.format, _PROBLEMS.format),
    ],
    ids=["unhashable-equal", "bound-method"],
)
def test_merge_accepts_equal_formatters(first, second):
    merged = Command().merge_apis([("a.api", _api_with_route("/a", first)), ("b.api", _api_with_route("/b", second))])

    with TestClient(merged) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.json() == {"type": "https://errors.example/not_found"}


def test_mount_accepts_an_equal_formatter():
    parent = _api_with_route("/a", _PROBLEMS.format)
    parent.mount("/v2", _api_with_route("/b", _PROBLEMS.format))

    with TestClient(parent) as client:
        assert client.get("/v2/b").status_code == 200
        assert client.get("/nowhere").json() == {"type": "https://errors.example/not_found"}


def test_merge_rejects_two_different_formatters():
    with pytest.raises(CommandError, match="error_formatter"):
        Command().merge_apis(
            [
                ("a.api", _api_with_route("/a", problem_details)),
                ("b.api", _api_with_route("/b", _record)),
            ]
        )


class _RaisesOnceInRequest(MiddlewareMixin):
    """A hook that fails the first request phase, and passes after it."""

    calls = 0

    def process_request(self, request):
        type(self).calls += 1
        if type(self).calls == 1:
            raise RuntimeError("request hook failed")


_order: list[str] = []


class _SecondRecorder(MiddlewareMixin):
    def process_request(self, request):
        _order.append("second")


def test_merge_keeps_the_error_page_middleware_of_an_api(settings):
    """The merged API runs the error-page middleware that an API sets."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    _RaisesOnceInRequest.calls = 0
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    first = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, _RaisesOnceInRequest])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @first.get("/a")
    async def a():
        return {}

    merged = Command().merge_apis([("a.api", first), ("b.api", _api_with_route("/b"))])

    with TestClient(merged, raise_server_exceptions=False) as client:
        response = client.get("/nowhere")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    # The error page ran a fresh chain: the formatter got a Django request
    # with the session that SessionMiddleware sets.
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_merge_rejects_two_different_error_page_middleware_stacks():
    first = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))
    second = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([CsrfViewMiddleware]))

    with pytest.raises(CommandError, match="error_formatter_middleware"):
        Command().merge_apis([("a.api", first), ("b.api", second)])


def test_merge_rejects_the_same_error_page_middleware_in_another_order():
    """The order is part of the stack: it decides which hook runs first."""
    first = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware]))
    second = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([CsrfViewMiddleware, SessionMiddleware]))

    with pytest.raises(CommandError, match="error_formatter_middleware"):
        Command().merge_apis([("a.api", first), ("b.api", second)])


def test_merge_accepts_equal_error_page_middleware_stacks():
    first = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))
    second = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))

    merged = Command().merge_apis([("a.api", first), ("b.api", second)])

    assert _error_middleware_key(merged._error_formatter_middleware) == _error_middleware_key(
        DjangoMiddlewareStack([SessionMiddleware])
    )


def test_merge_copies_a_resolved_django_middleware_wrapper():
    """A True that resolves to one wrapper reaches the merged API as a copy."""
    first = BoltAPI(middleware=[DjangoMiddleware(SessionMiddleware)], error_formatter_middleware=True)

    merged = Command().merge_apis([("a.api", first), ("b.api", _api_with_route("/b"))])

    stack = merged._error_formatter_middleware
    assert isinstance(stack, DjangoMiddleware)
    assert stack is not first._middleware[0]
    assert stack.middleware_class is SessionMiddleware


_read_uploads: list[UploadFile] = []


def _read_upload_sync(error: BoltError, request) -> JSON:
    upload = request.state["_upload_files"][0]
    _read_uploads.append(upload)
    upload.raw_file.seek(0)
    return JSON({"upload": upload.raw_file.read().decode()}, status_code=error.status)


async def _read_upload_after_a_suspend(error: BoltError, request) -> JSON:
    await asyncio.sleep(0)
    upload = request.state["_upload_files"][0]
    _read_uploads.append(upload)
    await upload.seek(0)
    return JSON({"upload": (await upload.read()).decode()}, status_code=error.status)


@pytest.mark.parametrize("formatter", [_read_upload_sync, _read_upload_after_a_suspend])
@pytest.mark.parametrize("path", ["/sync", "/sync-crash", "/async"])
def test_a_formatter_reads_the_upload_of_the_request(formatter, path):
    """The uploads stay open for the formatter, and Bolt closes them after it."""
    _read_uploads.clear()
    api = BoltAPI(error_formatter=formatter)

    @api.post("/sync")
    def sync_route(file: Annotated[UploadFile, File()]):
        raise HTTPException(409, "Taken")

    @api.post("/sync-crash")
    def sync_crash(file: Annotated[UploadFile, File()]):
        raise RuntimeError("boom")

    @api.post("/async")
    async def async_route(file: Annotated[UploadFile, File()]):
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.post(path, files={"file": ("a.txt", b"12345678", "text/plain")})

    assert response.status_code == (500 if path == "/sync-crash" else 409)
    assert response.json() == {"upload": "12345678"}
    assert [upload.raw_file.closed for upload in _read_uploads] == [True]


def test_response_parts_keeps_no_content_type_when_the_response_has_none():
    """An empty media type sends no Content-Type header, not an empty one."""
    error = BoltError(status=404, kind="not_found", detail="missing")
    response = Response(b"page", status_code=404, media_type="", headers={})

    _status, headers, _body, _cookies = _response_parts(response, error)

    assert not any(name.lower() == "content-type" for name, _value in headers)


def test_wire_from_error_parts_sends_no_content_type():
    """No Content-Type is the "" sentinel, so Rust adds no application/octet-stream."""
    _status, meta, _body_kind, _body = _wire_from_error_parts(404, [], b"")

    assert meta[1] == ""


def test_response_parts_keeps_a_header_before_the_content_type():
    """A header before Content-Type is not replaced when the media type is empty."""
    error = BoltError(status=404, kind="not_found", detail="missing")
    response = Response(
        b"page", status_code=404, media_type="", headers={"X-Proof": "kept", "Content-Type": "text/html"}
    )

    _status, headers, _body, _cookies = _response_parts(response, error)

    assert ("X-Proof", "kept") in headers
    assert ("content-type", "text/html") in headers


def test_a_304_formatter_result_is_a_304():
    """A 304 is in the range of a formatter result. The client drops its body."""
    api = BoltAPI(error_formatter=lambda _error, _request: JSON({"x": 1}, status_code=304))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 304


def test_error_formatter_middleware_must_be_a_bool_or_a_stack():
    with pytest.raises(TypeError, match="error_formatter_middleware"):
        BoltAPI(error_formatter_middleware="yes")


def test_error_formatter_middleware_rejects_a_sync_formatter():
    with pytest.raises(TypeError, match="requires an async error formatter"):
        BoltAPI(
            error_formatter=lambda _error, _request: JSON({"x": 1}),
            error_formatter_middleware=True,
        )


def test_a_rust_404_gives_an_async_formatter_a_django_request():
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"detail": "custom"}, status_code=error.status)

    api = BoltAPI(error_formatter=formatter, error_formatter_middleware=True)

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"detail": "custom"}
    assert isinstance(seen[0], HttpRequest)


def test_without_the_setting_an_async_formatter_gets_the_bolt_request():
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"detail": "custom"}, status=error.status)

    api = BoltAPI(error_formatter=formatter)

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert not isinstance(seen[0], HttpRequest)


def test_an_async_formatter_with_middleware_gets_the_session_of_the_chain(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"detail": "custom", "session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/x")
    async def x(request):
        request.session["who"] = "alice"
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 500
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session["who"] == "alice"


def test_a_rust_404_gives_an_async_formatter_the_session_of_the_chain(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_middleware_short_circuit_replaces_a_rust_404():
    calls = []

    class Maintenance(MiddlewareMixin):
        def process_request(self, request):
            return HttpResponseRedirect("/maintenance/")

    async def formatter(error, request):
        calls.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([Maintenance])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api) as client:
        response = client.get("/nope", follow_redirects=False)

    # Django parity: middleware can replace the error page, so a 404 can be a 302.
    assert response.status_code == 302
    assert response.headers["location"] == "/maintenance/"
    assert calls == []


def test_a_failing_rust_404_formatter_does_not_recurse():
    calls = []

    async def formatter(error, request):
        calls.append(type(error).__name__)
        raise RuntimeError("formatter broke")

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    # One call: a failure of the formatter resolves to the default answer of
    # Rust instead of running the formatter again.
    assert calls == ["BoltError"]
    assert response.status_code == 404


def test_a_suspending_404_formatter_gets_the_session_of_the_chain(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        await asyncio.sleep(0)
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


class _RaisesInResponse(MiddlewareMixin):
    def process_response(self, request, response):
        raise RuntimeError("response hook failed")


class _RaisesOnceInRequest(MiddlewareMixin):
    calls = 0

    def process_request(self, request):
        _RaisesOnceInRequest.calls += 1
        if _RaisesOnceInRequest.calls == 1:
            raise RuntimeError("request hook failed")


def test_a_response_phase_failure_renders_from_the_synced_state(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, _RaisesInResponse])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/x")
    async def x(request):
        return {"ok": True}

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    # The chain that raised is gone, so no second chain runs: the page is made
    # from the state that the request phase synced, which has the session.
    assert response.status_code == 500
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_request_phase_failure_still_renders_the_custom_page():
    _RaisesOnceInRequest.calls = 0
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, _RaisesOnceInRequest])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @api.get("/x")
    async def x(request):
        return {"ok": True}

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    # The request phase did not sync the state, so the error page runs its own
    # chain: the second pass of the hook succeeds, and the formatter gets the
    # Django request of that chain, with the session.
    assert response.status_code == 500
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_rust_404_gets_the_session_of_the_loaded_django_middleware(settings):
    settings.MIDDLEWARE = ["django.contrib.sessions.middleware.SessionMiddleware"]
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(django_middleware=True, error_formatter=formatter, error_formatter_middleware=True)

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_dedicated_error_stack_runs_for_a_rust_404(settings):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    # No API middleware runs the answer, so the error-page chain runs around
    # the formatter, from the dedicated stack of the setting.
    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_pre_routing_error_reaches_the_formatter_with_process_view_middleware(settings):
    """A 431 has no route, so process_view has no view and must not fail."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    settings.BOLT_MAX_HEADER_SIZE = 16
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api) as client:
        response = client.get("/nope", headers={"X-Long": "x" * 64})

    assert response.status_code == 431
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_a_dedicated_stack_with_process_view_middleware_formats_a_404(settings):
    """The 404 of the Rust layer has no route either, and the stack still runs."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware]),
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)


def test_a_failing_dedicated_error_page_keeps_the_default_404(caplog):
    """The failure of the error page never runs the formatter again."""
    calls = []

    async def formatter(error, request):
        calls.append(1)
        raise RuntimeError("formatter broke")

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert calls == [1]
    assert response.status_code == 404
    assert "_route_meta" not in caplog.text


def test_a_failing_error_page_chain_is_logged_without_logging_middleware(caplog):
    """Nothing else logs it: the chain offers the exception to its hooks before Bolt sees it again."""
    calls = []

    async def formatter(error, request):
        calls.append(1)
        raise RuntimeError("formatter broke")

    api = BoltAPI(
        enable_logging=False,
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    with (
        caplog.at_level(logging.ERROR, logger="django_bolt.api"),
        TestClient(api, raise_server_exceptions=False) as client,
    ):
        response = client.get("/nope")

    assert response.status_code == 404
    messages = [record.getMessage() for record in caplog.records if record.name == "django_bolt.api"]
    assert any("error page chain failed" in message for message in messages), messages


def test_a_formatter_cookie_reaches_the_client():
    """A formatter can set a cookie, as a Django response can."""
    api = _routes(BoltAPI(error_formatter=_formatter_with_a_cookie))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.headers["set-cookie"].startswith("session=x")


def test_a_mounted_api_keeps_its_error_formatter_middleware(settings):
    """The setting follows the formatter that mount() takes from the child."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    child = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )
    parent = BoltAPI()
    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_mount_accepts_an_equal_error_page_middleware_stack():
    """Two stacks with the same middleware are the same setting."""

    async def formatter(error, request):
        return JSON({"custom": True}, status_code=error.status)

    child = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )
    parent = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))
    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}


def test_a_child_api_can_be_mounted_twice():
    """A mount copies a stack; the second mount compares equal to the copy."""

    async def formatter(error, request):
        return JSON({"custom": True}, status_code=error.status)

    child = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    @child.get("/x")
    async def x():
        return {}

    parent = BoltAPI()
    parent.mount("/a", child)
    parent.mount("/b", child)

    with TestClient(parent) as client:
        assert client.get("/a/x").status_code == 200
        assert client.get("/b/x").status_code == 200


def test_mount_rejects_a_different_error_page_middleware_stack():
    async def formatter(error, request):
        return JSON({}, status_code=error.status)

    child = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )
    parent = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([CsrfViewMiddleware]))

    with pytest.raises(ValueError, match="error_formatter_middleware"):
        parent.mount("/v2", child)


def test_a_failed_mount_leaves_the_api_as_it_was():
    """The formatter and the setting are checked before the routes are copied."""

    def sync_formatter(error, request):
        return JSON({}, status_code=error.status)

    parent = BoltAPI(error_formatter=sync_formatter)
    child = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))

    @child.get("/child")
    async def child_route():
        return {}

    routes = len(parent._routes)
    with pytest.raises(TypeError, match="requires an async error formatter"):
        parent.mount("/v", child)

    assert len(parent._routes) == routes
    assert parent._error_formatter_middleware is False
    assert parent._error_formatter is sync_formatter


def test_a_mount_of_a_sync_formatter_into_an_error_page_api_leaves_it_as_it_was():
    parent = BoltAPI(error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]))
    child = BoltAPI(error_formatter=lambda error, _request: JSON({}, status_code=error.status))

    @child.get("/child")
    async def child_route():
        return {}

    routes = len(parent._routes)
    with pytest.raises(TypeError, match="requires an async error formatter"):
        parent.mount("/v", child)

    assert len(parent._routes) == routes
    assert parent._error_formatter is None
    assert isinstance(parent._error_formatter_middleware, DjangoMiddlewareStack)


def test_a_mounted_api_keeps_the_middleware_of_its_true_setting(settings):
    """True follows the child's own middleware, not the serving API's."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    child = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    @child.get("/x")
    async def x():
        return {}

    parent = BoltAPI()
    parent.mount("/v1", child)

    with TestClient(parent) as client:
        response = client.get("/v1/nope")

    assert response.status_code == 404
    assert isinstance(seen[0], HttpRequest)
    assert seen[0].session is not None


def test_an_empty_error_page_stack_formats_one_time():
    """An empty stack adds no chain, so the formatter runs once, not twice."""
    calls = []

    async def formatter(error, request):
        calls.append(1)
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([]),
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"custom": True}
    assert calls == [1]


def test_the_django_middleware_of_the_api_runs_as_one_stack(settings):
    """True combines several stacks into one chain, in their order."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    _RaisesOnceInRequest.calls = 0
    _order.clear()

    async def formatter(error, request):
        _order.append("formatter")
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[
            DjangoMiddlewareStack([SessionMiddleware, _RaisesOnceInRequest]),
            DjangoMiddlewareStack([_SecondRecorder]),
        ],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    # The first chain stopped at the raising hook. The error chain ran the
    # second stack after the first one.
    assert _order == ["second", "formatter"]


def test_mixed_django_wrappers_run_as_one_stack():
    """A plain DjangoMiddleware joins a stack of the error page."""
    _RaisesOnceInRequest.calls = 0
    _order.clear()

    async def formatter(error, request):
        _order.append("formatter")
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[
            DjangoMiddleware(_RaisesOnceInRequest),
            DjangoMiddlewareStack([_SecondRecorder]),
        ],
        error_formatter=formatter,
        error_formatter_middleware=True,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 500
    assert response.json() == {"custom": True}
    assert _order == ["second", "formatter"]


def test_error_formatter_middleware_true_rejects_a_wrapper_with_init_arguments():
    """A configured wrapper cannot join the combined stack, so this fails early."""

    class Configured(MiddlewareMixin):
        def __init__(self, get_response, flag):
            super().__init__(get_response)
            self.flag = flag

    with pytest.raises(ValueError, match="DjangoMiddleware"):
        BoltAPI(
            middleware=[DjangoMiddleware(Configured, flag=1), DjangoMiddlewareStack([SessionMiddleware])],
            error_formatter_middleware=True,
        )


def test_a_304_formatter_result_keeps_the_error_headers():
    """A 304 is not a redirect, so the challenge of the error still follows."""
    api = BoltAPI(error_formatter=lambda _error, _request: JSON({}, status_code=304))

    @api.get("/protected")
    async def protected():
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    with TestClient(api) as client:
        response = client.get("/protected")

    assert response.status_code == 304
    assert response.headers["www-authenticate"] == "Bearer"


def test_a_redirect_formatter_result_is_a_redirect():
    """A formatter can redirect, as a Django view can, with the Redirect response."""
    api = BoltAPI(error_formatter=lambda _error, _request: Redirect("/login"))

    with TestClient(api) as client:
        response = client.get("/nowhere", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/login"


def test_a_redirect_formatter_result_keeps_no_error_headers():
    """A redirect is the answer of the error page, so the challenge does not follow it."""
    api = BoltAPI(error_formatter=lambda _error, _request: Redirect("/login", status_code=302))

    @api.get("/protected")
    async def protected():
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    with TestClient(api) as client:
        response = client.get("/protected", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "/login"
    assert "www-authenticate" not in response.headers


class _Maintenance(MiddlewareMixin):
    answer = None

    def process_request(self, request):
        return _Maintenance.answer


def _error_page_with_short_circuit(answer):
    calls = []

    async def formatter(error, request):
        calls.append(1)
        return JSON({"custom": True}, status_code=error.status)

    _Maintenance.answer = answer
    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([_Maintenance]),
    )
    return api, calls


def test_a_success_short_circuit_of_the_error_page_reaches_the_client():
    """Django middleware can answer with a 2xx, and that answer wins."""
    api, calls = _error_page_with_short_circuit(HttpResponse("maintenance", status=200))

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 200
    assert response.content == b"maintenance"
    assert calls == []


def test_a_streaming_short_circuit_of_the_error_page_reaches_the_client():
    """A streaming answer of middleware is carried when the error has a route."""
    api, calls = _error_page_with_short_circuit(StreamingHttpResponse(iter([b"maintenance"]), status=503))

    @api.get("/x")
    async def x(request):
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 503
    assert response.content == b"maintenance"
    assert calls == []


# --- The request of the formatter, and the error chain -----------------------


async def _path_info_formatter(error, request) -> JSON:
    return JSON({"path": request.path, "path_info": request.path_info}, status_code=error.status)


def test_a_formatter_request_without_a_chain_has_the_script_name_paths(settings):
    """The formatter's Django request has the paths of the middleware chain under FORCE_SCRIPT_NAME."""
    settings.FORCE_SCRIPT_NAME = "/prefix"
    api = BoltAPI(error_formatter=_path_info_formatter, error_formatter_middleware=True)

    with TestClient(api) as client:
        response = client.get("/nope")

    # The path has the script name that the proxy strips; the path info does not, as in Django.
    assert response.json() == {"path": "/prefix/nope", "path_info": "/nope"}


def test_a_redirect_sets_one_location_header():
    """A lowercase location of the redirect replaces its url, instead of doubling it."""
    api = BoltAPI(error_formatter=lambda _error, _request: Redirect("/login", headers={"location": "/other"}))

    with TestClient(api) as client:
        response = client.get("/nowhere", follow_redirects=False)

    assert response.status_code == 307
    locations = [value for name, value in response.headers.multi_items() if name.lower() == "location"]
    assert locations == ["/other"]


def test_a_state_key_that_names_a_read_only_request_attribute_keeps_the_error_page():
    """A state key such as scheme cannot be set on the Django request, and must not lose the others."""

    async def formatter(error, request):
        return JSON({"tenant": getattr(request, "tenant", None)}, status_code=error.status)

    api = BoltAPI(error_formatter=formatter, error_formatter_middleware=True)

    @api.get("/x")
    async def x(request):
        request.state["tenant"] = "acme"
        request.state["scheme"] = "https"
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 500
    assert response.json() == {"tenant": "acme"}


class _CallsTheView:
    """A Django middleware that only calls the view."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


def test_the_chain_logs_an_exception_that_reaches_rust(caplog):
    """The chain path logs a Rust error from an exception as the direct path does."""
    api = BoltAPI(
        error_formatter=_ASYNC_FORMS["suspends"],
        error_formatter_middleware=DjangoMiddlewareStack([_CallsTheView]),
    )

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes("out")

    with TestClient(api, raise_server_exceptions=False) as client, caplog.at_level(logging.ERROR):
        response = client.get("/escape")

    assert response.status_code == 500
    records = [
        record
        for record in caplog.records
        if "Internal Server Error" in record.getMessage() and "_Escapes" in record.getMessage()
    ]
    assert len(records) == 1


def test_a_mounted_api_keeps_a_true_setting_with_no_stack():
    """A child with True and no Django middleware still gives its formatter a Django request."""
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    child = BoltAPI(error_formatter=formatter, error_formatter_middleware=True)

    @child.get("/x")
    async def x():
        return {}

    parent = BoltAPI()
    parent.mount("/v1", child)

    with TestClient(parent) as client:
        response = client.get("/v1/nope")

    assert response.status_code == 404
    assert isinstance(seen[0], HttpRequest)


def test_a_merged_api_keeps_a_true_setting_with_no_stack():
    """A merge with True and no Django middleware still gives the formatter a Django request."""
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"custom": True}, status_code=error.status)

    first = BoltAPI(error_formatter=formatter, error_formatter_middleware=True)
    merged = Command().merge_apis([("a.api", first), ("b.api", _api_with_route("/b"))])

    with TestClient(merged) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert isinstance(seen[0], HttpRequest)


def test_a_streaming_short_circuit_of_a_rust_error_closes_the_body():
    """Rust cannot send a stream back, so the body is closed and Rust's answer kept."""
    closed = []

    class _Body:
        def __iter__(self):
            return self

        def __next__(self):
            return b"maintenance"

        def close(self):
            closed.append("closed")

    api, calls = _error_page_with_short_circuit(StreamingHttpResponse(_Body(), status=503))

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert closed == ["closed"]
    assert calls == []


def test_the_session_of_the_error_chain_reaches_the_client(settings):
    """The cookie that SessionMiddleware saves on the error page comes back on the next request."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request.session.get("who"))
        request.session["who"] = "alice"
        return JSON({"custom": True}, status_code=error.status)

    api = BoltAPI(
        error_formatter=formatter,
        error_formatter_middleware=DjangoMiddlewareStack([SessionMiddleware]),
    )

    with TestClient(api) as client:
        first = client.get("/nope")
        second = client.get("/nope")

    assert first.status_code == second.status_code == 404
    assert seen == [None, "alice"]
