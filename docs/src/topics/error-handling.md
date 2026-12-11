---
icon: lucide/triangle-alert
---

# Error handling

Django-Bolt provides a structured exception hierarchy for HTTP errors and automatic error response formatting.

## Exception classes

### HTTPException

The base class for all HTTP errors:

```python
from django_bolt.exceptions import HTTPException

raise HTTPException(status_code=400, detail="Bad request")
```

Parameters:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `status_code` | `int` | required | HTTP status code |
| `detail` | `str` | HTTP phrase | Error message |
| `headers` | `dict` | `{}` | Response headers |
| `extra` | `dict` | `None` | Additional error data |

### Specialized exceptions

Django-Bolt provides pre-configured exceptions for common status codes:

```python
from django_bolt.exceptions import (
    # 4xx Client Errors
    BadRequest,           # 400
    Unauthorized,         # 401
    Forbidden,            # 403
    NotFound,             # 404
    MethodNotAllowed,     # 405
    NotAcceptable,        # 406
    Conflict,             # 409
    Gone,                 # 410
    UnprocessableEntity,  # 422
    TooManyRequests,      # 429

    # 5xx Server Errors
    InternalServerError,  # 500
    BadGateway,           # 502
    ServiceUnavailable,   # 503
    GatewayTimeout,       # 504
)
```

Usage:

```python
@api.get("/users/{user_id}")
async def get_user(user_id: int):
    user = await User.objects.filter(id=user_id).afirst()
    if not user:
        raise NotFound(detail="User not found")
    return {"id": user.id, "username": user.username}
```

### Custom headers

Add headers to error responses:

```python
raise Unauthorized(
    detail="Authentication required",
    headers={"WWW-Authenticate": "Bearer"}
)
```

### Extra data

Include additional information in the error response:

```python
raise BadRequest(
    detail="Invalid input",
    extra={
        "field": "email",
        "value": "invalid@",
        "reason": "Invalid email format"
    }
)
```

Response:

```json
{
    "detail": "Invalid input",
    "extra": {
        "field": "email",
        "value": "invalid@",
        "reason": "Invalid email format"
    }
}
```

## Validation errors

### RequestValidationError

Raised when request validation fails. Django-Bolt's Serializer **automatically collects all validation errors** from `@field_validator` and `@model_validator` before raising, so users see all issues at once:

```python
from django_bolt.serializers import Serializer, field_validator

class UserSerializer(Serializer):
    email: str
    age: int

    @field_validator("email")
    def validate_email(cls, value):
        if "@" not in value:
            raise ValueError("Invalid email format")
        return value

    @field_validator("age")
    def validate_age(cls, value):
        if value < 0:
            raise ValueError("Must be positive")
        return value

# Both fields fail - ALL errors returned, not just the first
UserSerializer(email="invalid", age=-5)
# Raises RequestValidationError with both errors
```

You can also raise manually:

```python
from django_bolt.exceptions import RequestValidationError

errors = [
    {
        "loc": ["body", "email"],
        "msg": "Invalid email format",
        "type": "value_error"
    },
    {
        "loc": ["body", "age"],
        "msg": "Must be positive",
        "type": "value_error"
    }
]
raise RequestValidationError(errors)
```

Response (422 Unprocessable Entity):

```json
{
    "detail": [
        {
            "loc": ["body", "email"],
            "msg": "Invalid email format",
            "type": "value_error"
        },
        {
            "loc": ["body", "age"],
            "msg": "Must be positive",
            "type": "value_error"
        }
    ]
}
```

### ResponseValidationError

Raised when response validation fails (returns 500):

```python
from django_bolt.exceptions import ResponseValidationError

errors = [
    {
        "loc": ["response", "id"],
        "msg": "Field required",
        "type": "missing"
    }
]
raise ResponseValidationError(errors)
```

Response validation errors indicate a server bug, so they return 500 Internal Server Error.

The validation errors name the model, the fields and the types of your handler. With `DEBUG=False`, the body is only `{"detail": "Response validation error"}`. Bolt writes the validation errors to the server log. With `DEBUG=True`, the body also has `extra.validation_errors`.

## Error handlers

Django-Bolt provides built-in error handlers:

### http_exception_handler

Handles `HTTPException` and its subclasses:

```python
from django_bolt.error_handlers import http_exception_handler

exc = NotFound(detail="User not found")
status, headers, body = http_exception_handler(exc)
# status: 404
# body: b'{"detail": "User not found"}'
```

### request_validation_error_handler

Handles `RequestValidationError`:

```python
from django_bolt.error_handlers import request_validation_error_handler

errors = [{"loc": ["body"], "msg": "Invalid", "type": "value_error"}]
exc = RequestValidationError(errors)
status, headers, body = request_validation_error_handler(exc)
# status: 422
```

### generic_exception_handler

Handles unexpected exceptions:

```python
from django_bolt.error_handlers import generic_exception_handler

exc = ValueError("Something went wrong")

# Production mode - hide details
status, headers, body = generic_exception_handler(exc, debug=False)
# body: b'{"detail": "Internal Server Error"}'

# Debug mode - show Django error page
status, headers, body = generic_exception_handler(exc, debug=True)
# Returns HTML error page with traceback
```

### handle_exception

The main entry point that routes to appropriate handlers. It maps some Django exceptions as Django does:

- `PermissionDenied` gives 403.
- `Http404`, also from `get_object_or_404`, gives 404. With `DEBUG=False`, the detail is `Not Found`.
- `SuspiciousOperation`, for example `DisallowedHost`, gives 400. Bolt logs it to the `django.security.<class name>` logger, as Django does. With `DEBUG=False`, the detail is `Bad Request`.

```python
from django_bolt.error_handlers import handle_exception

# Automatically detects exception type
status, headers, body = handle_exception(some_exception)
```

## Debug mode

In debug mode (`DEBUG=True` in Django settings), unhandled exceptions return Django's HTML error page with full traceback:

```python
# debug=True: Full HTML traceback page
status, headers, body = handle_exception(exc, debug=True)
# content-type: text/html

# debug=False: JSON error response
status, headers, body = handle_exception(exc, debug=False)
# content-type: application/json
```

The debug parameter defaults to Django's `DEBUG` setting.

## msgspec validation errors

Django-Bolt converts `msgspec.ValidationError` to the standard error format:

```python
from django_bolt.error_handlers import msgspec_validation_error_to_dict

try:
    msgspec.json.decode(b'{"age": "invalid"}', type=MyStruct)
except msgspec.ValidationError as e:
    errors = msgspec_validation_error_to_dict(e)
    # [{"loc": [...], "msg": "...", "type": "..."}]
```

A missing field has the type `missing_field` at any depth. Its `loc` ends with the field name. For a missing `zip` in the `address` struct, the error is:

```python
{"loc": ["body", "address", "zip"], "msg": "Object missing required field `zip`", "type": "missing_field"}
```

For an array item, `loc` has the index as a string, for example `["body", "items", "0", "zip"]`.

## Error response format

All errors follow a consistent format:

```json
{
    "detail": "Error message",
    "extra": {}
}
```

For validation errors:

```json
{
    "detail": [
        {
            "loc": ["body", "field_name"],
            "msg": "Error message",
            "type": "error_type"
        }
    ]
}
```

## Error formatter

An error formatter changes the body of each error response that the framework makes. One function formats the errors from all layers:

- The Rust core:
  - 401 and 403 from guards, and 404 for no route.
  - 413, and 400 for bad headers.
  - 422 from path, query, header, cookie and form values.
  - 429 from rate limits.
  - A `FileResponse` whose file Rust cannot open or read when it sends the response.
  - 500 and 504 that Bolt makes for a native route. The formatter does not change a response from the native handler.
- Python: request and response validation, `HTTPException`, and unhandled exceptions.

Without a formatter, the errors keep their default body.

### RFC 9457 Problem Details

Use the built-in `problem_details` formatter:

```python
from django_bolt import BoltAPI
from django_bolt.error_handlers import problem_details

api = BoltAPI(error_formatter=problem_details)
```

A request with no token to a route with `IsAuthenticated()` then gets this response:

```http
HTTP/1.1 401 Unauthorized
content-type: application/problem+json
www-authenticate: Bearer

{"type": "about:blank", "title": "Unauthorized", "status": 401,
 "detail": "Authentication required", "instance": "/private"}
```

