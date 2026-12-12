"""Reverse-only URLconf for Django-Bolt routes.

Bolt routes live in the Rust matchit router, not in Django's URLconf, so
Django's ``reverse()`` can't see them. Include this module in your project's
``ROOT_URLCONF`` to register a reverse-only entry for every named Bolt route::

    # urls.py
    from django.urls import include, path

    urlpatterns = [
        path("", include("django_bolt.urls")),
        ...
    ]

With that in place, ``django.urls.reverse``/``reverse_lazy`` and the ``{% url %}``
template tag resolve Bolt route names natively -- converters, namespaces,
``args``/``kwargs`` and ``query``/``fragment`` all come from Django's own
resolver. The registered views never run (Bolt serves these paths in Rust);
they exist solely so Django can reverse the names.

Namespaces are opt-in, like Django's ``app_name``: pass ``namespace=`` to a
``BoltAPI`` and its routes reverse as ``reverse("<namespace>:<name>")``.

Language prefixes
-----------------
Set ``BOLT_LANGUAGE_PREFIX`` to the name of the Bolt path parameter that starts
a localized route. For example, ``"lang"`` matches ``/{lang}/items``::

    # settings.py
    BOLT_LANGUAGE_PREFIX = "lang"

This module then removes that first segment from each localized route, and it
registers the route in ``i18n_patterns()`` with the default language prefixed.
The other routes stay unchanged. Django's ``reverse()``, ``translate_url()``
and ``LocaleMiddleware`` then see the language-prefixed structure that Bolt
serves. This setting needs ``USE_I18N = True``.

Django allows ``i18n_patterns()`` only in the root URLconf. With this setting,
add the patterns at the root and do not use ``include()``::

    # urls.py
    from django_bolt.urls import urlpatterns as bolt_urlpatterns

    urlpatterns = [*bolt_urlpatterns, ...]

``reverse()`` in this module delegates to ``django.urls.reverse``. It also
accepts route kwargs directly, so ``reverse("item-detail", item_id=...)`` works
like ``reverse("item-detail", kwargs={"item_id": ...})``. For the bare language root it
removes the trailing slash that ``i18n_patterns()`` adds, so the home route
reverses to ``"/en"`` as Bolt serves it. The other routes keep the trailing
slash of their registered path, which comes from ``BoltAPI(trailing_slash=...)``.
``reverse_lazy()`` and ``translate_url()`` are also exported, with the same
language-root correction.
"""

from __future__ import annotations

import re
import sys
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.core.exceptions import ImproperlyConfigured
from django.urls import include, register_converter
from django.urls import path as _path
from django.urls import reverse as _django_reverse
from django.urls import translate_url as _django_translate_url
from django.utils.functional import lazy
from django.utils.translation import get_language, get_language_from_path

from django_bolt.management.commands.runbolt import Command as _Runbolt

# Bolt path params use matchit ``{name}`` syntax. Only ``{name:path}`` is special
# (a catch-all that matches ``/``); the router ignores every other ``:type``, so we
# map catch-alls to Django's ``path`` converter and leave the rest untyped.
_PARAM_RE = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")

# Arguments of ``django.urls.reverse``. Every other keyword argument is a route
# keyword argument.
_REVERSE_KEYWORDS = frozenset({"urlconf", "args", "kwargs", "current_app", "query", "fragment"})

# Characters that cannot be part of a Bolt path parameter name.
_INVALID_PREFIX_CHARS = frozenset("{}/:")

# The converter of the slash-less language root. It accepts only the codes that
# Django's language-prefix resolution accepts.
_LANGUAGE_CONVERTER = "bolt_language"


class _LanguageConverter:
    regex = r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{4})?"

    def to_python(self, value: str) -> str:
        if not get_language_from_path(f"/{value}/"):
            raise ValueError(value)
        return value

    def to_url(self, value: str) -> str:
        if not get_language_from_path(f"/{value}/"):
            raise ValueError(value)
        return value


_converter_registered = False


def _register_language_converter() -> None:
    """Register the converter once. Django rejects a second registration."""
    global _converter_registered
    if not _converter_registered:
        register_converter(_LanguageConverter, _LANGUAGE_CONVERTER)
        _converter_registered = True


def _to_django_route(bolt_path: str) -> str:
    """Convert a Bolt path to a Django route: ``/files/{p:path}`` -> ``files/<path:p>``."""

    def _convert(match: re.Match) -> str:
        name, converter = match.group(1), match.group(2)
        return f"<path:{name}>" if converter == "path" else f"<{name}>"

    return _PARAM_RE.sub(_convert, bolt_path).lstrip("/")


def _reverse_only_view(*args, **kwargs):  # pragma: no cover - never invoked
    raise RuntimeError("django_bolt reverse-only view should never be called")


