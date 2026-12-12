"""Tests for URL reversing of Bolt routes.

Covers route-name derivation (every derived name is taken verbatim from its
Python identifier, exactly like an explicit ``name=``), opt-in per-API
namespaces, Bolt-to-Django path conversion, and the reverse-only urlpatterns
that ``django_bolt.urls`` contributes to ``ROOT_URLCONF`` so Django's native
``reverse()`` resolves Bolt names.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest
from django.conf.urls.i18n import i18n_patterns
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import NoReverseMatch, URLResolver, is_valid_path, path, resolve, translate_url
from django.urls import reverse as django_reverse
from django.utils import translation

import django_bolt.urls as urls_module
from django_bolt import BoltAPI, ViewSet, action
from django_bolt.checks import language_prefix_check
from django_bolt.urls import _to_django_route, build_urlpatterns
from django_bolt.urls import reverse as bolt_reverse
from django_bolt.urls import reverse_lazy as bolt_reverse_lazy
from django_bolt.urls import translate_url as bolt_translate_url
from django_bolt.views import APIView

_urlconf_counter = 0


def _make_urlconf(api: BoltAPI) -> str:
    """Build a reverse-only urlconf from ``api`` and return its importable name.

    A unique module name per call keeps Django's ``get_resolver`` LRU cache from
    serving a stale resolver across tests.
    """
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = build_urlpatterns(api)
    sys.modules[name] = mod
    return name


def _route_metas(api: BoltAPI) -> list[dict]:
    """Return the handler metadata for every registered HTTP route."""
    return [api._handler_meta[handler_id] for _method, _path, handler_id, _fn in api._routes]


@pytest.fixture
def urlconf_factory():
    """Yield a ``_make_urlconf`` wrapper that cleans up its synthetic modules.

    Each call injects a module into ``sys.modules``; without teardown those
    accumulate for the whole session. This tracks every module it creates and
    pops them when the test finishes.
    """
    created: list[str] = []

    def make(api: BoltAPI) -> str:
        name = _make_urlconf(api)
        created.append(name)
        return name

    yield make
    for name in created:
        sys.modules.pop(name, None)


# --- Pure helpers ---------------------------------------------------------


@pytest.mark.parametrize(
    ("bolt_path", "expected"),
    [
        ("/missions/{id}", "missions/<id>"),
        ("/missions/{id:int}", "missions/<id>"),  # router ignores :int; reverse stays untyped
        ("/files/{path:path}", "files/<path:path>"),  # catch-all keeps Django's path converter
        ("/health", "health"),
        ("/", ""),
    ],
)
def test_to_django_route(bolt_path, expected):
    assert _to_django_route(bolt_path) == expected


# --- Import behavior ------------------------------------------------------

_PYTHON_DIR = Path(__file__).resolve().parents[1]


def test_api_importing_urls_helpers_does_not_autodiscover():
    """An API module may import django_bolt.urls helpers while it imports.

    Regression: urlpatterns was built at import time, so the helper import
    re-imported the API module before ``api`` existed (CommandError).
    """
    script = textwrap.dedent(
        """
        import django
        from django.conf import settings

        settings.configure(
            DEBUG=True,
            SECRET_KEY="test",
            ALLOWED_HOSTS=["*"],
            INSTALLED_APPS=[],
            BOLT_API=["tests.urls_circular_api:api"],
            USE_I18N=True,
            LANGUAGE_CODE="en",
        )
        django.setup()

        from tests.urls_circular_api import api

        assert api._routes, "the API registered its route"
        """
    )
    pythonpath = os.pathsep.join(filter(None, [str(_PYTHON_DIR), os.environ.get("PYTHONPATH")]))
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": pythonpath},
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_urlpatterns_requested_during_api_import_is_not_cached():
    """An API may read urlpatterns while it imports; the URLconf builds later.

    Regression: autodiscovery re-imported the API module and raised
    CommandError for the missing ``api`` attribute.
    """
    script = textwrap.dedent(
        """
        import django
        from django.conf import settings

        settings.configure(
            DEBUG=True,
            SECRET_KEY="test",
            ALLOWED_HOSTS=["*"],
            INSTALLED_APPS=[],
            BOLT_API=["tests.urls_partial_api:api"],
            USE_I18N=True,
            LANGUAGE_CODE="en",
        )
        django.setup()

        from tests.urls_partial_api import PATTERNS_AT_IMPORT, api

        import django_bolt.urls

        assert api._routes, "the API registered its route"
        assert PATTERNS_AT_IMPORT == [], "the partial URLconf is empty"
        assert django_bolt.urls.urlpatterns, "the URLconf builds after the import"
        """
    )
    pythonpath = os.pathsep.join(filter(None, [str(_PYTHON_DIR), os.environ.get("PYTHONPATH")]))
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": pythonpath},
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_urlpatterns_is_built_once_and_cached(monkeypatch):
    """The module builds urlpatterns on first access and caches the result."""
    builds = []
    sentinel = ["pattern"]
    monkeypatch.setattr(urls_module, "_urlpatterns", None)
    monkeypatch.setattr(urls_module, "_discover_urlpatterns", lambda: builds.append(1) or sentinel)

    assert urls_module.urlpatterns is sentinel
    assert urls_module.urlpatterns is sentinel
    assert len(builds) == 1


# --- Name derivation ------------------------------------------------------


def test_explicit_name_is_kept_verbatim():
    """An explicit name= must not be slugified (matches Django's path(name=...))."""
    api = BoltAPI()

    @api.get("/x", name="user_profile")
    def handler():
        return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "user_profile"
    assert meta["name_explicit"] is True


def test_derived_name_is_verbatim():
    """A derived name is the bare function identifier, untransformed (like Starlette)."""
    api = BoltAPI()

    @api.get("/y")
    def get_mission():
        return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "get_mission"
    assert meta["name_explicit"] is False


def test_namespace_is_opt_in():
    """No namespace= means a bare name; setting it namespaces every route."""
    bare = BoltAPI()

    @bare.get("/ping")
    def ping():
        return {}

    assert _route_metas(bare)[0]["namespace"] == ""

    namespaced = BoltAPI(namespace="missions")

    @namespaced.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    assert _route_metas(namespaced)[0]["namespace"] == "missions"


def test_unnamed_view_is_not_explicit():
    """A view()'s class-name fallback is the verbatim class name, and not explicit."""
    api = BoltAPI()

    @api.view("/items")
    class ItemView(APIView):
        async def get(self, request):
            return {}

        async def post(self, request):
            return {}

    metas = _route_metas(api)
    assert metas, "expected registered routes"
    assert all(m["name"] == "ItemView" for m in metas)
    assert all(m["name_explicit"] is False for m in metas)


def test_named_view_is_verbatim_and_explicit():
    api = BoltAPI()

    @api.view("/items", name="item_box")
    class ItemView(APIView):
        async def get(self, request):
            return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "item_box"
    assert meta["name_explicit"] is True


def test_viewset_action_names():
    api = BoltAPI()

    @api.viewset("/users", name="user")
    class UserViewSet(ViewSet):
        async def list(self, request):
            return []

        async def retrieve(self, request):
            return {}

        async def partial_update(self, request):
            return {}

    names = {m["name"] for m in _route_metas(api)}
    assert "user-list" in names
    assert "user-retrieve" in names
    assert "user-partial_update" in names
    assert all(m["name_explicit"] for m in _route_metas(api))


def test_unnamed_viewset_derives_class_name_and_is_not_explicit():
    api = BoltAPI()

    @api.viewset("/users")
    class UserViewSet(ViewSet):
        async def list(self, request):
            return []

    meta = _route_metas(api)[0]
    assert meta["name"] == "UserViewSet-list"
    assert meta["name_explicit"] is False


def test_custom_action_reverse_name():
    """@action routes reverse as {base}-{action}, taken verbatim from the method name."""
    api = BoltAPI()

    @api.viewset("/users", name="user")
    class UserViewSet(ViewSet):
        @action(["GET"], detail=False)
        async def recent(self, request):
            return []

    names = {m["name"] for m in _route_metas(api)}
    assert "user-recent" in names


def test_explicit_action_name_is_explicit_on_unnamed_viewset():
    """An @action(name=...) is user-intended, so it stays explicit even when the
    viewset base name is derived from the class name."""
    api = BoltAPI()

    @api.viewset("/users")
    class UserViewSet(ViewSet):
        @action(["GET"], detail=False, name="active")
        async def list_active(self, request):
            return []

    meta = next(m for m in _route_metas(api) if m["name"] == "UserViewSet-active")
    assert meta["name_explicit"] is True


# --- reverse() against the contributed urlpatterns ------------------------


def test_reverse_bare_name(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5}) == "/missions/5"


