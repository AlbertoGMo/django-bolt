---
icon: lucide/file-code-2
---

# OpenAPI Documentation

Django-Bolt automatically generates OpenAPI documentation for your API. This guide covers how to configure and customize the documentation.

## Accessing the documentation

By default, Django-Bolt serves multiple documentation UIs automatically:

| Path | UI |
|------|-----|
| `/docs` | Swagger UI (default) |
| `/docs/redoc` | Redoc |
| `/docs/scalar` | Scalar |
| `/docs/rapidoc` | RapiDoc |
| `/docs/stoplight` | Stoplight Elements |
| `/docs/openapi.json` | Raw JSON schema |
| `/docs/openapi.yaml` | Raw YAML schema |

Start your server and visit any of these URLs to browse your API documentation.

## Configuring OpenAPI

Customize the documentation using `OpenAPIConfig`:

```python
from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        description="API for my application",
        enabled=True,
    )
)
```

## Available options

```python
OpenAPIConfig(
    title="My API",              # API title
    version="1.0.0",             # API version
    description="Description",   # API description
    enabled=True,                # Enable/disable docs
    path="/docs",                # Docs URL. The schema is at {path}/openapi.json
    auth=None,                   # Auth backends for the docs routes
    guards=None,                 # Guards for the docs routes
    strict=False,                # Fail generation on untypeable shapes (see below)
    include_error_responses=True,  # Document framework errors from route metadata
)
```

### Strict mode

Set `OpenAPIConfig(strict=True)` to make schema generation fail on shapes that
client code generators cannot type. `SchemaGenerator.generate()` raises
`OpenAPIStrictError`. The error lists all problems at the same time. These are
the problems:

- A route has a successful response with no body type. The route has no return
  annotation, `response_model`, or `responses`.
- A component name uses the long form `module.qualname`. This occurs when two
  types have the same short name.