An error with field errors also has `"errors"`, a list of `{"loc", "msg", "type"}` objects. Some objects also have `"ctx"`. The keys of `error.extra` become extension members, for example `"retry_after"` for a 429. A key does not replace a standard member. Bolt does not use an `"errors"` key of `error.extra`, because `"errors"` holds only field errors. The `title` is the RFC 9110 name of the status, on each Python version.

### Your own formatter

A formatter gets a `BoltError` and the request. It returns a `Response`, `JSONResponse`, `PlainTextResponse` or `HTMLResponse`:

```python
from django_bolt import BoltAPI
from django_bolt.error_handlers import BoltError
from django_bolt.responses import Response


def format_error(error: BoltError, request) -> Response:
    body = {"code": error.kind, "message": error.detail}
    if error.errors:
        body["fields"] = error.errors
    return Response(body, status_code=error.status, media_type="application/vnd.error+json")


api = BoltAPI(error_formatter=format_error)
```

`BoltError` has these attributes:

| Attribute | Description |
|-----------|-------------|
| `status` | The HTTP status code. |
| `kind` | A stable name for the error. See the table below. |
| `detail` | A message for a human. Bolt does not put internal data, such as a file path, in it. |
| `errors` | The field errors. Each one has `loc`, `msg` and `type`. Some also have `ctx`. A `response_validation` error has no `errors` when `DEBUG=False`. Read `error.exception.errors()` for them. |
| `headers` | The headers that the error needs, for example `WWW-Authenticate` or `Retry-After`. |
| `extra` | The `extra` of an `HTTPException`, or `{"retry_after": n}` for a rate limit. |
| `exception` | The Python exception. It is `None` for an error of the Rust core. |

| Kind | Status | Source |
|------|--------|--------|
| `bad_request` | 400 | Too many headers, a header that is too large, a body that Bolt cannot read, or a Django `SuspiciousOperation`, such as `DisallowedHost` |
| `not_authenticated` | 401 | A guard, or an `HTTPException(401)` |
| `forbidden` | 403 | A guard, the CSRF origin check of Bolt, `PermissionDenied`, a `FileResponse` outside `BOLT_ALLOWED_FILE_PATHS` or an `HTTPException(403)` |
| `not_found` | 404 | No route, Django's `Http404` (also from `get_object_or_404`), a `FileResponse` or a `BufferedFileResponse` whose path names no regular file, or an `HTTPException(404)` |
| `payload_too_large` | 413 | A body over `BOLT_MAX_UPLOAD_SIZE` |
| `validation` | 422 | A value that fails validation, in Rust or in Python |
| `rate_limited` | 429 | A rate limit |
| `response_validation` | 500 | A handler return value that fails validation |
| `internal_error` | 500 | An unhandled exception, also a `FileNotFoundError` or `PermissionError` of handler code, a file in `BOLT_ALLOWED_FILE_PATHS` that the server cannot read, a directory on the way to them that the server cannot search, or a failure in the Rust core |
| `gateway_timeout` | 504 | A native route handler that does not complete within `BOLT_NATIVE_ROUTE_TIMEOUT` |

An `HTTPException` gets its kind from its status, for example `conflict` for 409. A status with no name gives `http_error`.

Bolt adds `error.headers` to the response of the formatter. A header that the response sets wins. Thus a 401 keeps `WWW-Authenticate`, and a 429 keeps `Retry-After`.

An `HTTPException` with a typed `body` keeps its body. The route declares that body, so the formatter does not get the error.

On the request of an error from the Rust core, `method`, `path`, `headers`, `cookies` and `get_full_path()` work. `query` is empty, so use `get_full_path()` to read the query string. The body is empty, so `POST` form data is not there.

The formatter runs only for an error, and only when the app has a formatter. A request that succeeds does not call Python. With a formatter, each error of the Rust core calls Python, also a 404 or a 429. A flood of these errors then competes for the GIL with the other requests.