def test_reverse_namespaced(urlconf_factory):
    """A namespaced API is reversed as namespace:name, and only that way."""
    api = BoltAPI(namespace="missions")

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("missions:get_mission", urlconf=urlconf, kwargs={"id": 5}) == "/missions/5"
    with pytest.raises(NoReverseMatch):
        django_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5})


def test_reverse_catch_all_allows_slashes(urlconf_factory):
    """The path converter must accept slashes, matching Bolt's {*name} catch-all."""
    api = BoltAPI()

    @api.get("/files/{path:path}", name="serve_file")
    def serve_file(path: str):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("serve_file", urlconf=urlconf, kwargs={"path": "a/b/c.txt"}) == "/files/a/b/c.txt"


def test_reverse_unknown_name_raises(urlconf_factory):
    api = BoltAPI()

    @api.get("/ping", name="ping")
    def ping():
        return {}

    urlconf = urlconf_factory(api)
    with pytest.raises(NoReverseMatch):
        django_reverse("does_not_exist", urlconf=urlconf)


def test_same_path_multiple_methods_dedupes(urlconf_factory):
    """Two methods on one path share a name and must not collide-error."""
    api = BoltAPI()

    @api.get("/thing", name="thing")
    def read():
        return {}

    @api.post("/thing", name="thing")
    def write():
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("thing", urlconf=urlconf) == "/thing"