def _language_prefix() -> str | None:
    """Read and validate ``BOLT_LANGUAGE_PREFIX``."""
    prefix = getattr(settings, "BOLT_LANGUAGE_PREFIX", None)
    if prefix is None:
        return None
    if not isinstance(prefix, str) or not prefix or _INVALID_PREFIX_CHARS.intersection(prefix):
        raise ImproperlyConfigured(
            "BOLT_LANGUAGE_PREFIX must be unset or a Bolt path parameter name without '{', '}', '/' or ':', "
            f"got {prefix!r}."
        )
    if not settings.USE_I18N:
        raise ImproperlyConfigured("BOLT_LANGUAGE_PREFIX needs USE_I18N=True.")
    return prefix


def _is_localized(route: str, prefix: str) -> bool:
    """Return whether the Django ``route`` starts with the ``<prefix>`` segment."""
    first, _, _rest = route.partition("/")
    return first == f"<{prefix}>"


def _strip_language_prefix(route: str, prefix: str) -> str:
    """Remove the leading ``<prefix>`` segment from the Django ``route``."""
    return route.removeprefix(f"<{prefix}>").lstrip("/")


def _strip_language_root_slash(url: str, language: str | None = None) -> str:
    """Drop the slash that ``i18n_patterns()`` adds to the bare language root.

    The prefix of ``i18n_patterns()`` ends with a slash, so the empty route
    reverses to ``"/en/"``. Bolt serves the root as ``"/en"``, unless the API
    appends a trailing slash. A route with a registered trailing slash keeps it,
    because only the bare root is corrected here.
    """
    if getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is None:
        return url
    scheme, netloc, path, query, fragment = urlsplit(url)
    language = language or get_language() or settings.LANGUAGE_CODE
    if path == f"/{language}/":
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, query, fragment))


def reverse(viewname, *args, **kwargs) -> str:
    """Reverse ``viewname`` and correct the trailing slash of the language root.

    Passes ``urlconf``, ``args``, ``kwargs``, ``current_app``, ``query`` and
    ``fragment`` to ``django.urls.reverse``. Every other keyword argument
    becomes a route keyword argument.
    """
    reverse_kwargs = {key: kwargs.pop(key) for key in tuple(kwargs) if key in _REVERSE_KEYWORDS}
    if args:
        if "args" in reverse_kwargs:
            raise TypeError("reverse() got multiple values for 'args'")
        reverse_kwargs["args"] = args
    if kwargs:
        if "kwargs" in reverse_kwargs:
            raise TypeError("reverse() got multiple values for 'kwargs'")
        reverse_kwargs["kwargs"] = kwargs
    return _strip_language_root_slash(_django_reverse(viewname, **reverse_kwargs))


# The lazy form of ``reverse``, like ``django.urls.reverse_lazy``.
reverse_lazy = lazy(reverse, str)


def translate_url(url: str, lang_code: str) -> str:
    """Translate the language prefix of ``url`` to ``lang_code``.

    Like ``django.urls.translate_url``, but the bare language root also works.
    Django cannot resolve ``"/en"`` without its trailing slash, so this function
    adds the slash before the call and removes it from the result.
    """
    parsed = urlsplit(url)
    language = get_language() or settings.LANGUAGE_CODE
    path = f"{parsed.path}/" if parsed.path == f"/{language}" else parsed.path
    translated = _django_translate_url(
        urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)), lang_code
    )
    return _strip_language_root_slash(translated, lang_code)


def _iter_named_routes(api):
    """Yield ``(namespace, name, route, explicit)`` for every named route on ``api``."""
    routes = list(getattr(api, "_routes", []))
    routes += [(None, path, hid, fn) for path, hid, fn in getattr(api, "_websocket_routes", [])]
    for _method, full_path, handler_id, _fn in routes:
        meta = api._handler_meta.get(handler_id) or {}
        name = meta.get("name")
        if not name:
            continue
        yield meta.get("namespace") or "", name, _to_django_route(full_path), bool(meta.get("name_explicit"))


