"""Tests for LanguagePrefixMiddleware.

The middleware stops a Bolt catch-all route from serving a path whose first
segment is not a language. Its 404 response lets LocaleMiddleware redirect to
the URL of the negotiated language.
"""

from __future__ import annotations

import sys
import types
from contextlib import contextmanager

import pytest
from django.conf.urls.i18n import i18n_patterns
from django.test import override_settings
from django.urls import URLResolver
from django.utils.translation import get_language_from_path

from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig
from django_bolt.responses import Response
from django_bolt.shortcuts import render_error_template
from django_bolt.testing import TestClient
from django_bolt.urls import build_urlpatterns

_LANGUAGES = [("en", "English"), ("es", "Spanish")]
_MIDDLEWARE = ["django_bolt.middleware.language.LanguagePrefixMiddleware"]
_urlconf_counter = 0


def _api() -> BoltAPI:
    """An API with localized catch-all routes and flat routes."""
    api = BoltAPI(django_middleware=_MIDDLEWARE)

    @api.get("/{lang}", name="home")
    async def home(lang: str):
        return {"route": "home", "lang": lang}

    @api.get("/{lang}/about", name="about")
    async def about(lang: str):
        return {"route": "about", "lang": lang}

    @api.get("/health", name="health")
    async def health():
        return {"route": "health"}

    @api.get("/files/{path:path}", name="file")
    async def file(path: str):
        return {"route": "file", "path": path}

    return api


def _urlconf(
    api: BoltAPI,
    *,
    language_prefix: str | None,
    prefix_default_language: bool,
) -> str:
    """Build the reverse-only urlconf of ``api`` and register it as a module."""
    patterns = build_urlpatterns(api)
    if language_prefix is None or prefix_default_language:
        return _register_urlconf(patterns)
    # django_bolt.urls always prefixes the default language. Rebuild the
    # resolver with the other configuration to document that limit.
    flat = [pattern for pattern in patterns if not isinstance(pattern, URLResolver)]
    resolver = next(pattern for pattern in patterns if isinstance(pattern, URLResolver))
    return _register_urlconf([*flat, *i18n_patterns(*resolver.url_patterns, prefix_default_language=False)])


def _register_urlconf(patterns) -> str:
    """Register ``patterns`` as the urlpatterns of a new module and return its name."""
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_language_middleware_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = patterns
    sys.modules[name] = mod
    return name


@contextmanager
def _client_for(
    api: BoltAPI,
    *,
    language_prefix: str | None = "lang",
    prefix_default_language: bool = True,
):
    overrides = {
        "LANGUAGE_CODE": "en",
        "LANGUAGES": _LANGUAGES,
        "BOLT_LANGUAGE_PREFIX": language_prefix,
    }
    with override_settings(**overrides):
        urlconf = _urlconf(
            api,
            language_prefix=language_prefix,
            prefix_default_language=prefix_default_language,
        )
    with override_settings(ROOT_URLCONF=urlconf, **overrides), TestClient(api) as client:
        yield client


@pytest.mark.parametrize(
    ("label", "method", "path", "headers", "expected_status", "expected_location"),
    [
        ("valid prefix", "get", "/en/about", {}, 200, None),
        ("other valid prefix", "get", "/es/about", {}, 200, None),
        ("home", "get", "/en", {}, 200, None),
        ("trailing slash", "get", "/en/", {}, 308, "/en"),
        ("missing prefix", "get", "/about", {}, 302, "/en/about"),
        ("missing prefix, es header", "get", "/about", {"accept-language": "es"}, 302, "/es/about"),
        ("unknown language", "get", "/xx/about", {}, 404, None),
        ("query string", "get", "/about?page=2", {}, 302, "/en/about?page=2"),
        ("flat route", "get", "/health", {}, 200, None),
        ("file route", "get", "/files/a/b.txt", {}, 200, None),
        # No route matches "/", so the Rust router answers and no middleware runs.
        ("unmatched root", "get", "/", {}, 404, None),
        ("POST is not redirected", "post", "/about", {}, 404, None),
        ("non-HTML is redirected", "get", "/about", {"accept": "application/json"}, 302, "/en/about"),
    ],
)
def test_matrix(label, method, path, headers, expected_status, expected_location):
    with _client_for(_api()) as client:
        response = getattr(client, method)(path, headers=headers, follow_redirects=False)
    assert response.status_code == expected_status, label
    assert response.headers.get("location") == expected_location, label