- The `error_formatter` of the API has no usable `error_schema`, and a route
  documents a framework error. A named body that the route does not declare is
  also a problem. See [OpenAPI schema](error-handling.md#openapi-schema).

Routes with `include_in_schema=False` are not problems. A non-JSON
`response_class` does not make a typed success response a problem. Framework
error diagnostics still apply. Run strict mode in CI to keep the generated
clients correct.

## Documenting endpoints

### Summary and description

```python
@api.get(
    "/users/{user_id}",
    summary="Get a user",
    description="Retrieve a user by their unique ID.",
    tags=["users"]
)
async def get_user(user_id: int):
    """
    This docstring also appears in the documentation.

    Additional details about the endpoint can go here.
    """
    return {"user_id": user_id}
```

### Tags

Group endpoints using tags:

```python
@api.get("/users", tags=["users"])
async def list_users():
    return []

@api.post("/users", tags=["users"])
async def create_user():
    return {}

@api.get("/articles", tags=["articles"])
async def list_articles():
    return []
```

Tags appear as sections in the Swagger UI.

### Response models

Document response schemas:

```python
import msgspec

class User(msgspec.Struct):
    id: int
    username: str
    email: str

@api.get("/users/{user_id}", response_model=User)
async def get_user(user_id: int):
    return {"id": user_id, "username": "john", "email": "john@example.com"}
```

The schema is automatically generated from the `msgspec.Struct`.

### Return annotations and media types

A return annotation also documents the success response.
Bolt uses the wire type of the annotation, not the class name.

```python
from django_bolt import HTMLResponse, PlainTextResponse
from django_bolt.shortcuts import render

@api.get("/page")
async def page(request) -> HTMLResponse:
    return render(request, "myapp/page.html")

@api.get("/text")
async def text() -> str:
    return "Hello"

@api.get("/blob")
async def blob() -> bytes:
    return b"binary"
```

`HTMLResponse` gives `200 text/html` with a string body.
`PlainTextResponse` and `str` give `200 text/plain` with a string body.
`bytes` gives `200 application/octet-stream` with a binary string body.
A data type, such as a `msgspec.Struct`, gives `200 application/json`.
An unannotated handler gives a successful response with no body schema.
Bolt does not write `HTMLResponse` or another class name into the document.

A `BoltResponse` annotation is transport information.
It does not add response validation.
A native response is never validated, also at the default status.
See [Response validation](responses.md#response-validation).

### Extra responses with `responses=`

Use `responses=` to document responses that the handler sends itself.
Use a schema type for a JSON body.
Use `ResponseSpec(schema=..., media_type=...)` for another media type.
Use `ResponseSpec(description=...)` for a response with no body, such as a redirect.

```python
import msgspec

from django_bolt import JSONResponse, PlainTextResponse, RedirectResponse
from django_bolt.openapi import ResponseSpec

class Item(msgspec.Struct):
    name: str

class ErrorOut(msgspec.Struct):
    detail: str

@api.get("/items/{item_id}", validate_response=True, responses={
    302: ResponseSpec(description="Redirect to the canonical item"),
    404: ErrorOut,
    409: ResponseSpec(schema=str, media_type="text/plain", description="Conflict"),
})
async def get_item(item_id: int) -> Item:
    if item_id == 0:
        return JSONResponse({"detail": "missing"}, status_code=404)
    if item_id == 1:
        return PlainTextResponse("conflict", status_code=409)
    if item_id == 2:
        return RedirectResponse("/items/3", status_code=302)
    return Item(name="ok")
```

A response class, such as `HTMLResponse`, sets its media type.
`responses=` only changes the OpenAPI document.
It does not add runtime validation.
`responses=` on a decorator overrides a generated entry for the same status.

### Per-status-code response schemas

When `response_model` is a dict mapping status codes to types, the OpenAPI schema generates a separate response entry for each status code:

```python
@api.get("/items/{item_id}", response_model={200: Item, 404: Error})
async def get_item(item_id: int):
    ...
```

This produces OpenAPI responses with both `200` and `404` entries, each with their own schema.

Using `...` (ellipsis) as a key emits a `"default"` response entry in the OpenAPI spec, which represents any status code not explicitly listed:

```python
@api.get("/items/{item_id}", response_model={200: Item, ...: Error})
async def get_item(item_id: int):
    ...
```

Using `{204: None}` generates a response entry with no content body, appropriate for No Content responses.

### Request body schemas

Request bodies are documented automatically:

```python
class CreateUser(msgspec.Struct):
    username: str
    email: str
    password: str

@api.post("/users")
async def create_user(user: CreateUser):
    return {"id": 1, "username": user.username}
```

### Status codes

Document the default status code:

```python
@api.post("/users", status_code=201)
async def create_user():
    return {"id": 1}
```

### Django mounts

Mounted Django apps are hidden from the schema by default:

```python
api.mount_django("/django")
```

Set `include_in_schema=True` to discover their URL patterns:

```python
api.mount_django("/plugins", clear_root_path=True, include_in_schema=True)
```

Bolt adds only endpoints found in the Django URLconf. Bolt documents paths, path parameters, methods, docstrings, and URL namespaces. It marks unknown inputs with `x-django-openapi-unknown-inputs: true`. POST, PUT, PATCH and DELETE operations also get an empty `requestBody` with a note. Bolt does not guess parameter schemas or response schemas. A Bolt route with the same method and path wins. `OpenAPIConfig(exclude_paths=...)` also applies. See [ASGI Mounts](asgi-mounts.md#openapi-discovery).

### Framework error responses

The schema documents framework errors from route metadata:

| Route metadata | Status |
|----------------|--------|
| A body, form or file parameter | 422 |
| `IsAuthenticated()` | 401 |
| `Requires(...)` | 401 and 403 |
| `@rate_limit` | 429 |

`OpenAPIConfig(include_error_responses=False)` removes these entries.
Handler-declared entries stay. Use `error_body=` when the `error_formatter` has
several named bodies. `error_schema` accepts a plain schema type, `ResponseSpec`,
or a mapping of named bodies. See [OpenAPI schema](error-handling.md#openapi-schema)
for the bodies and the strict diagnostics.

When the handler uses `responses=` for one of these statuses, Bolt keeps the
handler's description and any handler schema. When `error_schema` declares a
body, Bolt also shows that body. If both bodies use the same media type, Bolt
joins the schemas with `anyOf`.

## Customizing documentation UIs

By default, all documentation UIs are served automatically. To serve only specific UIs, provide a custom `render_plugins` list:

### Swagger UI only

```python
from django_bolt.openapi import OpenAPIConfig, SwaggerRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[SwaggerRenderPlugin(path="/")],
    )
)
```

### ReDoc only

```python
from django_bolt.openapi import OpenAPIConfig, RedocRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[RedocRenderPlugin(path="/")],
    )
)
```

### Scalar only

```python
from django_bolt.openapi import OpenAPIConfig, ScalarRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[ScalarRenderPlugin(path="/")],
    )
)
```

### Stoplight Elements only

```python
from django_bolt.openapi import OpenAPIConfig, StoplightRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[StoplightRenderPlugin(path="/")],
    )
)
```

### RapiDoc only

```python
from django_bolt.openapi import OpenAPIConfig, RapidocRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[RapidocRenderPlugin(path="/")],
    )
)
```

### Multiple UIs at custom paths

```python
from django_bolt.openapi import (
    OpenAPIConfig,
    SwaggerRenderPlugin,
    RedocRenderPlugin,
)

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[
            SwaggerRenderPlugin(path="/"),      # /docs
            RedocRenderPlugin(path="/redoc"),   # /docs/redoc
        ],
    )
)
```

### Favicon

Set `OPENAPI_FAVICON` in your Django settings to use your own favicon. Bolt reads the value when it renders a documentation page.

Bolt uses these rules:

- A value that starts with `http://`, `https://`, or `//` is a URL. Bolt uses it unchanged.
- A value that starts with `/` is a root-relative URL. Bolt uses it unchanged.
- Any other string is a static file name. Bolt calls `staticfiles_storage.url()` with that name.
- A missing or empty value uses the django-bolt favicon.
- A value that is not a string raises `TypeError`.

Examples:

```python
OPENAPI_FAVICON = "https://example.com/assets/favicon.svg"
OPENAPI_FAVICON = "//cdn.example.com/favicon.png"
OPENAPI_FAVICON = "/brand/favicon.ico"
OPENAPI_FAVICON = "branding/favicon.svg"
```

Bolt does not add `/static` itself. Django static storage builds the URL for a static file name. With `STATIC_URL = "/assets/"`, the last example gives `/assets/branding/favicon.svg`. With `ManifestStaticFilesStorage`, the URL can contain a hash. Bolt uses the URL that Django returns.

Every HTML documentation UI uses the same favicon. To override one UI, pass a `<link>` tag to its render plugin:

```python
from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig, SwaggerRenderPlugin

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        render_plugins=[
            SwaggerRenderPlugin(favicon='<link rel="icon" href="/brand/favicon.ico">')
        ],
    )
)
```

## Raw OpenAPI JSON/YAML

The raw OpenAPI specification is always available at:

- `/docs/openapi.json` - JSON format
- `/docs/openapi.yaml` - YAML format (requires `pyyaml` package)

## Protecting documentation

The docs routes take `auth` and `guards`, as every route does. Without them, the docs use `BOLT_AUTHENTICATION_CLASSES` and `BOLT_DEFAULT_PERMISSION_CLASSES`.

### Django session authentication

A browser does not send a token. Use `SessionAuthentication` for docs that people open in a browser. Bolt adds Django's session and auth middleware to the docs routes.

This example gives the docs to staff users who logged in to the Django admin:

```python
from django_bolt.auth import Requires, SessionAuthentication

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        auth=[SessionAuthentication(login_url="/admin/login/")],
        guards=[Requires("is_staff", True)],
    )
)
```

- An anonymous user goes to the admin login page. After the login, Django sends the user back to the docs.
- A logged-in user who is not staff gets 403.
- Without `login_url`, an anonymous user gets 401.

To let any logged-in user see the docs, use `guards=[IsAuthenticated()]`.

### Token authentication

Protect the docs with a JWT or an API key. A request with no valid token gets 401 or 403, with no redirect:

```python
from django_bolt.auth import JWTAuthentication, IsAuthenticated

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        version="1.0.0",
        auth=[JWTAuthentication()],
        guards=[IsAuthenticated()],
    )
)
```

### Disabling documentation

Disable documentation in production:

```python
import os

api = BoltAPI(
    openapi_config=OpenAPIConfig(
        title="My API",
        enabled=os.environ.get("DEBUG", "false").lower() == "true",
    )
)
```

## Parameter documentation

Parameters are documented automatically from function signatures:

```python
@api.get("/search")
async def search(
    q: str,           # Required query parameter
    page: int = 1,    # Optional with default
    limit: int = 20,  # Optional with default
):
    """
    Search for items.

    - **q**: Search query string (required)
    - **page**: Page number (default: 1)
    - **limit**: Items per page (default: 20)
    """
    return {"query": q, "page": page, "limit": limit}
```

## Hiding endpoints

Set `include_in_schema=False` to remove endpoints from the documentation. The
server continues to serve them. The flag is layered. You can set it on a route,
on a view class, or on a `BoltAPI`. The most specific layer wins:

```python
@api.get("/internal", include_in_schema=False)
async def internal():
    return {"internal": True}


@api.view("/admin", include_in_schema=False)
class AdminView(APIView):
    async def get(self):
        return {}


class InternalViewSet(ViewSet):
    include_in_schema = False  # the class attribute is the middle layer
    ...


# Hide a whole sub-API. A route with include_in_schema=True stays visible.
internal_api = BoltAPI(include_in_schema=False)
api.mount("/internal", internal_api)
```

The default value at each layer is `None`. `None` inherits from the outer layer.
The root `BoltAPI` resolves `None` to `True`.

## Non-JSON responses

`response_class` sets the media type in the documentation. The default is
`application/json`:

| `response_class` | Media type | Schema |
|---|---|---|
| `HTMLResponse` | `text/html` | string |
| `PlainTextResponse` | `text/plain` | string |
| `BufferedFileResponse`, `FileResponse`, `StreamingResponse` | `application/octet-stream` | string / binary |
| `EventSourceResponse` | `text/event-stream` | string |
| `RedirectResponse` | none (status 307, or the `status_code` of the route) | `Location` header only |

```python
from django_bolt.responses import BufferedFileResponse


@api.get("/report.csv", response_class=BufferedFileResponse)
async def report():
    return BufferedFileResponse("/srv/report.csv")
```

Each parametrization of a generic response model gets its own component name.
This is the same as msgspec. `Page[UserRead]` becomes the component
`Page_UserRead_`. Its title is `Page[UserRead]`.

## OpenAPI extensions

The generated OpenAPI spec follows the OpenAPI 3.1.0 specification and includes:

- Path parameters with types
- Query parameters with defaults
- Request body schemas from `msgspec.Struct`
- Response schemas from return annotations, `response_model`, and `responses=`
- Authentication requirements from `auth=` and `guards=`
- Tag grouping
- Operation summaries and descriptions
