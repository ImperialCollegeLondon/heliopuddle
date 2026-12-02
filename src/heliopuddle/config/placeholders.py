"""``{{ prefect.blocks.secret.<name> }}`` placeholders in storage location config (STO-18).

The syntax is Prefect's own (whitespace inside the braces is optional). Block
names follow Prefect's block document name rules: lowercase letters, digits
and dashes. The config loader only checks the syntax here; the values are
resolved lazily by :mod:`heliopuddle.storage.credentials`.

Doubled braces are an escape: ``{{{{`` is a literal ``{{`` and ``}}}}`` a
literal ``}}``. The config loader escapes every ``${VAR}`` value with
:func:`escape_literal`, so text from the environment is never read as a
placeholder (and never fails the syntax check), while placeholders written in
the YAML still work next to it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any

__all__ = [
    "BLOCK_NAME_PATTERN",
    "PLACEHOLDER",
    "check_placeholders",
    "display_text",
    "escape_literal",
    "has_placeholders",
    "is_whole_placeholder",
    "substitute",
    "walk_strings",
]

#: A Prefect block document name.
BLOCK_NAME_PATTERN = r"^[a-z0-9-]+$"

#: A Secret block placeholder; group 1 is the block name.
PLACEHOLDER = re.compile(r"\{\{\s*prefect\.blocks\.secret\.([a-z0-9-]+)\s*\}\}")

#: An escaped ``{{`` or ``}}``, or a placeholder (group 1 is its block name).
#: Read left to right, so ``{{{{ prefect.blocks.secret.x }}}}`` is literal text.
_TOKEN = re.compile(r"\{\{\{\{|\}\}\}\}|" + PLACEHOLDER.pattern)


def escape_literal(text: str) -> str:
    """``text`` with every ``{{`` and ``}}`` escaped, so it is never read as a placeholder."""
    return text.replace("{{", "{{{{").replace("}}", "}}}}")


def substitute(text: str, secret: Callable[[str], str]) -> str:
    """Replace each placeholder with ``secret(name)`` and each escape with its braces.

    Other text, including a stray ``{{`` or ``}}``, is kept as it is.

    Args:
        text: text that may hold placeholders and escapes.
        secret: returns the text for a Secret block name.
    """
    return _TOKEN.sub(lambda m: secret(m.group(1)) if m.group(1) else m.group(0)[:2], text)


def display_text(text: str) -> str:
    """``text`` with escapes replaced by their braces and placeholders kept as written."""
    return _TOKEN.sub(lambda m: m.group(0) if m.group(1) else m.group(0)[:2], text)


def is_whole_placeholder(value: Any) -> bool:
    """Whether ``value`` is a string that is exactly one placeholder."""
    return isinstance(value, str) and PLACEHOLDER.fullmatch(value.strip()) is not None


def walk_strings(value: Any, field: str) -> Iterator[tuple[str, str]]:
    """Yield ``(field, string)`` for every string in a nested config value."""
    if isinstance(value, str):
        yield field, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from walk_strings(item, f"{field}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from walk_strings(item, f"{field}.{index}")


def check_placeholders(value: Any, field: str) -> None:
    """Check the syntax of every ``{{ ... }}`` in the strings of ``value``.

    Args:
        value: a string or a nested mapping/list of config values.
        field: the field name used in the message.

    Raises:
        ValueError: naming the field, for a ``{{`` or ``}}`` that is neither part
            of a valid ``{{ prefect.blocks.secret.<name> }}`` placeholder nor an
            escape (``{{{{``, ``}}}}``).
    """
    for where, text in walk_strings(value, field):
        rest = _TOKEN.sub("", text)
        if "{{" in rest or "}}" in rest:
            # Never echo the value: it may hold a secret written inline.
            raise ValueError(
                f"{where}: invalid placeholder: expected "
                "{{ prefect.blocks.secret.<name> }}, where <name> has only lowercase "
                "letters, digits and dashes"
            )


def has_placeholders(*values: Any) -> bool:
    """Whether any string in ``values`` holds a placeholder."""
    return any(
        match.group(1)
        for value in values
        for _, text in walk_strings(value, "")
        for match in _TOKEN.finditer(text)
    )
