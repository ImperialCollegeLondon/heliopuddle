"""Telling a browser's cross-site request from a same-site one (UI-04, AUTH-20).

A browser attaches ambient credentials (the UI's session cookie, or whatever
an authenticating proxy adds in ``header`` mode) to requests that another
site makes it send. The UI checks every form post with this, and in
``header`` mode the API checks every unsafe request. It imports nothing from
the database layer, so the UI may use it.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.requests import Request

__all__ = ["cross_site_source"]


def _hosts(request: Request) -> set[str]:
    hosts = {request.headers.get("host", "").lower()}
    forwarded = request.headers.get("x-forwarded-host", "")
    hosts.update(h.strip().lower() for h in forwarded.split(",") if h.strip())
    hosts.discard("")
    return hosts


def cross_site_source(request: Request) -> str | None:
    """Why ``request`` came from another site, or None when it did not (or is not a browser's).

    In order:

    1. ``Sec-Fetch-Site: cross-site`` is cross-site.
    2. If ``Origin`` is present, its host (with port) must equal the request's
       ``Host`` or one of the ``X-Forwarded-Host`` values; ``Origin: null`` is
       cross-site.
    3. Otherwise, if ``Referer`` is present, the same applies to its host.

    A request with neither header (not a browser, or a browser that strips
    both) is not cross-site.
    """
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return "cross-site request"
    source = request.headers.get("origin") or request.headers.get("referer")
    if source is None:
        return None
    host = urlsplit(source).netloc.lower() if source != "null" else ""
    return None if host in _hosts(request) else f"request from {source!r}"