The formatter may be a sync callable or an async callable. The response of the formatter must have a status from 300 to 599. Each header name and value must be a `str`. The formatter may set cookies; Bolt sends them. A 3xx response is for a redirect that middleware made, for example when `CommonMiddleware` appends a slash. When the formatter raises an exception or returns a response that is not valid, Bolt logs the error and sends the default response.

Bolt logs each error that it answers with a 500 by default, also when the formatter gives another status. Bolt does not log an error that it answers with a 4xx by default, also when the formatter gives a 5xx. An `HTTPException` is a planned response, so Bolt does not log it.

With more than one API in a project, `runbolt` uses one formatter for all of them. Set the same formatter on each API, or set it on one API. Two different formatters stop startup.

`mount()` follows the same rule. The parent API takes the formatter of the mounted API. Two different formatters raise `ValueError`.

A sync formatter runs on the thread of the request, also for an async handler. An async formatter awaits on the event loop of the worker. There it can await the network, for example with `httpx.AsyncClient`. Keep each formatter fast. A flood of errors still competes for the GIL with the other requests.

With a formatter, Bolt does not send the Django debug page for a 500 error when `DEBUG=True`. Use `error.exception` to show the details.

The formatter does not change a response that a handler or a middleware returns. It does not change the responses of a WebSocket handshake, an ASGI mount, an MCP mount, or a static file.

### Localized 404 pages

An unmatched path gets its 404 from the Rust core, so the Django middleware does not run. The error formatter is the place to localize that page. For an HTML page, `render_error_template()` renders a Django template with the Django middleware of the API around it, so translations, context processors and `{% url %}` work:

```python
# errors.py
from django_bolt.error_handlers import BoltError
from django_bolt.responses import Response
from django_bolt.shortcuts import render_error_template


async def format_error(error: BoltError, request):
    wants_html = (
        request.method in ("GET", "HEAD")
        and "text/html" in request.headers.get("accept", "")
    )
    if error.status == 404 and wants_html:
        # An unmatched path runs no middleware, so render the page here,
        # with the middleware of the API around it.
        return await render_error_template(request, "404.html", error=error)
    return Response({"detail": error.detail}, status_code=error.status)
```

```html
{# templates/404.html #}
{% load i18n %}
{% get_current_language as LANGUAGE_CODE %}
<!doctype html>
<html lang="{{ LANGUAGE_CODE }}">
  <body>
    <h1>{% translate "Page not found" %}</h1>
    <p>{% translate "The page does not exist." %}</p>
    <a href="{% url 'home' %}">{% translate "Home" %}</a>
  </body>
</html>
```

The formatter must be async, because the helper is async. A `LocaleMiddleware` in the stack activates the language from the path, the cookie or the `Accept-Language` header. To force the language of the first path segment, wrap the call in `translation.override(language)`.

Keep the formatter fast: it runs for each error, and the middleware plus the template cost more than a plain response. If `LocaleMiddleware` is in the stack, it can also turn the rendered 404 into a redirect to the prefixed URL, as it does for any Django 404.

### Error pages with Django middleware

An error formatter can render a Django template. Use `render_error_template()` to run the Django middleware of an API around the template, as a normal Django view would:

```python
from django_bolt import BoltAPI
from django_bolt.shortcuts import render_error_template


async def error_pages(error, request):
    return await render_error_template(
        request,
        f"errors/{error.status}.html",
        {"error": error},
        error=error,
    )


api = BoltAPI(django_middleware=True, error_formatter=error_pages)
```

The formatter must be async, because the helper awaits the middleware. With an async formatter, Bolt already keeps the route off the sync and lane dispatch paths.

`render_error_template()` renders the template with the same `HttpRequest` that the middleware changed. The page therefore has:

- `request.session`, `request.user`, and `request._messages`
- the `request`, `auth`, and `messages` context processors
- `{% csrf_token %}` with the CSRF cookie
- headers and cookies that middleware sets, for example `X-Frame-Options`, `Vary`, or a session cookie

`middleware` can be:

- `True` (the default), to reuse the `DjangoMiddlewareStack` of the API that serves the request. If the API has no Django middleware, the page renders without middleware;
- `False` or `None`, to render without middleware. The two values are identical;
- a `DjangoMiddlewareStack`, to use that stack;
- a list of middleware classes or dotted paths, to build a stack.

