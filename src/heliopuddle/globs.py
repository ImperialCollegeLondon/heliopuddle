"""Path globs: ``*`` (within one path segment), ``**`` (any depth) and ``?``.

Used by version rules (``paths``), by the file list ``path`` filter and, with
folder matching (:func:`glob_match_tree`), by rule ``match`` globs.

A glob can come straight from an API query, and a backtracking regex engine
takes time exponential in the number of wildcards on a near-miss
(``**?**?**?**X``). So a glob is matched by a small bit-parallel automaton,
O(path length x glob length) whatever the glob. A regular expression is used
only where it is provably cheap, because it is much faster for the everyday
globs: a path of at most :data:`FAST_PATH_LIMIT` characters, and either no
``**`` and at most two ``*`` in any one segment (``[^/]*`` cannot cross a
``/``, so segments cannot backtrack into each other: ``data/*/*/*/*.cdf`` is
cheap), or at most two wildcards in all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

MAX_GLOB_LENGTH = 1024
"""Longest glob accepted anywhere (API filters, rule specs, version rules)."""

FAST_PATH_LIMIT = 1024
"""Longest path matched with the regular expression of a glob that has one."""

_FAST_MAX_UNBOUNDED = 2
"""Most overlapping wildcards a glob may have for its regex: backtracking is polynomial in this."""


_WILDCARDS = re.compile(r"\*\*/|\*\*|\*|\?")


@dataclass(frozen=True)
class _Glob:
    """A compiled glob: one automaton state per position, bit ``i`` for state ``i``.

    ``**/`` becomes three positions: an entry that may skip the whole group,
    then ``**`` and ``/``, so it matches nothing or anything ending in ``/``.
    """

    accept: int
    fast: re.Pattern[str] | None = None
    literal: dict[str, int] = field(default_factory=dict)  # positions matching that character
    one: int = 0  # ``?``: any character but ``/``
    star: int = 0  # ``*``: stays on any character but ``/``
    any: int = 0  # ``**``: stays on any character
    skip_one: int = 0  # positions that may match nothing (``*``, ``**``, group entry)
    skip_group: int = 0  # ``**/`` entries: may skip the group's three positions
    parts: tuple[str, ...] = ("",)  # the text between the wildcards

    def _close(self, states: int) -> int:
        """Add every position reachable without consuming a character."""
        while True:
            grown = states | (states & self.skip_one) << 1 | (states & self.skip_group) << 3
            if grown == states:
                return states
            states = grown

    def _run(self, path: str, *, tree: bool) -> bool:
        states = self._close(1)
        for char in path:
            if tree and char == "/" and states & self.accept:
                return True  # the folder before this ``/`` matches
            moved = states & (self.literal.get(char, 0) | (self.one if char != "/" else 0))
            stayed = states & (self.any | (self.star if char != "/" else 0))
            states = self._close(moved << 1 | stayed)
            if not states:
                return False
        return bool(states & self.accept)

    def match(self, path: str) -> bool:
        """Whether the whole of ``path`` matches."""
        if self.fast is not None and len(path) <= FAST_PATH_LIMIT:
            return self.fast.match(path) is not None
        return self._has_parts(path) and self._run(path, tree=False)

    def _has_parts(self, path: str) -> bool:
        """Whether the fixed parts are there in order: most paths fail this, which is quick."""
        if not path.startswith(self.parts[0]) or not path.endswith(self.parts[-1]):
            return False
        at = len(self.parts[0])
        for part in self.parts[1:-1]:
            at = path.find(part, at)
            if at < 0:
                return False
            at += len(part)
        return True

    def match_tree(self, path: str) -> bool:
        """Whether ``path`` or one of its parent folders matches."""
        if self.fast is not None and len(path) <= FAST_PATH_LIMIT:
            if self.fast.match(path):
                return True
            parts = path.split("/")
            return any(self.fast.match("/".join(parts[:end])) for end in range(1, len(parts)))
        return self._run(path, tree=True)


def _regex(pattern: str) -> tuple[str, int]:
    """The regular expression of ``pattern`` and how many of its wildcards can overlap.

    With a ``**`` every wildcard can; without one only the ``*`` within one
    segment can, so the count is the most in any segment.
    """
    out: list[str] = []
    unbounded = doubles = in_segment = most_in_segment = 0
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            unbounded, doubles, in_segment = unbounded + 1, doubles + 1, 0
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            unbounded, doubles = unbounded + 1, doubles + 1
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            unbounded, in_segment = unbounded + 1, in_segment + 1
            most_in_segment = max(most_in_segment, in_segment)
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            if pattern[i] == "/":
                in_segment = 0
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out) + r"\Z", unbounded if doubles else most_in_segment


@lru_cache(maxsize=1024)
def compile_glob(pattern: str) -> _Glob:
    """Compile ``pattern``; ``**/`` matches zero or more folders, a trailing ``**`` anything.

    Raises:
        ValueError: the glob is longer than :data:`MAX_GLOB_LENGTH`.
    """
    if len(pattern) > MAX_GLOB_LENGTH:
        raise ValueError(f"globs are at most {MAX_GLOB_LENGTH} characters")
    literal: dict[str, int] = {}
    one = star = any_ = skip_one = skip_group = 0
    pos = 0
    i = 0
    while i < len(pattern):
        bit = 1 << pos
        if pattern.startswith("**/", i):
            skip_one |= bit | bit << 1  # enter the group; its ``**`` may be empty
            skip_group |= bit  # or skip the group
            any_ |= bit << 1
            literal["/"] = literal.get("/", 0) | bit << 2
            pos += 3
            i += 3
            continue
        if pattern.startswith("**", i):
            any_ |= bit
            skip_one |= bit
            i += 2
        elif pattern[i] == "*":
            star |= bit
            skip_one |= bit
            i += 1
        elif pattern[i] == "?":
            one |= bit
            i += 1
        else:
            literal[pattern[i]] = literal.get(pattern[i], 0) | bit
            i += 1
        pos += 1
    source, unbounded = _regex(pattern)
    fast = re.compile(source, re.DOTALL) if unbounded <= _FAST_MAX_UNBOUNDED else None
    return _Glob(
        1 << pos,
        fast,
        literal,
        one,
        star,
        any_,
        skip_one,
        skip_group,
        tuple(_WILDCARDS.split(pattern)),
    )


def glob_match(path: str, pattern: str) -> bool:
    """Return True if the whole ``path`` matches the glob ``pattern``."""
    return compile_glob(pattern).match(path)


def glob_match_tree(path: str, pattern: str) -> bool:
    """Return True if ``path`` or one of its parent folders matches ``pattern``.

    A glob naming a folder (``data/2026/03``, with or without a trailing ``/``)
    so covers every file below it, as in ``.gitignore``.
    """
    return compile_glob(pattern.rstrip("/") or pattern).match_tree(path)


def literal_prefix(pattern: str) -> str:
    """Return the part of ``pattern`` before its first wildcard (for SQL ``LIKE``)."""
    m = re.search(r"[*?]", pattern)
    return pattern if m is None else pattern[: m.start()]


LIKE_ESCAPE = "\\"
"""The escape character of :func:`like_escape`."""


def like_escape(text: str) -> str:
    """Escape ``\\``, ``%`` and ``_`` in ``text`` for a ``LIKE ... ESCAPE '\\'`` pattern."""
    return (
        text.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", LIKE_ESCAPE + "%")
        .replace("_", LIKE_ESCAPE + "_")
    )
