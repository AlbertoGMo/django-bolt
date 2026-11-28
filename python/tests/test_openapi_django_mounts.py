"""OpenAPI discovery for Django ASGI mounts."""

from __future__ import annotations

import sys
from functools import wraps

import pytest
from django.http import HttpResponse, JsonResponse
from django.test import override_settings
from django.urls import include, path, re_path
from django.views import View
from django.views.decorators.http import require_POST
from openapi_spec_validator import validate

from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi.schema_generator import OpenAPIStrictError, SchemaGenerator


async def asgi_app(scope, receive, send):
    """Minimal ASGI app used only for mount registration."""


def manifest(request):
    """Return the web manifest."""
    return JsonResponse({})


@require_POST
def create_thing(request):
    """Create a thing."""
    return HttpResponse("ok")


def custom_decorator(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        return view(request, *args, **kwargs)

    return wrapper


@custom_decorator
@require_POST
def wrapped_create(request):
    """Create a wrapped thing."""
    return HttpResponse("ok")


def undocumented(request):
    return HttpResponse("ok")


class ThingView(View):
    """Read or delete one thing."""

    def get(self, request, thing_id):
        return HttpResponse("ok")

    def delete(self, request, thing_id):
        return HttpResponse("ok")


app_name = "mount_fixture"

plugin_patterns = [
    path("manifest.json", manifest, name="manifest"),
    path("actions/create/", create_thing, name="create-thing"),
    path("actions/wrapped/", wrapped_create, name="wrapped-create"),
    path("undocumented/", undocumented, name="undocumented-view"),
    path("things/<int:thing_id>/", ThingView.as_view(), name="thing-detail"),
    re_path(r"^regex/(?P<code>\d+)/$", manifest, name="regex-detail"),
]

urlpatterns = [
    path("plugins/", include((plugin_patterns, app_name), namespace="plugins")),
]


def _schema(api):
    return SchemaGenerator(api, api._openapi_config).generate().to_schema()


def _new_api(**kwargs):
    return BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1"), **kwargs)


def test_django_mount_is_not_documented_by_default():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" not in spec["paths"]


def test_django_mount_discovers_conservative_operations():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["summary"] == "Return the web manifest."
    assert operation["operationId"] == "plugins_get_manifest"
    assert operation["tags"] == ["plugins"]
    assert operation["responses"] == {"200": {"description": "Successful response"}}


def test_django_path_converters_and_methods_are_documented():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    detail = spec["paths"]["/plugins/things/{thing_id}/"]
    assert set(detail) == {"get", "delete"}
    assert detail["get"]["summary"] == "Read or delete one thing."
    parameter = detail["get"]["parameters"][0]
    assert parameter["name"] == "thing_id"
    assert parameter["in"] == "path"
    assert parameter["required"] is True
    assert parameter["schema"] == {"type": "integer"}

    create = spec["paths"]["/plugins/actions/create/"]
    assert set(create) == {"post"}
    assert create["post"]["summary"] == "Create a thing."


def test_bolt_route_overrides_django_operation():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.get("/plugins/manifest.json")
        async def bolt_manifest():
            """Bolt manifest."""
            return {"source": "bolt"}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["summary"] == "Bolt manifest."
    assert operation["operationId"] == "get_bolt_manifest"


def test_bolt_route_can_add_a_method_to_a_django_path():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()

        @api.post("/plugins/manifest.json")
        async def replace_manifest():
            """Replace the web manifest."""
            return {"source": "bolt"}

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    path_item = spec["paths"]["/plugins/manifest.json"]
    assert path_item["get"]["summary"] == "Return the web manifest."
    assert path_item["post"]["operationId"] == "post_replace_manifest"


def test_exclude_paths_applies_to_django_mount_operations():
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(
                title="Django mounts",
                version="1",
                exclude_paths=["/plugins/actions"],
            )
        )
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/actions/create/" not in spec["paths"]
    assert "/plugins/manifest.json" in spec["paths"]


def test_explicit_django_mount_wins_over_api_include_in_schema():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api(include_in_schema=False)
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


def test_clear_root_path_false_prefixes_root_patterns(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", plugin_patterns, raising=False)

    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)

        spec = _schema(api)

    assert "/plugins/manifest.json" in spec["paths"]


@pytest.mark.parametrize("include_in_schema", [True, False])
def test_mount_django_accepts_boolean_include_in_schema(include_in_schema):
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django(
            "/plugins",
            app=asgi_app,
            clear_root_path=True,
            include_in_schema=include_in_schema,
        )

        assert api._asgi_mount_openapi["/plugins"]["include_in_schema"] is include_in_schema


def test_regex_named_group_becomes_string_path_parameter():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/regex/{code}/"]["get"]
    assert operation["parameters"][0]["name"] == "code"
    assert operation["parameters"][0]["schema"] == {"type": "string"}


def test_mounted_api_copies_django_mount_documentation(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "urlpatterns", plugin_patterns, raising=False)

    with override_settings(ROOT_URLCONF=__name__):
        child = _new_api()
        child.mount_django("/plugins", app=asgi_app, clear_root_path=False, include_in_schema=True)

        parent = _new_api()
        parent.mount("/child", child)

        spec = _schema(parent)

    assert "/child/plugins/manifest.json" in spec["paths"]


def test_strict_reports_shadowed_django_operation():
    with override_settings(ROOT_URLCONF=__name__):
        api = BoltAPI(
            openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True),
        )

        @api.get("/plugins/manifest.json")
        async def bolt_manifest() -> str:
            """Bolt manifest."""
            return "ok"

        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        with pytest.raises(OpenAPIStrictError) as error:
            _schema(api)

    assert "mounted Django operation shadowed by a Bolt route" in str(error.value)


def test_generated_django_operations_form_valid_openapi():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    validate(spec)


def test_discovered_operation_marks_unknown_inputs():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/manifest.json"]["get"]
    assert operation["x-django-openapi-unknown-inputs"] is True
    assert "not described by the Django URLconf" in operation["description"]


def test_discovered_post_operation_marks_unknown_request_body():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/actions/create/"]["post"]
    assert operation["requestBody"]["content"] == {}
    assert "not described by the Django URLconf" in operation["requestBody"]["description"]


def test_missing_docstring_uses_url_name_for_summary():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    operation = spec["paths"]["/plugins/undocumented/"]["get"]
    assert operation["summary"] == "Undocumented View"
    assert operation["operationId"] == "plugins_get_undocumented_view"


def test_wrapped_require_http_methods_view_keeps_post_method():
    with override_settings(ROOT_URLCONF=__name__):
        api = _new_api()
        api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

        spec = _schema(api)

    assert set(spec["paths"]["/plugins/actions/wrapped/"]) == {"post"}


def test_unreadable_urlconf_reports_strict_diagnostic():
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Django mounts", version="1", strict=True))
    api.mount_django("/plugins", app=asgi_app, clear_root_path=True, include_in_schema=True)

    with (
        override_settings(ROOT_URLCONF="missing_urlconf_for_django_mount_openapi"),
        pytest.raises(OpenAPIStrictError) as error,
    ):
        _schema(api)

    assert "could not inspect Django URL patterns" in str(error.value)


def test_mount_django_rejects_non_bool_include_in_schema():
    api = _new_api()

    with pytest.raises(TypeError, match="include_in_schema must be a bool"):
        api.mount_django("/plugins", app=asgi_app, include_in_schema="yes")