def test_duplicate_explicit_names_on_different_paths_raise():
    api = BoltAPI()

    @api.get("/a", name="dup")
    def a():
        return {}

    @api.post("/b", name="dup")
    def b():
        return {}

    with pytest.raises(ImproperlyConfigured):
        build_urlpatterns(api)


def test_explicit_name_overrides_derived_collision(urlconf_factory):
    """An explicit name wins over a derived name that resolves to the same key."""
    api = BoltAPI()

    # Derived name "thing" on /derived (non-explicit).
    @api.get("/derived", name=None)
    def thing():
        return {}

    # Explicit name "thing" on /explicit.
    @api.get("/explicit", name="thing")
    def other():
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("thing", urlconf=urlconf) == "/explicit"


# --- Language-prefixed routes ---------------------------------------------

_LANGUAGE_SETTINGS = {
    "BOLT_LANGUAGE_PREFIX": "lang",
    "LANGUAGE_CODE": "en",
    "LANGUAGES": [("en", "English"), ("es", "Spanish")],
}


def _localized_api() -> BoltAPI:
    """An API with localized and regular routes."""
    api = BoltAPI()

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    @api.get("/{lang}/items", name="items")
    def items(lang: str):
        return {}

    @api.get("/health", name="health")
    def health():
        return {}

    @api.get("/items/{lang}", name="items_by_lang")
    def items_by_lang(lang: str):
        return {}

    return api


def _ping_api() -> BoltAPI:
    api = BoltAPI()

    @api.get("/ping", name="ping")
    def ping():
        return {}

    return api


