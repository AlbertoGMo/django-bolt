"""Language-prefix middleware for localized Bolt routes.

Bolt routes such as ``/{lang}/about`` match any first segment. Thus a request
like ``/xx/about`` can serve a page. This middleware checks the first segment
against the language-prefixed URLconf.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings
from django.conf.urls.i18n import is_language_prefix_patterns_used
from django.middleware.locale import LocaleMiddleware
from django.urls import get_script_prefix, is_valid_path
from django.utils.translation import get_language, get_language_from_path

from django_bolt.exceptions import NotFound
from django_bolt.responses import RedirectResponse


def _prefixed_target(path: str, language: str, urlconf) -> str | None:
    """Return the URL of ``path`` with ``language`` as prefix, or None.

    The exact path wins. The slash-less and slashed forms are also tried, so a
    trailing-slash mismatch still finds the route. The bare language root is
    returned without its slash, as Bolt serves it by default.
    """
    base = f"/{language}{path}"
    probes = dict.fromkeys((base, base.rstrip("/") or "/", f"{base.rstrip('/')}/"))
    for probe in probes:
        if is_valid_path(probe, urlconf):
            return f"/{language}" if probe == f"/{language}/" else probe
    return None


class LanguagePrefixMiddleware(LocaleMiddleware):
    """Serve only paths whose language prefix names a language.

    It acts only when ``BOLT_LANGUAGE_PREFIX`` is set and the URLconf uses
    ``i18n_patterns()``. A path with a valid language prefix passes. A flat
    route that is valid without a prefix also passes, because language prefixes
    are optional. Every other path redirects to the URL of the negotiated
    language, if that URL exists. Otherwise it raises ``NotFound``, and the
    error formatter renders the error page.

    It is the ``LocaleMiddleware`` of the stack: use it in place of
    ``django.middleware.locale.LocaleMiddleware``. An unsafe method gets the
    error response without a redirect, so the body is not lost.
    """

    def process_request(self, request):
        super().process_request(request)
        if getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is None:
            return None
        urlconf = getattr(request, "urlconf", settings.ROOT_URLCONF)
        if not is_language_prefix_patterns_used(urlconf)[0]:
            return None
        path = request.path_info
        if get_language_from_path(path) or is_valid_path(path, urlconf):
            return None
        target = _prefixed_target(path, get_language(), urlconf)
        if target is not None and request.method in ("GET", "HEAD"):
            query = urlsplit(request.get_full_path()).query
            url = f"{get_script_prefix().rstrip('/')}{target}"
            return RedirectResponse(f"{url}?{query}" if query else url, status_code=302)
        raise NotFound(status_code=404)