def build_urlpatterns(api) -> list:
    """Build reverse-only ``urlpatterns`` from a (merged) BoltAPI.

    Flat routes reverse by their bare name; routes whose API set a ``namespace``
    are grouped under it and reverse as ``namespace:name``, like a Django
    ``include`` with an ``app_name``. Identical targets (e.g. several methods on
    one path) are deduped, an explicit name wins over a derived one, and two
    explicit names mapping to different paths are a configuration error.

    With ``BOLT_LANGUAGE_PREFIX`` set, routes that start with that parameter are
    gathered in ``i18n_patterns()`` after the parameter is removed. A localized
    root route also gets a real slash-less pattern, so ``resolve()`` and
    ``is_valid_path()`` accept ``"/en"`` as Bolt serves it.
    """
    # (namespace, name) -> (route, explicit). Resolve priority/collisions here.
    chosen: dict[tuple[str, str], tuple[str, bool]] = {}
    for namespace, name, route, explicit in _iter_named_routes(api):
        key = (namespace, name)
        existing = chosen.get(key)
        if existing is None:
            chosen[key] = (route, explicit)
            continue
        prev_route, prev_explicit = existing
        if prev_route == route:
            continue
        if explicit and prev_explicit:
            label = f"{namespace}:{name}" if namespace else name
            raise ImproperlyConfigured(f"Duplicate route name {label!r} maps to both {prev_route!r} and {route!r}.")
        if explicit and not prev_explicit:
            chosen[key] = (route, True)

    prefix = _language_prefix()
    if prefix is not None:
        _register_language_converter()
    flat: list = []
    namespaced: dict[str, list] = {}
    localized_flat: list = []
    localized_namespaced: dict[str, list] = {}
    for (namespace, name), (route, _explicit) in chosen.items():
        localized = prefix is not None and _is_localized(route, prefix)
        if not localized:
            (namespaced.setdefault(namespace, []) if namespace else flat).append(
                _path(route, _reverse_only_view, name=name)
            )
            continue
        stripped = _strip_language_prefix(route, prefix)
        (localized_namespaced.setdefault(namespace, []) if namespace else localized_flat).append(
            _path(stripped, _reverse_only_view, name=name)
        )
        if stripped == "" and not namespace:
            # The i18n root only matches "/en/". Add the real "/en" pattern, so
            # resolve() and is_valid_path() agree with the served URL. The
            # pattern needs the language keyword, so reverse() without it
            # still picks the i18n pattern. A namespaced root has no twin: a
            # second include with the same namespace hides the i18n pattern
            # from reverse().
            twin = _path(f"<{_LANGUAGE_CONVERTER}:{prefix}>", _reverse_only_view, name=name)
            flat.append(twin)

    urlpatterns = list(flat)
    for namespace, patterns in namespaced.items():
        urlpatterns.append(_path("", include((patterns, namespace))))

    localized = list(localized_flat)
    for namespace, patterns in localized_namespaced.items():
        localized.append(_path("", include((patterns, namespace))))
    if localized:
        urlpatterns.extend(i18n_patterns(*localized, prefix_default_language=True))
    urlpatterns.extend(_openapi_patterns(api))
    return urlpatterns


def _openapi_patterns(api) -> list:
    """Mirror the registered OpenAPI routes as flat, unnamed patterns.

    Docs routes are absolute paths (``_skip_prefix``), so they stay outside
    ``i18n_patterns()``. Their handler names repeat (every UI plugin handler is
    ``ui_handler``), so the patterns are mirrored by path, not by name.
    """
    config = getattr(api, "_openapi_config", None)
    if config is None or not config.enabled:
        return []
    prefix = config.path.rstrip("/")
    patterns: list = []
    seen: set[str] = set()
    for _method, full_path, _handler_id, _fn in api._routes:
        if prefix and full_path != prefix and not full_path.startswith(f"{prefix}/"):
            continue
        route = _to_django_route(full_path)
        if route in seen:
            continue
        seen.add(route)
        patterns.append(_path(route, _reverse_only_view))
    return patterns


def _discover_urlpatterns() -> list:
    """Autodiscover Bolt APIs the same way ``runbolt`` does, then build their patterns."""
    command = _Runbolt()
    apis = command.autodiscover_apis()
    if not apis:
        return []
    merged = command.merge_apis(apis)
    _register_docs_routes(merged, apis)
    return build_urlpatterns(merged)


def _register_docs_routes(merged, apis) -> None:
    """Register the OpenAPI routes on ``merged``, like ``runbolt`` does.

    The first API with an OpenAPI config decides, as in ``runbolt``: a disabled
    config keeps the docs routes out of the project.
    """
    for _api_path, api in apis:
        if api._openapi_config:
            if api._openapi_config.enabled:
                merged._openapi_config = api._openapi_config
                merged._register_openapi_routes()
            return


_urlpatterns: list | None = None


def _api_import_in_progress() -> bool:
    """Return whether a module in ``BOLT_API`` is still importing."""
    for entry in getattr(settings, "BOLT_API", None) or ():
        module = sys.modules.get(entry.partition(":")[0])
        if module is not None and getattr(getattr(module, "__spec__", None), "_initializing", False):
            return True
    return False


def __getattr__(name: str) -> list:
    """Build ``urlpatterns`` on first access (PEP 562).

    Importing this module must not run autodiscovery: an API module imports
    ``reverse`` from it while that API module imports, and autodiscovery would
    import the API module back.
    """
    global _urlpatterns
    if name == "urlpatterns":
        if _urlpatterns is None:
            if _api_import_in_progress():
                # An API module asked for the URLconf while autodiscovery was
                # importing it. It has no patterns yet, and caching them would
                # keep the incomplete URLconf forever.
                return []
            _urlpatterns = _discover_urlpatterns()
        return _urlpatterns
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
