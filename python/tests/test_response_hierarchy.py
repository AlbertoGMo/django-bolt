"""The native response hierarchy and the migration errors for old names."""

from __future__ import annotations

import importlib
import re

import pytest

import django_bolt
from django_bolt.middleware_response import MiddlewareResponse
from django_bolt.responses import (
    BoltResponse,
    BufferedFileResponse,
    EventSourceResponse,
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

_MIGRATIONS = (
    ("CookieMixin", "BoltResponse"),
    ("File", "BufferedFileResponse"),
    ("HTML", "HTMLResponse"),
    ("JSON", "JSONResponse"),
    ("PlainText", "PlainTextResponse"),
    ("Redirect", "RedirectResponse"),
)


@pytest.mark.parametrize(("old", "new"), _MIGRATIONS)
@pytest.mark.parametrize("module", ("django_bolt", "django_bolt.responses"))
def test_old_response_names_raise_a_migration_error(module: str, old: str, new: str) -> None:
    module_object = importlib.import_module(module)

    with pytest.raises(ImportError, match=rf"{re.escape(module_object.__name__)}\.{old} was renamed to {new}"):
        getattr(module_object, old)


@pytest.mark.parametrize(("old", "new"), _MIGRATIONS)
def test_old_response_names_are_not_exported(old: str, new: str) -> None:
    assert old not in django_bolt.__all__
    assert old not in importlib.import_module("django_bolt.responses").__all__


def test_upload_file_is_not_a_response_name() -> None:
    responses = importlib.import_module("django_bolt.responses")

    assert "UploadFile" not in responses.__all__
    assert "UploadFile" in django_bolt.__all__
    assert django_bolt.UploadFile is importlib.import_module("django_bolt.datastructures").UploadFile


def test_upload_file_in_responses_gives_a_move_error() -> None:
    responses = importlib.import_module("django_bolt.responses")
    name = "UploadFile"

    with pytest.raises(ImportError, match=r"django_bolt\.responses\.UploadFile was moved to django_bolt\.UploadFile"):
        getattr(responses, name)


@pytest.mark.parametrize("module", ("django_bolt", "django_bolt.responses"))
def test_other_missing_names_keep_the_normal_error(module: str) -> None:
    module_object = importlib.import_module(module)

    name = "NoSuchName"
    with pytest.raises(AttributeError, match=name):
        getattr(module_object, name)


def test_all_native_responses_inherit_from_bolt_response(tmp_path) -> None:
    path = tmp_path / "report.txt"
    path.write_text("report", encoding="utf-8")
    responses = (
        Response({"ok": True}),
        JSONResponse({"ok": True}),
        PlainTextResponse("ok"),
        HTMLResponse("<p>ok</p>"),
        RedirectResponse("/next"),
        BufferedFileResponse(str(path)),
        FileResponse(str(path)),
        StreamingResponse(iter([b"ok"])),
        EventSourceResponse(iter([{"ok": True}])),
        MiddlewareResponse(200, {}, b"ok"),
    )

    for response in responses:
        assert isinstance(response, BoltResponse)


def test_response_stays_the_generic_body_response() -> None:
    assert not issubclass(JSONResponse, Response)
    assert not issubclass(HTMLResponse, Response)
    assert not issubclass(StreamingResponse, Response)


def test_cookie_methods_come_from_the_base() -> None:
    response = JSONResponse({"ok": True})

    assert response.set_cookie("session", "abc").delete_cookie("session") is response


def test_canonical_names_are_exported() -> None:
    for name in (
        "BoltResponse",
        "Response",
        "JSONResponse",
        "PlainTextResponse",
        "HTMLResponse",
        "RedirectResponse",
        "BufferedFileResponse",
        "FileResponse",
        "StreamingResponse",
        "EventSourceResponse",
    ):
        assert name in django_bolt.__all__
        assert getattr(django_bolt, name) is getattr(importlib.import_module("django_bolt.responses"), name)
