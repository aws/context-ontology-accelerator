# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Interpret stored-label REGEX tests using SPARQL 1.1 §17.4.3.14 and XPath Functions and Operators §7.6.

Distinguish literal names from patterns of spellings and bound both individual matches and total decision time.
"""

from __future__ import annotations

import re
import string
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from re import _constants as sre  # type: ignore[attr-defined]  # the parser's own vocabulary
from re import _parser as re_parser  # type: ignore[attr-defined]

import regex

# F&O §7.6.1.1 flags. "x" strips XML whitespace outside character classes.
_FLAGS = {"s": re.DOTALL, "m": re.MULTILINE, "i": re.IGNORECASE, "x": 0}
_WHITESPACE = " \t\n\r"  # XML whitespace: what "x" removes and what \s matches (XSD F.1.1)
# XSD's single-character escapes and the multi-character ones Python reads alike (\d \D \w \W; \s \S are mapped).
_XSD_ESCAPES = set("nrt\\|.?*+(){}-[]^$dDwWsS")
# XSD's metacharacters (F.1.1 SingleCharEsc): escaped to spell a name inside a pattern.
_METACHARACTERS = frozenset("\\|.-^?*+{}()[]$")
_START = ((sre.AT, sre.AT_BEGINNING), (sre.AT, sre.AT_BEGINNING_STRING))  # tuples: tokens may hold lists
_END = ((sre.AT, sre.AT_END), (sre.AT, sre.AT_END_STRING))
_REPEATS = (sre.MAX_REPEAT, sre.MIN_REPEAT)
# More open repeats than this make a failing search's backtracking grow with a high power of the text's length.
_MAX_OPEN_REPEATS = 2
# The structural guard misses some shapes ((a|a)*b backtracks on its overlapping alternatives): every match is bounded.
MATCH_TIMEOUT_S = 0.05
# Every match of one decision over a name's stored labels, together: many labels each under MATCH_TIMEOUT_S add up.
DECISION_TIMEOUT_S = 0.2
_DEADLINE: ContextVar[float | None] = ContextVar("regex_deadline", default=None)


@lru_cache(maxsize=256)
def _compiled(pattern: str, flags: str) -> tuple[regex.Pattern[str], re_parser.SubPattern] | None:
    if set(flags) - _FLAGS.keys():
        return None
    source = _python_source(pattern, flags)
    if source is None:
        return None
    try:
        parsed = re.compile(source, sum(_FLAGS[f] for f in set(flags)))
        tree = re_parser.parse(parsed.pattern, parsed.flags)
        if _backtracks(tree):
            return None
        return regex.compile(parsed.pattern, parsed.flags), tree
    except (re.error, regex.error):
        return None


def compile_regex(pattern: str, flags: str = "") -> regex.Pattern[str] | None:
    """Compile a supported, bounded XPath pattern."""
    compiled = _compiled(pattern, flags)
    return compiled[0] if compiled else None


@contextmanager
def time_budget(seconds: float) -> Iterator[None]:
    """Bound every :func:`search` inside the block by ``seconds`` in total; an inner budget never extends an outer."""
    outer = _DEADLINE.get()
    deadline = time.monotonic() + seconds
    token = _DEADLINE.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def search(rx: regex.Pattern[str], text: str) -> bool:
    """Search within the smaller of MATCH_TIMEOUT_S and the remaining decision time. Raises TimeoutError."""
    timeout = MATCH_TIMEOUT_S
    deadline = _DEADLINE.get()
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("the regular expression's time budget is spent")
    return rx.search(text, timeout=timeout) is not None


PATTERN = "pattern"


def spelled_name(pattern: str, flags: str = "") -> tuple[str, bool] | str | None:
    """Return (literal name, exact) or PATTERN for multiple spellings. Return None for an indeterminate test."""
    compiled = _compiled(pattern, flags)
    if compiled is None:
        return None
    rx, tree = compiled
    tokens = _flat(list(tree))
    named = [i for i, (op, av) in enumerate(tokens) if op == sre.LITERAL and _alnum(av)]
    if not named and _spells_alnum(tokens):
        return PATTERN  # letters or digits only inside groups or alternatives: spellings, not one name
    if not named:  # a name of punctuation only ("^\\+$") is a name when nothing but anchors stands around it
        named = [i for i, (op, _) in enumerate(tokens) if op == sre.LITERAL]
        if not named or any(op not in (sre.LITERAL, sre.AT) for op, _ in tokens):
            return None
    start, end = named[0], named[-1] + 1
    while start > 0 and tokens[start - 1][0] == sre.LITERAL:
        start -= 1
    while end < len(tokens) and tokens[end][0] == sre.LITERAL:
        end += 1
    before, run, after = tokens[:start], tokens[start:end], tokens[end:]
    if any(op != sre.LITERAL for op, _ in run) or _spells_alnum(before + after):
        return PATTERN  # letters or digits outside the one run: the name is spelled in pieces or alternatives
    name = "".join(chr(av) for _, av in run)
    try:
        context_only = _context_only(rx, name)
    except TimeoutError:
        return None
    if not context_only:
        return PATTERN  # the context must put a letter or digit beside the name: it is part of the spelling
    exact = "m" not in flags and len(before) == len(after) == 1 and before[0] in _START and after[0] in _END
    return name, exact


def escape(name: str) -> str:
    """``name`` as an XSD pattern that matches exactly it."""
    return "".join(f"\\{c}" if c in _METACHARACTERS else c for c in name)


def _strip_free_spacing(pattern: str) -> str:
    kept = []
    in_class = escaped = False
    for char in pattern:
        if not in_class and char in _WHITESPACE:
            continue
        kept.append(char)
        if not escaped and char in "[]":
            in_class = char == "["
        escaped = char == "\\" and not escaped
    return "".join(kept)


def _python_source(pattern: str, flags: str) -> str | None:
    r"""Translate XSD anchors, dot and XML whitespace. Reject Python extensions and unsupported class subtraction."""
    if "x" in flags:
        pattern = _strip_free_spacing(pattern)
    out: list[str] = []
    in_class = False
    i = 0
    while i < len(pattern):
        c, nxt = pattern[i], pattern[i + 1 : i + 2]
        i += 1
        if c == "\\":
            if nxt not in _XSD_ESCAPES:
                return None
            i += 1
            if nxt == "s":
                out.append(" \\t\\n\\r" if in_class else "[ \\t\\n\\r]")
            elif nxt == "S":
                if in_class:
                    return None  # a negated set inside a class cannot be written in Python
                out.append("[^ \\t\\n\\r]")
            else:
                out.append(c + nxt)
        elif in_class:
            if c == "[":
                return None
            in_class = c != "]"
            out.append(c)
        elif c == "[":
            in_class = True
            out.append(c)
        elif (c == "(" and nxt == "?") or (c == "{" and nxt == ",") or (c in "+*?}" and nxt == "+"):
            return None
        elif c == "$" and "m" not in flags:
            out.append("\\Z")
        elif c == "." and "s" not in flags:
            out.append("[^\\n\\r]")
        else:
            out.append(c)
    return None if in_class else "".join(out)


def _backtracks(tree: re_parser.SubPattern) -> bool:
    """Reject nested repeats and excessive open repeats, which can make a failed match superlinear."""
    repeats = list(_repeats(tree))
    nested = any(high > 1 and any(h > 1 for _, h, _ in _repeats(body)) for _, high, body in repeats)
    return nested or sum(high > 1 and low < high for low, high, _ in repeats) > _MAX_OPEN_REPEATS


def _repeats(tree: re_parser.SubPattern) -> Iterator[tuple[int, int, re_parser.SubPattern]]:
    """Every repeat in a parse tree as (min, max, body), each before the repeats inside it."""
    for op, av in tree:
        if op in _REPEATS:
            yield av
            yield from _repeats(av[2])
        elif op == sre.SUBPATTERN:
            yield from _repeats(av[-1])
        elif op == sre.BRANCH:
            for alternative in av[1]:
                yield from _repeats(alternative)


def _flat(tokens: list[tuple[object, object]]) -> list[tuple[object, object]]:
    """A group of literal characters reads as those characters: ``^(ABC)$`` spells ABC as ``^ABC$`` does."""
    out: list[tuple[object, object]] = []
    for op, av in tokens:
        inner = list(av[-1]) if op == sre.SUBPATTERN else []  # type: ignore[index]  # (group, flags, flags, pattern)
        if inner and all(t[0] == sre.LITERAL for t in inner):
            out.extend(inner)
        else:
            out.append((op, av))
    return out


def _alnum(code: object) -> bool:
    return isinstance(code, int) and chr(code).isalnum()


def _spells_alnum(node: object) -> bool:
    """Whether a letter or digit is spelled out anywhere in ``node`` (a class's members are a set, not a spelling)."""
    if isinstance(node, tuple) and len(node) == 2 and node[0] == sre.LITERAL:
        return _alnum(node[1])
    if isinstance(node, tuple) and node and node[0] == sre.IN:
        return False
    if isinstance(node, (list, tuple, re_parser.SubPattern)):
        return any(_spells_alnum(child) for child in node)
    return False


def _context_only(rx: regex.Pattern[str], name: str) -> bool:
    """Whether the pattern finds ``name`` with no letter or digit beside it, or never needs one there."""
    if any(search(rx, text) for text in (name, f" {name}", f"{name} ", f" {name} ")):
        return True
    alnum = string.ascii_letters + string.digits
    return not any(search(rx, c + name) or search(rx, name + c) for c in alnum)
