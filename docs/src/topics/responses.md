---
icon: lucide/arrow-up-from-line
---

# Responses

This guide covers all the response types available in Django-Bolt and how to use them.

All native responses inherit from `BoltResponse`.
Old names such as `JSON` and `HTML` are removed.
See the [responses reference](../ref/responses.md) for the migration table.

## JSON responses

Returning a dict, list, or `msgspec.Struct` automatically creates a JSON response:

```python
@api.get("/data")
async def get_data():
    return {"message": "Hello", "count": 42}

@api.get("/items")
async def get_items():
    return [{"id": 1}, {"id": 2}]
```

### Custom status codes and headers

Use the `JSONResponse` class for more control:

```python
from django_bolt import JSONResponse

@api.post("/users")
async def create_user():
    return JSONResponse(
        {"id": 1, "username": "john"},
        status_code=201,
        headers={"X-Created-By": "django-bolt"}
    )
```

### Status code constants and helpers

You can use built-in status code constants for readability:

```python
from django_bolt import status

@api.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user():
    ...
```

Code classification helpers are also available:

```python
if status.is_client_error(response.status_code):
    ...

if status.is_server_error(response.status_code):
    ...
```

## Plain text

Return plain text responses:

```python
from django_bolt.responses import PlainTextResponse

@api.get("/hello")
async def hello():
    return PlainTextResponse("Hello, World!")

@api.get("/status")
async def status():
    return PlainTextResponse("OK", status_code=200, headers={"X-Status": "healthy"})
```

## HTMLResponse

Return HTML content:

```python
from django_bolt.responses import HTMLResponse

@api.get("/page")
async def page():
    return HTMLResponse("<h1>Welcome</h1><p>This is HTML content.</p>")

@api.get("/template")
async def template():
    html = """
    <!DOCTYPE html>
    <html>
    <head><title>My Page</title></head>
    <body><h1>Hello</h1></body>
    </html>
    """
    return HTMLResponse(html)
```

### Django templates

