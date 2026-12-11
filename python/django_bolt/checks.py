"""Django system checks for django-bolt settings."""

from __future__ import annotations

from django.conf import settings
from django.conf.urls.i18n import is_language_prefix_patterns_used
from django.core.checks import Error, register


@register()
def language_prefix_check(app_configs, **kwargs):
    """Report BOLT_LANGUAGE_PREFIX with an unprefixed default language.

    Bolt routes always contain the language segment, so the URL shape cannot
    change with the active language. A URLconf that wraps the Bolt patterns in
    ``i18n_patterns(prefix_default_language=False)`` would serve the default
    language at paths that Bolt cannot match.
    """
    if getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is None:
        return []
    try:
        used, prefix_default_language = is_language_prefix_patterns_used(settings.ROOT_URLCONF)
    except Exception:  # noqa: BLE001 - a broken URLconf is reported by Django's own check
        return []
    if used and not prefix_default_language:
        return [
            Error(
                "BOLT_LANGUAGE_PREFIX needs i18n_patterns(prefix_default_language=True).",
                hint=(
                    "Bolt routes always contain the language segment. Set "
                    "prefix_default_language=True, or unset BOLT_LANGUAGE_PREFIX."
                ),
                id="django_bolt.E001",
            )
        ]
    return []