def test_no_language_prefix_keeps_patterns_flat(urlconf_factory):
    """Without the setting, the patterns are unchanged and have no i18n resolver."""
    urlconf = urlconf_factory(_localized_api())
    patterns = sys.modules[urlconf].urlpatterns
    assert patterns
    assert all(not isinstance(pattern, URLResolver) for pattern in patterns)
    assert django_reverse("items", urlconf=urlconf, kwargs={"lang": "en"}) == "/en/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_wraps_localized_routes_in_i18n_resolver(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    patterns = sys.modules[urlconf].urlpatterns
    assert isinstance(patterns[-1], URLResolver)
    assert all(not isinstance(pattern, URLResolver) for pattern in patterns[:-1])


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_localizes_only_the_first_segment(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert bolt_reverse("items", urlconf=urlconf) == "/es/items"
        assert bolt_reverse("health", urlconf=urlconf) == "/health"
        # {lang} is not the first segment, so it stays a normal path parameter.
        assert bolt_reverse("items_by_lang", urlconf=urlconf, lang="es") == "/items/es"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_default_language_is_prefixed(urlconf_factory):
    """prefix_default_language=True gives the default language a prefix too."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("en"):
        assert bolt_reverse("items", urlconf=urlconf) == "/en/items"
    with translation.override("es"):
        assert bolt_reverse("items", urlconf=urlconf) == "/es/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_home_strips_trailing_slash(urlconf_factory):
    """i18n_patterns makes the empty route "/en/"; Bolt serves "/en"."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("en"):
        assert django_reverse("home", urlconf=urlconf) == "/en/"
        assert bolt_reverse("home", urlconf=urlconf) == "/en"
    with translation.override("es"):
        assert django_reverse("home", urlconf=urlconf) == "/es/"
        assert bolt_reverse("home", urlconf=urlconf) == "/es"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_translate_url(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf):
        # translate_url resolves the path in the active language, then reverses
        # it in the target language.
        with translation.override("en"):
            assert translate_url("/en/items", "es") == "/es/items"
        with translation.override("es"):
            assert translate_url("/es/items", "en") == "/en/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_root(urlconf_factory):
    """The wrapper translates the bare root, which django.urls.translate_url cannot."""
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert translate_url("/en", "es") == "/en"  # Django's version cannot resolve it
        assert bolt_translate_url("/en", "es") == "/es"
        assert bolt_translate_url("/en/", "es") == "/es"
    with override_settings(ROOT_URLCONF=urlconf), translation.override("es"):
        assert bolt_translate_url("/es", "en") == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_keeps_path_and_query(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert bolt_translate_url("/en/items?a=1", "es") == "/es/items?a=1"
        assert bolt_translate_url("/unknown", "es") == "/unknown"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_reverse_lazy(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert str(bolt_reverse_lazy("items", urlconf=urlconf)) == "/es/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_namespaced(urlconf_factory):
    api = BoltAPI(namespace="items")

    @api.get("/{lang}/items/{id}", name="detail")
    def detail(lang: str, id: int):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("es"):
        assert bolt_reverse("items:detail", urlconf=urlconf, id=5) == "/es/items/5"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_catch_all(urlconf_factory):
    api = BoltAPI()

    @api.get("/{lang}/files/{path:path}", name="serve_file")
    def serve_file(lang: str, path: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert bolt_reverse("serve_file", urlconf=urlconf, path="a/b/c.txt") == "/en/files/a/b/c.txt"


@pytest.mark.parametrize("value", [True, "", "bad/name", "bad{name}", "bad:name", 3])
def test_invalid_language_prefix_raises(value):
    with override_settings(BOLT_LANGUAGE_PREFIX=value), pytest.raises(ImproperlyConfigured):
        build_urlpatterns(_ping_api())


def test_language_prefix_needs_use_i18n():
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", USE_I18N=False), pytest.raises(ImproperlyConfigured):
        build_urlpatterns(_ping_api())


def test_language_root_keeps_slash_without_setting(urlconf_factory):
    """Without BOLT_LANGUAGE_PREFIX, reverse() does not correct a "/en/" route."""
    api = BoltAPI(trailing_slash="keep")

    @api.get("/{lang}/", name="lang_root")
    def lang_root(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    assert bolt_reverse("lang_root", urlconf=urlconf, lang="en") == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_registered_trailing_slash_is_kept(urlconf_factory):
    """The trailing slash of a route comes from BoltAPI(trailing_slash=...)."""
    api = BoltAPI(trailing_slash="keep")

    @api.get("/{lang}/items/", name="items")
    def items(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert bolt_reverse("items", urlconf=urlconf) == "/en/items/"


def test_bolt_reverse_unfolded_kwargs(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert bolt_reverse("get_mission", urlconf=urlconf, id=5) == "/missions/5"


def test_bolt_reverse_query_and_fragment(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    url = bolt_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5}, query={"a": "1"}, fragment="top")
    assert url == "/missions/5?a=1#top"


def test_bolt_reverse_rejects_duplicate_args(urlconf_factory):
    urlconf = urlconf_factory(_ping_api())
    with pytest.raises(TypeError):
        bolt_reverse("ping", "positional", urlconf=urlconf, args=[1])


def test_bolt_reverse_rejects_duplicate_kwargs(urlconf_factory):
    urlconf = urlconf_factory(_ping_api())
    with pytest.raises(TypeError):
        bolt_reverse("ping", urlconf=urlconf, kwargs={"id": 5}, id=5)


# --- Slash-less language root ---------------------------------------------


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_resolves_without_slash(urlconf_factory):
    """The i18n root only matches "/en/"; the real "/en" pattern also exists."""
    urlconf = urlconf_factory(_localized_api())
    assert resolve("/en", urlconf=urlconf).url_name == "home"
    assert resolve("/es", urlconf=urlconf).url_name == "home"
    assert is_valid_path("/en", urlconf=urlconf)
    assert is_valid_path("/en/", urlconf=urlconf)
    assert not is_valid_path("/xx", urlconf=urlconf)


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_reverse_prefers_i18n_pattern(urlconf_factory):
    """reverse() without a language kwarg must keep the i18n pattern."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert django_reverse("home", urlconf=urlconf) == "/es/"
        assert django_reverse("home", urlconf=urlconf, kwargs={"lang": "en"}) == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_namespaced_needs_slash(urlconf_factory):
    """A namespaced root has no slash-less twin.

    A second include with the same instance namespace would hide the i18n
    pattern from reverse(), so the twin exists for flat roots only.
    """
    api = BoltAPI(namespace="shop")

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    assert resolve("/en/", urlconf=urlconf).namespace == "shop"
    assert not is_valid_path("/en", urlconf=urlconf)
    with translation.override("en"):
        assert django_reverse("shop:home", urlconf=urlconf) == "/en/"


# --- prefix_default_language=False is rejected ----------------------------


def _i18n_urlconf(prefix_default_language: bool) -> str:
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_i18n_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = i18n_patterns(path("x/", lambda _request: None), prefix_default_language=prefix_default_language)
    sys.modules[name] = mod
    return name


def test_prefix_default_language_false_is_an_error():
    urlconf = _i18n_urlconf(False)
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf):
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E001"]


def test_prefix_default_language_true_is_fine():
    urlconf = _i18n_urlconf(True)
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf):
        assert language_prefix_check(None) == []


def test_language_prefix_check_without_setting():
    urlconf = _i18n_urlconf(False)
    with override_settings(ROOT_URLCONF=urlconf):
        assert language_prefix_check(None) == []


# --- OpenAPI docs routes --------------------------------------------------

_OPENAPI_SETTINGS = {**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:api"]}


def _patterns_urlconf(patterns) -> str:
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_patterns_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = patterns
    sys.modules[name] = mod
    return name


@override_settings(**_OPENAPI_SETTINGS)
def test_openapi_routes_are_mirrored_with_language_prefix():
    """Every docs route the registrar serves is a valid path, outside i18n."""
    urlconf = _patterns_urlconf(urls_module._discover_urlpatterns())
    for docs_path in ("/docs", "/docs/openapi.json", "/docs/openapi.yaml", "/docs/redoc", "/docs/scalar"):
        assert is_valid_path(docs_path, urlconf), docs_path


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:disabled_api"]})
def test_disabled_openapi_adds_no_docs_patterns():
    urlconf = _patterns_urlconf(urls_module._discover_urlpatterns())
    assert not is_valid_path("/docs", urlconf)
    assert not is_valid_path("/docs/openapi.json", urlconf)
