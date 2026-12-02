"""Storage location problems as callers see them (STO-18).

A problem names the project file, field and block, and may name an rclone
config file. Absolute server paths are shown in full only to ``hp-admin``;
everyone else sees the file names, and the server log keeps the full text.
"""

from __future__ import annotations

import re

from fastapi import Request

from heliopuddle.server.auth.principal import Principal
from heliopuddle.server.auth.roles import ROLE_ADMIN

__all__ = ["public_problem", "request_principal", "sees_paths", "shown_problems"]

# An absolute path at the start, or after a space, quote or parenthesis (so
# not the path of a URL such as ``file:///data``); group 1 is its last part.
_ABSOLUTE_PATH = re.compile(r"(?<![^\s'\"(])/(?:[^\s'\"/]+/)+([^\s'\"/:]+)")


def public_problem(problem: str) -> str:
    """Replace each absolute file path in ``problem`` with its file name."""
    return _ABSOLUTE_PATH.sub(r"\1", problem)


def sees_paths(principal: Principal | None) -> bool:
    """Whether the caller may see server paths in problems (``hp-admin`` only)."""
    return principal is not None and principal.can(ROLE_ADMIN)


def shown_problems(problems: list[str], principal: Principal | None) -> list[str]:
    """``problems`` as ``principal`` may see them."""
    return list(problems) if sees_paths(principal) else [public_problem(p) for p in problems]


def request_principal(request: Request) -> Principal | None:
    """The principal authenticated for ``request``, if any."""
    return getattr(request.state, "principal", None)