def test_namespaced_route():
    api = BoltAPI(namespace="shop", django_middleware=_MIDDLEWARE)

    @api.get("/{lang}/shop/{id}", name="detail")
    async def detail(lang: str, id: int):
        return {"route": "detail", "lang": lang, "id": id}

    with _client_for(api) as client:
        assert client.get("/en/shop/5").status_code == 200
        response = client.get("/xx/shop/5", follow_redirects=False)
    assert response.status_code == 404


def test_prefix_default_language_false_is_not_supported():
    """django_bolt.urls always prefixes the default language.

    With ``prefix_default_language=False``, Django treats the unprefixed path
    as the default-language URL and forces the default language. Bolt still
    needs the ``{lang}`` segment, so the request matches the catch-all route
    and the home handler serves it. Option 2 (a direct redirect) could handle
    this configuration, but the URLconf mirror must also change.
    """
    with _client_for(_api(), prefix_default_language=False) as client:
        response = client.get("/about", headers={"accept-language": "es"}, follow_redirects=False)
    assert response.status_code == 200
    assert response.json()["route"] == "home"


def test_setting_is_optional():
    """Without BOLT_LANGUAGE_PREFIX the middleware does nothing."""
    with _client_for(_api(), language_prefix=None) as client:
        response = client.get("/about")
    assert response.status_code == 200
    assert response.json()["route"] == "home"


def test_error_formatter_localizes_unmatched_paths():
    """An unmatched path never reaches middleware, but the formatter runs."""

    def formatter(error, request):
        language = get_language_from_path(request.path) or "en"
        messages = {"en": "Not found", "es": "No encontrado"}
        return Response({"message": messages[language]}, status_code=error.status)

    api = BoltAPI(error_formatter=formatter)

    @api.get("/{lang}/about", name="about")
    async def about(lang: str):
        return {}

    with _client_for(api) as client:
        english = client.get("/missing/deep")
        spanish = client.get("/es/missing/deep")
    assert english.json() == {"message": "Not found"}
    assert spanish.json() == {"message": "No encontrado"}


_TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "OPTIONS": {
            "loaders": [
                ("django.template.loaders.locmem.Loader", {"404.html": "<h1>Not found</h1>"}),
            ],
        },
    },
]


@override_settings(TEMPLATES=_TEMPLATES)
def test_error_formatter_renders_template_with_middleware():
    """The documented pattern: an async formatter that calls render_error_template()."""

    async def formatter(error, request):
        return await render_error_template(request, "404.html", error=error)

    api = BoltAPI(error_formatter=formatter)

    @api.get("/{lang}/about", name="about")
    async def about(lang: str):
        return {}

    with _client_for(api) as client:
        response = client.get("/missing/deep")
    assert response.status_code == 404
    assert response.text == "<h1>Not found</h1>"


def _openapi_api() -> BoltAPI:
    """An API with localized routes and the OpenAPI docs routes."""
    api = BoltAPI(
        django_middleware=_MIDDLEWARE,
        openapi_config=OpenAPIConfig(title="Test API", version="1.0.0", path="/docs"),
    )

    @api.get("/{lang}/about", name="about")
    async def about(lang: str):
        return {"route": "about", "lang": lang}

    api._register_openapi_routes()
    return api


def test_openapi_routes_pass_the_language_middleware():
    """The docs routes resolve, so the middleware does not reject them."""
    with _client_for(_openapi_api()) as client:
        root = client.get("/docs", follow_redirects=False)
        schema = client.get("/docs/openapi.json")
        redoc = client.get("/docs/redoc")
    assert root.status_code == 200
    assert schema.status_code == 200
    assert redoc.status_code == 200
