"""
Router for Django-Bolt API.

Provides hierarchical routing with middleware inheritance.
Routes defined on a router inherit the router's middleware, auth, and guards.
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Optional

from .classviews import expand_api_view, expand_viewset, iter_custom_actions
from .middleware.middleware import normalize_middleware_specs
from .views import APIView, ViewSet

if TYPE_CHECKING:
    from .auth.backends import AuthenticationBackend
    from .auth.guards import Guard
    from .middleware import MiddlewareType


def _router_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Clean class-route kwargs before `Router._add` applies router defaults."""
    out = dict(kwargs)
    out.pop("_router_middleware", None)
    out.pop("_router_auth", None)
    out.pop("_router_guards", None)
    out.pop("_router_tags", None)
    for key in ("auth", "guards", "tags"):
        if out.get(key) is None:
            out.pop(key, None)
    return out


def _apply_router_defaults(meta: dict[str, Any], router: "Router") -> None:
    """Fill undecided router layers. The nearest non-None value wins."""
    for key in ("include_in_schema", "validate_response"):
        if meta.get(key) is None:
            value = getattr(router, key)
            if value is not None:
                meta[key] = value


class Router:
    """
    Router for grouping routes with common configuration.

    Supports:
    - URL prefixes
    - Middleware inheritance (routes inherit router middleware)
    - Authentication/guard defaults
    - OpenAPI tags
    - Schema and validation defaults

    Schema and validation values inherit from the outer layer.
    A non-None value wins at the most specific layer.

    Example:
        # Create router with middleware
        admin_router = Router(
            prefix="/admin",
            middleware=[AdminAuthMiddleware],
            tags=["admin"],
        )

        @admin_router.get("/users")
        async def list_users(request: Request) -> list:
            return await User.objects.all()

        # Include in main app
        api.include_router(admin_router)

    Middleware Inheritance:
        Routes on a router inherit middleware from:
        1. App-level middleware (BoltAPI.middleware)
        2. Router-level middleware (Router.middleware)
        3. Route-level middleware (@middleware decorator)

        Execution order: App -> Router -> Route -> Handler
    """

    __slots__ = (
        "prefix",
        "tags",
        "dependencies",
        "middleware",
        "auth",
        "guards",
        "include_in_schema",
        "validate_response",
        "_routes",
        "_parent",
        "_children",
    )

    def __init__(
        self,
        prefix: str = "",
        tags: list[str] | None = None,
        dependencies: list[Any] | None = None,
        middleware: list["MiddlewareType"] | None = None,
        auth: list["AuthenticationBackend"] | None = None,
        guards: list["Guard"] | None = None,
        parent: Optional["Router"] = None,
        include_in_schema: bool | None = None,
        validate_response: bool | None = None,
    ):
        """
        Initialize a router.

        Args:
            prefix: URL prefix for all routes (e.g., "/api/v1")
            tags: OpenAPI tags for documentation
            dependencies: Shared dependencies for all routes
            middleware: Router-level middleware (inherits from parent)
            auth: Default authentication backends (can be overridden per-route)
            guards: Default guards/permissions (can be overridden per-route)
            parent: Parent router for nested routers
            include_in_schema: Default OpenAPI visibility for router routes
            validate_response: Default response validation for router routes
        """
        self.prefix = prefix.rstrip("/")
        self.tags = tags or []
        self.dependencies = dependencies or []
        self.middleware = normalize_middleware_specs(middleware, context="router")
        self.auth = auth
        self.guards = guards
        self.include_in_schema = include_in_schema
        self.validate_response = validate_response
        self._routes: list[tuple[str, str, Callable, dict[str, Any]]] = []
        self._parent = parent
        self._children: list[Router] = []

        if parent:
            parent._children.append(self)

    def _add(self, method: str, path: str, handler: Callable, **meta: Any) -> None:
        """Add a route to the router."""
        full = (self.prefix + path) if self.prefix else path
        # Merge router-level defaults into meta
        if self.tags and "tags" not in meta:
            meta["tags"] = self.tags
        if self.auth is not None and "auth" not in meta:
            meta["auth"] = self.auth
        if self.guards is not None and "guards" not in meta:
            meta["guards"] = self.guards
        _apply_router_defaults(meta, self)
        meta["_owner_router"] = self
        self._routes.append((method, full, handler, meta))

    def get(self, path: str, **kwargs: Any):
        """Register a GET route."""

        def dec(fn: Callable):
            self._add("GET", path, fn, **kwargs)
            return fn

        return dec

    def post(self, path: str, **kwargs: Any):
        """Register a POST route."""

        def dec(fn: Callable):
            self._add("POST", path, fn, **kwargs)
            return fn

        return dec

    def put(self, path: str, **kwargs: Any):
        """Register a PUT route."""

        def dec(fn: Callable):
            self._add("PUT", path, fn, **kwargs)
            return fn

        return dec

    def patch(self, path: str, **kwargs: Any):
        """Register a PATCH route."""

        def dec(fn: Callable):
            self._add("PATCH", path, fn, **kwargs)
            return fn

        return dec

    def delete(self, path: str, **kwargs: Any):
        """Register a DELETE route."""

        def dec(fn: Callable):
            self._add("DELETE", path, fn, **kwargs)
            return fn

        return dec

    def head(self, path: str, **kwargs: Any):
        """Register a HEAD route."""

        def dec(fn: Callable):
            self._add("HEAD", path, fn, **kwargs)
            return fn

        return dec

    def options(self, path: str, **kwargs: Any):
        """Register an OPTIONS route."""

        def dec(fn: Callable):
            self._add("OPTIONS", path, fn, **kwargs)
            return fn

        return dec

    def query(self, path: str, **kwargs: Any):
        """Register a QUERY route."""

        def dec(fn: Callable):
            self._add("QUERY", path, fn, **kwargs)
            return fn

        return dec

    def view(
        self,
        path: str,
        *,
        name: str | None = None,
        methods: list[str] | None = None,
        guards: list[Any] | None = None,
        auth: list["AuthenticationBackend"] | None = None,
        status_code: int | None = None,
        responses: Mapping[Any, Any] | None = None,
        error_body: str | None = None,
        tags: list[str] | None = None,
        include_in_schema: bool | None = None,
        validate_response: bool | None = None,
    ):
        """Register an `APIView` subclass on this router."""

        def dec(view_cls: type[APIView]) -> type[APIView]:
            routes = expand_api_view(
                view_cls,
                path,
                name=name,
                methods=methods,
                guards=guards,
                auth=auth,
                status_code=status_code,
                responses=responses,
                error_body=error_body,
                tags=tags,
                include_in_schema=include_in_schema,
                validate_response=validate_response,
            )
            for route in routes:
                self._add(route.method, route.path, route.handler, **_router_kwargs(route.kwargs))
            # `@action` under `@router.view` is not supported, matching `@api.view`.
            iter_custom_actions(view_cls, base_path=None, lookup_field=None)
            return view_cls

        return dec

    def viewset(
        self,
        path: str,
        *,
        name: str | None = None,
        guards: list[Any] | None = None,
        auth: list["AuthenticationBackend"] | None = None,
        status_code: int | None = None,
        responses: Mapping[Any, Any] | None = None,
        lookup_field: str = "pk",
        tags: list[str] | None = None,
        include_in_schema: bool | None = None,
        validate_response: bool | None = None,
    ):
        """Register a `ViewSet` subclass on this router."""

        def dec(viewset_cls: type[ViewSet]) -> type[ViewSet]:
            routes = expand_viewset(
                viewset_cls,
                path,
                name=name,
                guards=guards,
                auth=auth,
                status_code=status_code,
                responses=responses,
                lookup_field=lookup_field,
                tags=tags,
                include_in_schema=include_in_schema,
                validate_response=validate_response,
            )
            for route in routes:
                self._add(route.method, route.path, route.handler, **_router_kwargs(route.kwargs))
            return viewset_cls

        return dec

    def include_router(
        self,
        router: "Router",
        prefix: str = "",
    ) -> None:
        """
        Include another router as a child.

        Args:
            router: Router to include
            prefix: Additional prefix (combined with router's prefix)

        Example:
            v1_router = Router(prefix="/v1")
            users_router = Router(prefix="/users")

            @users_router.get("")
            async def list_users():
                return []

            v1_router.include_router(users_router)
            # Results in: GET /v1/users
        """
        # Update the child router's parent relationship
        router._parent = self
        self._children.append(router)

        # Combine prefixes
        if prefix:
            router.prefix = prefix.rstrip("/") + router.prefix

    def get_all_routes(self) -> list[tuple[str, str, Callable, dict[str, Any]]]:
        """
        Get all routes including from child routers.

        Returns list of (method, path, handler, meta) tuples.
        """
        routes = []
        for method, path, handler, meta in self._routes:
            route_meta = dict(meta)
            owner_router = route_meta.pop("_owner_router", self)
            route_meta["_router_middleware"] = owner_router.get_middleware_chain()
            parent_router = owner_router._parent
            while parent_router is not None:
                _apply_router_defaults(route_meta, parent_router)
                parent_router = parent_router._parent
            routes.append((method, path, handler, route_meta))

        for child in self._children:
            # Prepend parent prefix to child routes
            for method, path, handler, meta in child.get_all_routes():
                full_path = self.prefix + path if self.prefix else path
                routes.append((method, full_path, handler, meta))
        return routes

    def get_middleware_chain(self) -> list["MiddlewareType"]:
        """
        Get the full middleware chain including parent middleware.

        Returns middleware in execution order (parent first).
        """
        chain = []
        if self._parent:
            chain.extend(self._parent.get_middleware_chain())
        chain.extend(self.middleware)
        return chain


__all__ = ["Router"]
