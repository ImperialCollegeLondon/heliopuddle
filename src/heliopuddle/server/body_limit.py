"""Refuse request bodies over ``HELIOPUDDLE_MAX_REQUEST_SIZE`` (API-24).

Every API and UI request body is read into memory (JSON, forms), so a size
cap keeps one request from taking the server's memory. Upload content
(``PUT .../uploads/{token}/content``) is exempt: it is streamed to a spool
file and capped by its reservation (API-23). A declared ``Content-Length``
over the limit is refused before anything is read; a body without one is
counted as it arrives and refused once it passes the limit.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable
from typing import Any

__all__ = ["BodyLimitMiddleware"]

_UPLOAD_CONTENT = re.compile(r"/uploads/[^/]+/content$")

Scope = dict[str, Any]
Message = dict[str, Any]


class _TooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """ASGI middleware that answers ``413`` to a request body over ``limit()`` bytes.

    Args:
        app: the ASGI app.
        limit: the current limit in bytes (read per request, so tests can change it).
    """

    def __init__(self, app: Any, limit: Callable[[], int]) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or (
            scope.get("method") == "PUT" and _UPLOAD_CONTENT.search(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return
        limit = self.limit()
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await _refuse(send, limit)
            return
        received = 0
        over = False  # the body passed the limit: whatever the app answers becomes a 413
        refused = started = False

        async def counted() -> Message:
            nonlocal received, over
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    over = True
                    raise _TooLarge
            return message

        async def watched(message: Message) -> None:
            nonlocal refused, started
            if over:
                if not refused and not started:
                    refused = True
                    await _refuse(send, limit)
                return  # the app's own answer (e.g. FastAPI's 400 for an unreadable body)
            started = started or message["type"] == "http.response.start"
            await send(message)

        with contextlib.suppress(_TooLarge):
            await self.app(scope, counted, watched)
        if over and not refused and not started:
            await _refuse(send, limit)


async def _refuse(send: Any, limit: int) -> None:
    body = json.dumps({"detail": f"request body exceeds {limit} bytes"}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
