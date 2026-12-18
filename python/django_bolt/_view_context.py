from __future__ import annotations

import contextvars
from typing import Any

_current_request: contextvars.ContextVar[Any] = contextvars.ContextVar("_current_request")
_current_action: contextvars.ContextVar[str] = contextvars.ContextVar("_current_action")

# The request.state key that marks a Bolt request whose Django middleware
# attributes were copied onto it by ``_sync_request_attributes``.
_SYNCED_STATE_KEY = "_bolt_django_middleware_synced"

# True while an error formatter is called at the innermost point of a live
# Django middleware chain, whose response phase will still process the result.
_formatter_inside_chain: contextvars.ContextVar[bool] = contextvars.ContextVar("_formatter_inside_chain", default=False)

# The Django request of that live chain, so the formatter renders with the
# request that the middleware actually populated (session, user, messages).
_formatter_django_request: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "_formatter_django_request", default=None
)

# True while an error formatter runs as the view of a Django middleware chain.
# A failure of that chain must resolve to the default error page, never to the
# formatter again (which would start another chain).
_formatter_chain_running: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_formatter_chain_running", default=False
)


def mark_request_synced(state: dict) -> None:
    """Record that Django middleware attributes were copied onto ``state``."""
    state[_SYNCED_STATE_KEY] = True


def request_is_synced(request: Any) -> bool:
    """Whether Django middleware attributes were copied onto the request."""
    return bool(getattr(request, "state", {}).get(_SYNCED_STATE_KEY))