There is no fallback to `settings.MIDDLEWARE`. `BoltAPI(django_middleware=True)` already loads `settings.MIDDLEWARE` into the API stack.

The helper does not clone or rebind the API stack. It builds a short chain for the view on each call. The middleware instances are spawned one time for the stack, as in a normal request. The API's stack stays bound to its routes.

The middleware runs a second time for an error that Python raised, because the route already ran it. Session, authentication and messages are safe to run again. A middleware with a side effect, such as an audit log or a request counter, sees the error request twice. Pass a shorter list, or `middleware=False`, to leave such middleware out. A 404 for an unknown route has not run the middleware before, so it needs this pass.

If the middleware returns its own response, that response wins, as in Django. For example, `CsrfViewMiddleware` can answer a `POST` with a 403, and `CommonMiddleware` can redirect with a 301. The formatter may therefore return a 3xx status. Middleware can also return a Bolt response, such as `RedirectResponse`. For compatibility, Bolt converts it to a Django response before the next middleware in the chain runs. This keeps the chain intact. `run_view_with_middleware()` still returns a plain `Response`. It does not support file or stream bodies. When the template or the middleware raises an error, Bolt logs it and sends the default error response.

An error page needs middleware for `user`, `messages`, `session` and `{% csrf_token %}`. Without middleware, Django's `auth` and `messages` context processors can raise, because their middleware did not set the request attributes.

A route error uses the API that registered the route, also after `mount()`. A 404 or 401 from the Rust core has no route. It uses the API that `runbolt` serves. If that API has no Django middleware, pass an explicit stack or a list. Route-level Django middleware is not part of the API stack; add it to the list if the error page needs it.

### Run any view through Django middleware: `run_view_with_middleware`

The middleware-running part is not tied to templates or to errors. `run_view_with_middleware()` runs any request-to-response callable through the API's Django middleware. It is called inside a request, so `_current_api` is set; `middleware` works exactly as above.

```python
from django.http import HttpResponse

from django_bolt.shortcuts import run_view_with_middleware


async def my_view(django_request, kind="not_found", status_code=404):
    return HttpResponse(f'{{"kind":"{kind}"}}', status=status_code, content_type="application/json")


# inside a handler or error formatter that has `request`:
response = await run_view_with_middleware(
    request,
    view=my_view,            # sync or async callable; NOT a template string
    middleware=True,         # True | False | None | DjangoMiddlewareStack | list
    kind="not_found",        # forwarded to my_view as **kwargs
    status_code=404,
)
```

`view` receives a Django `HttpRequest` and any `**kwargs` forwarded here. It can return a Bolt `Response`, a Django `HttpResponse`, `MiddlewareResponse`, or bytes. `middleware=False`/`None` runs no middleware. Nothing here needs `get_django_middleware_stack(api)`, and `request`/`request.state` are not modified.

#### What `view` can return

`view` must be a **request-to-response callable**. It must **not** be the response class itself. Pass a `def`/`async def` that returns a response, not `view=JSONResponse` or `view=HTMLResponse`.

A view can return any of these. They are converted, run through Django middleware, and returned as a plain Bolt `Response`:

| `view` returns | Notes |
|----------------|-------|
| `django.http.HttpResponse` | Django response passthrough |
| `django_bolt.responses.Response` | Bolt generic response |
| `django_bolt.responses.JSONResponse` | JSON; `JSONResponse(data, status_code=..., headers=...)` |
| `django_bolt.responses.HTMLResponse` | HTML; `HTMLResponse(html, status_code=..., headers=...)` |
| `django_bolt.responses.PlainTextResponse` | Plain text |
| `django_bolt.responses.RedirectResponse` | Redirect (a 3xx is valid) |
| `django_bolt.middleware_response.MiddlewareResponse` | Bolt middleware response |
| `bytes` | Raw body |

`run_view_with_middleware()` always returns a **`django_bolt.responses.Response`**. It does not return a `JSONResponse` or `HTMLResponse` instance. HTTP status, `Content-Type`, body, headers, and cookies are preserved.