Use the `render()` function to render Django templates. It works like [Django's `render()` shortcut](https://docs.djangoproject.com/en/dev/topics/http/shortcuts/#render):

```python
from django_bolt import HTMLResponse, Request
from django_bolt.shortcuts import render

@api.get("/page")
async def show_page(request: Request) -> HTMLResponse:
    return render(request, "myapp/page.html", {
        "title": "My Page",
        "items": ["item1", "item2"],
    })
```

`render()` returns `HTMLResponse` for HTML content.
A custom non-HTML `content_type` returns a generic `Response`.
The annotation above tells OpenAPI to document `200 text/html` with a string body.
An unannotated handler gets a successful response with no body schema.

The `auth` context processor gives the template the `user` of the request. In an async handler, a template that reads `{{ user }}` loads the user, and the event loop waits for the query. To not block the loop, load the user first:

```python
@api.get("/account")
async def account(request: Request):
    await request.auser()  # the template then reads the loaded user
    return render(request, "myapp/account.html")
```

`render()` does not run Django middleware. To render an error page with the middleware of the API, see [Error pages with Django middleware](error-handling.md#error-pages-with-django-middleware).

Use standard Django templates - nothing special required:

```html
<!-- templates/myapp/page.html -->
<!DOCTYPE html>
<html>
<head><title>{{ title }}</title></head>
<body>
    <h1>{{ title }}</h1>
    <ul>
    {% for item in items %}
        <li>{{ item }}</li>
    {% endfor %}
    </ul>
</body>
</html>
```

Parameters:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `request` | `Request` | required | The request object |
| `template_name` | `str` | required | Path to the template file |
| `context` | `dict` | `None` | Template context variables |
| `content_type` | `str` | `MediaType.HTML` | Response content type |
| `status` | `int` | `200` | HTTP status code |
| `using` | `str` | `None` | Template engine to use |

## Redirects

Redirect to another URL:

```python
from django_bolt.responses import RedirectResponse

@api.get("/old-page")
async def old_page():
    return RedirectResponse("/new-page")

@api.get("/external")
async def external():
    return RedirectResponse("https://example.com", status_code=302)
```

Redirect status codes:

- `301` - Permanent redirect
- `302` - Temporary redirect (Found)
- `303` - See Other
- `307` - Temporary redirect (default, preserves method)
- `308` - Permanent redirect (preserves method)

## File downloads

### In-memory files

Use `BufferedFileResponse` for small files that can be loaded into memory:

```python
from django_bolt.responses import BufferedFileResponse

@api.get("/download")
async def download():
    return BufferedFileResponse(
        "/path/to/file.pdf",
        filename="document.pdf",
        media_type="application/pdf"
    )
```

### Streaming files

Use `FileResponse` for larger files that should be streamed:

```python
from django_bolt.responses import FileResponse

@api.get("/video")
async def video():
    return FileResponse(
        "/path/to/video.mp4",
        filename="video.mp4",
        media_type="video/mp4"
    )
```

`FileResponse` streams the file directly without loading it entirely into memory.

### File security

Configure allowed directories in `settings.py`:

```python
BOLT_ALLOWED_FILE_PATHS = [
    "/var/app/uploads",
    "/var/app/public",
]
```

When configured, `FileResponse` only serves files within these directories, preventing path traversal attacks.

A `FileResponse` for a path outside these directories raises `ResponseFileNotAllowed`, and Bolt answers 403, also when the path names no file. When the lookup fails, Bolt follows the links of the path, as `realpath` does, to where the lookup stops. Then it completes the path from there as text. A `FileResponse` for a path that names no regular file raises `ResponseFileNotFound`, and Bolt answers 404. Examples are a missing file, a directory and a path that is too long. The path often comes from the request, so a client does not get a 500 for it. The errors subclass `PermissionError` and `FileNotFoundError`. The 404 and 403 responses do not show the path. Bolt answers 500 for a `FileNotFoundError` or a `PermissionError` of other code, because it is a server fault.

## Streaming responses

Stream data incrementally using generators:

```python
from django_bolt import StreamingResponse

@api.get("/stream")
async def stream():
    def generate():
        for i in range(100):
            yield f"chunk {i}\n"

    return StreamingResponse(generate(), media_type="text/plain")
```

### Async generators

For async operations, use async generators:

```python
import asyncio

@api.get("/async-stream")
async def async_stream():
    async def generate():
        for i in range(10):
            await asyncio.sleep(0.1)
            yield f"data: {i}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")
```

### Errors in a stream

Bolt sends the status and the headers before the first chunk.
Thus an error in the generator cannot become a 500.
The body ends at the error, and the client gets the chunks before it.
Bolt logs the error with its traceback to the `django_bolt.streaming` logger, at level ERROR.

### Server-Sent Events (SSE)

For SSE endpoints, see the dedicated [Server-Sent Events guide](sse.md). Django-Bolt provides `EventSourceResponse` with automatic SSE framing, compression skipping, and keep-alive pings:

```python
from collections.abc import AsyncIterable
from django_bolt.responses import EventSourceResponse

@api.get("/events", response_class=EventSourceResponse)
async def events() -> AsyncIterable[dict]:
    for i in range(10):
        yield {"count": i}
        await asyncio.sleep(1)
```

## Response with custom headers

Use the `Response` class for complete control:

```python
from django_bolt import Response

@api.options("/items")
async def options_items():
    return Response(
        {},
        status_code=204,
        headers={"Allow": "GET, POST, PUT, DELETE"}
    )
```

## Setting cookies

Use the `.set_cookie()` method on any response type:

```python
from django_bolt import Response

@api.post("/login")
async def login():
    return Response({"logged_in": True}).set_cookie("session", "abc123")
```

Bolt writes the value as Django `set_cookie` writes it.
A value with a space, a quote, `;` or another unsafe character gets double quotes and escapes.
`request.cookies` and `Cookie()` remove them again, so a handler reads the value that Bolt sets.
Bolt does not set a value that has a control character or a character above U+00FF, and logs a warning.
Django cannot send these values either.
To keep other text in a cookie, encode it first, for example with `urllib.parse.quote()`.

### Cookie options

Pass additional options to control cookie behavior:

```python
from django_bolt import JSONResponse

@api.post("/login")
async def login():
    return JSONResponse({"message": "Logged in"}).set_cookie(
        name="session",
        value="abc123",
        max_age=3600,           # Expires in 3600 seconds
        path="/",               # Cookie path (default: "/")
        domain=".example.com",  # Cookie domain
        secure=True,            # Only send over HTTPS
        httponly=True,          # Not accessible via JavaScript
        samesite="Lax",         # CSRF protection: "Strict", "Lax", or "None"
    )
```

Cookie attributes:

| Attribute | Type | Default | Description |
|-----------|------|---------|-------------|
| `name` | `str` | required | Cookie name |
| `value` | `str` | `""` | Cookie value |
| `max_age` | `int` | `None` | Seconds until expiration |
| `expires` | `datetime \| str` | `None` | Expiration date |
| `path` | `str` | `"/"` | Cookie path |
| `domain` | `str` | `None` | Cookie domain |
| `secure` | `bool` | `False` | HTTPS only |
| `httponly` | `bool` | `False` | No JavaScript access |
| `samesite` | `str \| False` | `"Lax"` | `"Strict"`, `"Lax"`, `"None"`, or `False` to omit |

### Multiple cookies

Chain multiple `.set_cookie()` calls:

```python
@api.post("/login")
async def login():
    return Response({"logged_in": True}) \
        .set_cookie("session", "abc123", httponly=True) \
        .set_cookie("preferences", "dark-mode", max_age=86400 * 365)
```

### Deleting cookies

Use `.delete_cookie()` to remove a cookie:

```python
@api.post("/logout")
async def logout():
    return Response({"logged_out": True}).delete_cookie("session")
```

With path and domain (must match the original cookie):

```python
@api.post("/logout")
async def logout():
    return Response({"logged_out": True}).delete_cookie(
        "session",
        path="/app",
        domain=".example.com"
    )
```

A name that starts with `__Secure-` or `__Host-` gets the `Secure` flag, as in Django.
A browser ignores the delete of such a cookie without this flag.

### Set and delete in one response

```python
@api.post("/refresh")
async def refresh():
    return Response({"refreshed": True}) \
        .delete_cookie("old_session") \
        .set_cookie("new_session", "xyz789", httponly=True)
```

### Cookies on all response types

The `.set_cookie()` and `.delete_cookie()` methods work on all response types:

```python
from django_bolt import JSONResponse, Response, StreamingResponse
from django_bolt.responses import HTMLResponse, PlainTextResponse, RedirectResponse

# JSON
JSONResponse({"ok": True}).set_cookie("api_token", "secret")

# HTML
HTMLResponse("<h1>Welcome</h1>").set_cookie("visited", "true")

# PlainText
PlainTextResponse("OK").set_cookie("status", "checked")

# Redirect with cookie (e.g., after login)
RedirectResponse("/dashboard").set_cookie("just_logged_in", "1", max_age=5)

# Streaming response
StreamingResponse(generate()).set_cookie("stream_id", "12345")
```

### Using the Cookie class directly

For advanced use cases, create `Cookie` objects directly:

```python
from django_bolt import Cookie

cookie = Cookie(
    name="session",
    value="abc123",
    max_age=3600,
    secure=True,
    httponly=True,
    samesite="Strict",
)

# Get the Set-Cookie header value
header_value = cookie.to_header_value()
# "session=abc123; Max-Age=3600; Path=/; Secure; HttpOnly; SameSite=Strict"
```

## Response validation

Validate response data against a schema using `response_model`:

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

If the response doesn't match the schema, a 500 error is returned.

You can also use return type annotations:

```python
@api.get("/users/{user_id}")
async def get_user(user_id: int) -> User:
    return {"id": user_id, "username": "john", "email": "john@example.com"}
```

A data annotation describes the body of a bare return.
Bolt validates that body against the type.
A native response carries its own wire body.
Bolt sends `BoltResponse` and Django `HttpResponse` objects as they are.
It does not read or validate their bodies.
Convert models, QuerySets, Serializer instances, and custom objects to JSON-ready data first.
Bolt sends the body that you give it.

Return plain data when you want validation:

```python
@api.post("/users", status_code=201)
async def create_user(body: UserCreate) -> User:
    if await username_taken(body.username):
        return 400, {"username": ["Already taken."]}
    return await create(body)
```

### Native responses from handlers

Use a native response for an error or a redirect that the handler sends itself.
Bolt sends that response as-is.
It does not validate its body.
Declare these statuses in OpenAPI with `responses=`.
See [Extra responses with `responses=`](openapi.md#extra-responses-with-responses) for the declaration syntax.

```python
import msgspec

from django_bolt import JSONResponse, PlainTextResponse, RedirectResponse

class Item(msgspec.Struct):
    name: str

@api.get("/items/{item_id}", validate_response=True)
async def get_item(item_id: int) -> Item:
    if item_id == 0:
        return JSONResponse({"detail": "missing"}, status_code=404)
    if item_id == 1:
        return PlainTextResponse("conflict", status_code=409)
    if item_id == 2:
        return RedirectResponse("/items/3", status_code=302)
    return Item(name="ok")
```

`responses=` only changes the OpenAPI document.
It does not add runtime validation.
The success type still validates bare returns.
The `302`, `404`, and `409` above are not validated.
Bolt sets the `Location` header when it sends a redirect.

### Per-status-code response schemas

`response_model` also accepts a dict mapping status codes to types. Each code gets its own OpenAPI response entry. Bolt encodes the body as-is and does not validate it.

```python
import msgspec

class Item(msgspec.Struct):
    id: int
    name: str

class Error(msgspec.Struct):
    detail: str

@api.get("/items/{item_id}", response_model={200: Item, 404: Error})
async def get_item(item_id: int):
    item = await find_item(item_id)
    if item is None:
        return 404, {"detail": "Item not found"}
    return 200, {"id": item.id, "name": item.name}
```

**Tuple return** — Return `(status_code, data)` to select the schema by code:

```python
return 200, {"id": 1, "name": "Alice"}   # documented as Item
return 404, {"detail": "Not found"}       # documented as Error
```

**JSONResponse() return** — `JSONResponse(data, status_code=...)` also selects the schema:

```python
return JSONResponse({"detail": "Not found"}, status_code=404)
```

**Bare return** — A plain dict or list uses the default status code (lowest 2xx in the map):

```python
@api.get("/items", response_model={200: list[Item], 400: Error})
async def list_items():
    return [{"id": 1, "name": "Alice"}]  # documented as list[Item] at 200
```

**204 No Content** — Use `{204: None}` with `return (204, None)` for empty body responses:

```python
@api.delete("/items/{item_id}", response_model={204: None, 404: Error})
async def delete_item(item_id: int):
    deleted = await try_delete(item_id)
    if not deleted:
        return 404, {"detail": "Item not found"}
    return 204, None
```

**Ellipsis catch-all** — Use `...` as a key to document any unmapped status code:

```python
@api.get("/items/{item_id}", response_model={200: Item, ...: Error})
async def get_item(item_id: int):
    ...  # any non-200 status code is documented as Error
```

**Explicit status_code** — Override the auto-detected default status code:

```python
@api.post("/items", response_model={201: Item, 400: Error}, status_code=201)
async def create_item():
    return {"id": 1, "name": "New"}  # bare return uses 201 instead of auto-detected
```

**Typed error bodies** — Raise `HTTPException` with `body=` to send a typed body from anywhere. The handler return annotation stays the success type, so type checkers can check it:

```python
@api.post("/plans/{pk}/start", response_model={200: Plan, 400: Error})
async def start_plan(request, pk: int) -> Plan:
    if not healthy:
        raise HTTPException(400, body=Error(detail="not healthy"))
    return Plan(id=pk)
```

`body` replaces the default `{"detail": ...}` envelope. Bolt encodes it as-is and does not validate it. An unmapped status code is sent as-is too.

## Setting default status codes

Set a default status code for an endpoint:

```python
@api.post("/users", status_code=201)
async def create_user():
    return {"id": 1, "username": "john"}
```

OpenAPI documents this status code even when the handler has no response annotation.

## Returning strings and bytes

Returning a string creates a plain text response:

```python
@api.get("/text")
async def text():
    return "Hello"  # Content-Type: text/plain
```

Returning bytes creates an octet-stream response:

```python
@api.get("/bytes")
async def bytes_response():
    return b"binary data"  # Content-Type: application/octet-stream
```

## Empty responses

For 204 No Content responses:

```python
from django_bolt import Response

@api.delete("/items/{item_id}", status_code=204)
async def delete_item(item_id: int):
    # ... delete the item ...
    return Response(status_code=204)
```
