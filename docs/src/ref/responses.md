---
icon: lucide/send
---

# Responses Reference

This page documents all response types available in Django-Bolt.

## BoltResponse

`BoltResponse` is the base class of every native Bolt response. It stores the
status code, headers, media type, and cookies. Use it in type checks.

```python
from django_bolt import BoltResponse, JSONResponse

def is_native(value):
    return isinstance(value, BoltResponse)

response = JSONResponse({"ok": True})
```

All native responses inherit from `BoltResponse`:

- `Response`
- `JSONResponse`
- `PlainTextResponse`
- `HTMLResponse`
- `RedirectResponse`
- `BufferedFileResponse`
- `FileResponse`
- `StreamingResponse`
- `EventSourceResponse`
- `MiddlewareResponse`

The base class provides `set_cookie()` and `delete_cookie()`.

Old response names are removed. See the migration table below.

| Old name | New name |
|----------|----------|
| `CookieMixin` | `BoltResponse` |
| `File` | `BufferedFileResponse` |
| `HTML` | `HTMLResponse` |
| `JSON` | `JSONResponse` |
| `PlainText` | `PlainTextResponse` |
| `Redirect` | `RedirectResponse` |

`File` stays available as an upload parameter from `django_bolt.params` and `django_bolt.param_functions`.

## Response

Generic response with custom headers.

```python
from django_bolt import Response

return Response(
    {"data": "value"},
    status_code=200,
    headers={"X-Custom": "header"}
)
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `content` | `Any` | `{}` | Response content |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |
| `media_type` | `str` | `"application/json"` | Content type |

## JSONResponse

Explicit JSON response with status and headers.

```python
from django_bolt import JSONResponse

return JSONResponse(
    {"id": 1, "name": "Item"},
    status_code=201,
    headers={"X-Created": "true"}
)
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `data` | `Any` | required | JSON-serializable data |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |

## PlainTextResponse

Plain text response.

```python
from django_bolt.responses import PlainTextResponse

return PlainTextResponse("Hello, World!")
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `text` | `str` | required | Text content |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |

## HTMLResponse

HTML response.

```python
from django_bolt.responses import HTMLResponse

return HTMLResponse("<h1>Hello</h1>")
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `html` | `str` | required | HTML content |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |

## RedirectResponse

HTTP redirect response.

```python
from django_bolt.responses import RedirectResponse

return RedirectResponse("/new-location")
return RedirectResponse("/new-location", status_code=301)  # Permanent
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `url` | `str` | required | Redirect URL |
| `status_code` | `int` | `307` | Redirect status code |
| `headers` | `dict` | `None` | Response headers |

### Status codes

| Code | Description |
|------|-------------|
| `301` | Permanent redirect |
| `302` | Found (temporary) |
| `303` | See Other |
| `307` | Temporary redirect (preserves method) |
| `308` | Permanent redirect (preserves method) |

## BufferedFileResponse

In-memory file download.

```python
from django_bolt.responses import BufferedFileResponse

return BufferedFileResponse(
    "/path/to/file.pdf",
    filename="document.pdf",
    media_type="application/pdf"
)
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `path` | `str` | required | File path |
| `filename` | `str` | `None` | Download filename |
| `media_type` | `str` | `None` | Content type |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |

## FileResponse

Streaming file response for large files.

```python
from django_bolt.responses import FileResponse

return FileResponse(
    "/path/to/large-video.mp4",
    filename="video.mp4"
)
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `path` | `str` | required | File path |
| `filename` | `str` | `None` | Download filename |
| `media_type` | `str` | `None` | Content type (auto-detected) |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Response headers |

### Security

Configure allowed directories in `settings.py`:

```python
BOLT_ALLOWED_FILE_PATHS = [
    "/var/app/uploads",
]
```

## EventSourceResponse

Server-Sent Events response with automatic SSE framing, compression skipping, and keep-alive pings. See the [SSE topic guide](../topics/sse.md) for full documentation.

### Implicit pattern

```python
from collections.abc import AsyncIterable
from django_bolt.responses import EventSourceResponse

@api.get("/events", response_class=EventSourceResponse)
async def events() -> AsyncIterable[dict]:
    for i in range(10):
        yield {"count": i}
        await asyncio.sleep(1)
