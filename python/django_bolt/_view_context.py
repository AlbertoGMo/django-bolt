from __future__ import annotations

import contextvars
from typing import Any

_current_request: contextvars.ContextVar[Any] = contextvars.ContextVar("_current_request")
_current_action: contextvars.ContextVar[str] = contextvars.ContextVar("_current_action")

# The request.state key that marks a Bolt request whose Django middleware
# attributes were copied onto it by ``_sync_request_attributes``.
_SYNCED_STATE_KEY = "_bolt_django_middleware_synced"

# The request.state key that marks a Bolt request whose Django middleware
# chain was entered, even if it failed before syncing its attributes. The
# error page must not run the chain again: a hook that fails every time would
# run twice, and its side effects would duplicate.
_ENTERED_STATE_KEY = "_bolt_django_middleware_entered"

# True while an error formatter is called at the innermost point of a live
# Django middleware chain, whose response phase will still process the result.
# It keeps the error page from starting a second chain.
_formatter_inside_chain: contextvars.ContextVar[bool] = contextvars.ContextVar("_formatter_inside_chain", default=False)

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


def mark_request_chain_entered(state: dict) -> None:
    """Record that a Django middleware chain started for ``state``."""
    state[_ENTERED_STATE_KEY] = True


def request_entered_chain(request: Any) -> bool:
    """Whether a Django middleware chain was entered for the request.

    True even when the chain failed in its request phase and synced nothing:
    the error page then renders from the request instead of running the chain
    a second time.
    """
    return bool(getattr(request, "state", {}).get(_ENTERED_STATE_KEY))