**Not supported:** `view=JSONResponse` or `view=HTMLResponse` as the callable. `JSONResponse` takes `data`, `HTMLResponse` takes `html`; neither takes a `request`. `view=` must be a callable. **Not supported for output:** `BufferedFileResponse`, `FileResponse`, `StreamingResponse`, or any file/stream body; `_to_django_response` accepts them but `_response_from_middleware` raises `TypeError("cannot return a file or a stream body")`.

**`JSONResponse` / `HTMLResponse` view example** — no lambda; wrap the constructor in a named view:

```python
from django_bolt.responses import HTMLResponse, JSONResponse
from django_bolt.shortcuts import run_view_with_middleware


def json_view(django_request, kind="not_found", status_code=404):
    return JSONResponse({"kind": kind}, status_code=status_code)  # Bolt JSON response


def html_view(django_request, kind="not_found", status_code=404):
    return HTMLResponse(f"<h1>{kind}</h1>", status_code=status_code)  # Bolt HTML response


# inside a handler or error formatter that has `request`:
json_response = await run_view_with_middleware(request, view=json_view, middleware=True, kind="not_found")
html_response = await run_view_with_middleware(request, view=html_view, middleware=True, kind="not_found")
```

### Template rendering through middleware: `render_template_with_middleware`

For a Django template, use `render_template_with_middleware()`, which reuses `shortcuts.render` and runs it through `run_view_with_middleware`, rendering with the middleware-modified `HttpRequest`:

```python
from django_bolt.shortcuts import render_template_with_middleware

response = await render_template_with_middleware(
    request,
    "errors/404.html",
    context={"kind": "not_found"},
    middleware=True,
    using=None,
)
```

`render_error_template()` is the error-page alternative: it adds `error`, `status`, and renders the template with the error in context, then delegates to `run_view_with_middleware`.

### OpenAPI schema

The OpenAPI schema documents framework errors from route metadata. It does not read return annotations or `responses=` for these statuses.

| Route metadata | Status |
|----------------|--------|
| A body, form or file parameter | 422 |
| `IsAuthenticated()` | 401 |
| `Requires(...)` | 401 and 403 |
| `@rate_limit` | 429 |

`AllowAny()` adds no status. An auth backend alone adds no status. Bolt does not add 400, 404 or 500. Declare those with `responses=` when the handler sends them.

The body follows the `error_formatter` of the API:

| Formatter | Media type | Schema |
|-----------|------------|--------|
| None | `application/json` | Default body for the status |
| `problem_details` | `application/problem+json` | The `ProblemDetails` component |
| A formatter with `error_schema` | The declared media type | The declared type |
| A formatter without `error_schema` | None | None |

Without a formatter, 401 and 403 have a `detail` string. A 429 has a `detail` string and a `retry_after` integer. A 422 has the list of field errors.

`error_schema` accepts three forms. A plain type declares a JSON body. `ResponseSpec` declares a body and its media type. A mapping declares named bodies. A route selects a name with `error_body`.

Use `error_schema` to declare the body of your own formatter:

```python
import msgspec

from django_bolt import BoltAPI
from django_bolt.error_handlers import BoltError, error_schema
from django_bolt.responses import Response


class ErrorBody(msgspec.Struct):
    code: str
    message: str
    fields: list[dict] = []


@error_schema(ErrorBody, media_type="application/vnd.error+json")
def format_error(error: BoltError, request) -> Response:
    body = {"code": error.kind, "message": error.detail, "fields": error.errors}
    return Response(body, status_code=error.status, media_type="application/vnd.error+json")


api = BoltAPI(error_formatter=format_error)
```

The declaration applies to each framework error status of the route. A single body needs no `error_body` on the route.

Use `ResponseSpec` when the formatter sends one non-JSON body:

```python
from django_bolt import HTMLResponse
from django_bolt.error_handlers import BoltError, error_schema
from django_bolt.openapi import ResponseSpec


@error_schema(ResponseSpec(str, media_type="text/html"))
def format_error(error: BoltError, request) -> HTMLResponse:
    return HTMLResponse(error.detail, status_code=error.status)
```

A formatter can send different bodies for different routes. Declare the bodies by name and select one on each route:

```python
import msgspec

from django_bolt import BoltAPI, HTMLResponse
from django_bolt.error_handlers import BoltError, error_schema
from django_bolt.openapi import ResponseSpec
from django_bolt.responses import JSONResponse


class ApiError(msgspec.Struct):
    code: str
    message: str


@error_schema({
    "json": ApiError,
    "html": ResponseSpec(str, media_type="text/html"),
})
def format_error(error: BoltError, request) -> JSONResponse | HTMLResponse:
    if wants_html(request):
        return HTMLResponse(error.detail, status_code=error.status)
    body = {"code": error.kind, "message": error.detail}
    return JSONResponse(body, status_code=error.status)


api = BoltAPI(error_formatter=format_error)


@api.get("/api/users/{user_id}", error_body="json")
async def api_user(user_id: int) -> ApiError:
    ...


@api.get("/pages/{slug}", error_body="html", response_class=HTMLResponse)
async def page(slug: str) -> HTMLResponse:
    return HTMLResponse("<p>ok</p>")
```

`error_body` is documentation only. It does not change the formatter or the response. The default name is `"json"`. A formatter with one body ignores `error_body`. A plain type in a mapping declares a JSON body. `ResponseSpec` sets another media type.

A formatter without `error_schema` gives each framework error a description and no content. Bolt cannot know the media type or the shape of its body. A wrong media type or shape makes generated clients fail when they parse the error. A response with no content is valid OpenAPI and makes no claim about the body. `OpenAPIConfig(strict=True)` reports a formatter without `error_schema`. It also reports a missing or unknown `error_body` name. Each diagnostic is given once during generation.

The formatter does not change the entries of `response_model`. For example, `response_model={409: Conflict}` keeps its `application/json` schema. This agrees with the response, because an `HTTPException` with a typed `body` skips the formatter.

A route can declare its own error status with `responses=`. When the handler uses `responses=` for one of these statuses, Bolt keeps the handler's description and any handler schema. When `error_schema` declares a body, Bolt also shows that body. If both bodies use the same media type, Bolt joins the schemas with `anyOf`. Use `OpenAPIConfig(include_error_responses=False)` to remove framework entries. Handler-declared entries stay.

## Example: Custom error handling

```python
from django_bolt import BoltAPI
from django_bolt.exceptions import HTTPException, NotFound, BadRequest

api = BoltAPI()

@api.get("/users/{user_id}")
async def get_user(user_id: int):
    if user_id < 1:
        raise BadRequest(
            detail="Invalid user ID",
            extra={"user_id": user_id, "reason": "Must be positive"}
        )

    user = await User.objects.filter(id=user_id).afirst()
    if not user:
        raise NotFound(detail=f"User {user_id} not found")

    return {"id": user.id, "username": user.username}

@api.post("/orders")
async def create_order(data: OrderCreate):
    try:
        order = await Order.objects.acreate(**data.__dict__)
        return {"id": order.id}
    except IntegrityError:
        raise BadRequest(
            detail="Order creation failed",
            extra={"reason": "Duplicate order reference"}
        )
```

## Chaining exceptions

Preserve the original exception context:

```python
try:
    result = some_operation()
except ValueError as e:
    raise InternalServerError(detail=str(e))
```

The original traceback is preserved for debugging.

## Exception reference

### Client errors (4xx)

| Exception | Status Code | Default Message |
|-----------|-------------|-----------------|
| `BadRequest` | 400 | Bad Request |
| `Unauthorized` | 401 | Unauthorized |
| `Forbidden` | 403 | Forbidden |
| `NotFound` | 404 | Not Found |
| `MethodNotAllowed` | 405 | Method Not Allowed |
| `NotAcceptable` | 406 | Not Acceptable |
| `Conflict` | 409 | Conflict |
| `Gone` | 410 | Gone |
| `UnprocessableEntity` | 422 | Unprocessable Entity |
| `TooManyRequests` | 429 | Too Many Requests |

### Server errors (5xx)

| Exception | Status Code | Default Message |
|-----------|-------------|-----------------|
| `InternalServerError` | 500 | Internal Server Error |
| `BadGateway` | 502 | Bad Gateway |
| `ServiceUnavailable` | 503 | Service Unavailable |
| `GatewayTimeout` | 504 | Gateway Timeout |