```

### Explicit pattern

```python
from django_bolt.responses import EventSourceResponse

@api.get("/events")
async def events():
    async def generate():
        yield {"count": i}
    return EventSourceResponse(generate())
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `content` | generator | required | Generator instance |
| `status_code` | `int` | `200` | HTTP status code |
| `headers` | `dict` | `None` | Additional response headers |
| `ping_interval` | `float \| None` | `15.0` | Keep-alive ping interval in seconds (`None` to disable) |

### Automatic behavior

- **SSE framing**: Yielded objects are JSON-serialized and wrapped in `data: ...\n\n`
- **Compression**: Automatically skipped (no `@no_compress` needed)
- **Headers**: `Cache-Control`, `X-Accel-Buffering`, `Content-Type` set automatically
- **Keep-alive**: `: ping` comments sent when idle to prevent proxy timeouts

## ServerSentEvent

Represents a single SSE event with full control over all fields.

```python
from django_bolt.responses import ServerSentEvent

yield ServerSentEvent(data={"count": 1}, event="update", id="1")
yield ServerSentEvent(raw_data="plain text", comment="keepalive")
yield ServerSentEvent(retry=5000)
```

### Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `data` | `Any` | `None` | JSON-serialized event payload |
| `raw_data` | `str \| None` | `None` | Raw string payload (mutually exclusive with `data`) |
| `event` | `str \| None` | `None` | Event type name |
| `id` | `str \| None` | `None` | Event ID (no null characters) |
| `retry` | `int \| None` | `None` | Reconnection time in ms (non-negative) |
| `comment` | `str \| None` | `None` | Comment line (`: ` prefix) |

## format_sse_event

Build SSE wire-format bytes from pre-serialized data.

```python
from django_bolt.responses import format_sse_event

# Simple data event
frame = format_sse_event(data_str='{"count": 1}')
# b'data: {"count": 1}\n\n'

# Full event
frame = format_sse_event(data_str="payload", event="update", id="42", retry=5000)
# b'event: update\ndata: payload\nid: 42\nretry: 5000\n\n'

# Pre-encoded bytes (avoids decode/encode round-trip)
frame = format_sse_event(data_bytes=b'{"count": 1}')
# b'data: {"count": 1}\n\n'
```

## StreamingResponse

General-purpose streaming response for generators.

```python
from django_bolt import StreamingResponse

def generate():
    for i in range(100):
        yield f"chunk {i}\n"

return StreamingResponse(generate(), media_type="text/plain")
```

### Async generators

```python
async def async_generate():
    for i in range(100):
        await asyncio.sleep(0.1)
        yield f"chunk {i}\n"

return StreamingResponse(async_generate(), media_type="text/plain")
```

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `content` | generator | required | Generator instance |
| `status_code` | `int` | `200` | HTTP status code |
| `media_type` | `str` | `"application/octet-stream"` | Content type |
| `headers` | `dict` | `None` | Response headers |

### Common media types

| Type | Use case |
|------|----------|
| `text/plain` | Plain text streaming |
| `text/event-stream` | Server-Sent Events (prefer `EventSourceResponse`) |
| `application/octet-stream` | Binary data |
| `application/json` | JSON streaming (NDJSON) |

## MiddlewareResponse

Response wrapper for Django middleware. It inherits from `BoltResponse`.
It keeps the response type and the raw cookie tuples that Rust sends.

```python
from django_bolt.middleware_response import MiddlewareResponse


response = MiddlewareResponse(200, {}, b"ok")
response.set_cookie("session", "abc")
```

Use it inside Django middleware. A handler can return any `BoltResponse`
subclass. Bolt converts it for the middleware chain.

## Implicit responses

### Dict/list

Returns JSON with status 200.

```python
return {"message": "Hello"}
return [{"id": 1}, {"id": 2}]
```

### String

Returns plain text with status 200.

```python
return "Hello, World!"
```

### Bytes

Returns binary with `application/octet-stream`.

```python
return b"\x00\x01\x02\x03"
```

### msgspec.Struct

Returns JSON with automatic serialization.

```python
import msgspec

class User(msgspec.Struct):
    id: int
    name: str

return User(id=1, name="John")
```
