# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the tool modules: response-shape tolerance, paging, file sandboxing and URL redaction."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from enum import Enum
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError

from coa_workflow_agents.clients.coa_api_client import CoaApiError, build_request, sanitized_route

logger = structlog.get_logger(__name__)


def build_model[M: BaseModel](model: type[M], label: str, /, **fields: Any) -> M:
    """``build_request`` with a pydantic failure re-raised as a short ``ValueError`` naming each field."""
    try:
        return build_request(model, **fields)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise ValueError(f"invalid {label}: {problems}") from exc


def require_name(name: str, noun: str, max_len: int = 128) -> None:
    """Raise ``ValueError`` unless ``name`` is a string of 1 to ``max_len`` characters that is not blank."""
    if not isinstance(name, str) or not name.strip() or len(name) > max_len:
        raise ValueError(f"{noun} must be 1-{max_len} non-blank characters")


def enum_arg[E: Enum](enum: type[E], value: str | None, name: str) -> E | None:
    """``value`` as a member of the generated ``enum``, ``None`` when not given; a bad one names the argument."""
    if value is None:
        return None
    try:
        return enum(value)
    except ValueError:
        raise ValueError(f"{name} {value!r} is not one of {[e.value for e in enum]}") from None


def as_list(value: Any) -> list[Any]:
    """``value`` if it is a list, else ``[]`` (COA sends ``null`` for some empty lists)."""
    return value if isinstance(value, list) else []


def clamp(value: int, low: int, high: int) -> int:
    """``int(value)`` clamped into ``[low, high]``, for model-supplied page sizes."""
    return max(low, min(high, int(value)))


def envelope_items(resp: Any, *plural_keys: str) -> list[dict[str, Any]]:
    """The entities of a list response: a bare list, or the first list under ``items`` or ``plural_keys``.

    Non-object entries are dropped.
    """
    if isinstance(resp, list):
        return [x for x in resp if isinstance(x, dict)]
    if isinstance(resp, dict):
        for key in ("items", *plural_keys):
            value = resp.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


def collect_pages_capped(
    fetch: Callable[[str | None], Any], *plural_keys: str, max_items: int
) -> tuple[list[dict[str, Any]], bool]:
    """At most ``max_items`` entities from the pages, and whether more may remain.

    ``fetch(token)`` returns one page. An empty page with a ``nextToken`` is followed. A repeated
    token stops the loop. The flag is true when entities were cut off, or when a ``nextToken``
    was left unread (that page may be empty).
    """
    items: list[dict[str, Any]] = []
    next_token: str | None = None
    seen_tokens: set[str] = set()
    while True:
        page = fetch(next_token)
        items.extend(envelope_items(page, *plural_keys))
        token = page.get("nextToken") if isinstance(page, dict) else None
        next_token = token if isinstance(token, str) and token else None
        if token is not None and not isinstance(token, str):
            logger.warning("collect_pages.non_string_next_token_ignored", token_type=type(token).__name__)
        if next_token is None:
            return items[:max_items], len(items) > max_items
        if next_token in seen_tokens:
            logger.warning("collect_pages.repeated_next_token_stopped", pages=len(seen_tokens) + 1)
            return items[:max_items], len(items) > max_items
        if len(items) >= max_items:
            logger.warning("collect_pages.item_limit_reached", max_items=max_items)
            return items[:max_items], True
        seen_tokens.add(next_token)


def collect_pages(fetch: Callable[[str | None], Any], *plural_keys: str) -> list[dict[str, Any]]:
    """Every page's entities, following ``nextToken`` (``fetch(token)`` returns one page).

    An empty page with a ``nextToken`` is followed. A repeated token stops the loop.
    """
    return collect_pages_capped(fetch, *plural_keys, max_items=sys.maxsize)[0]


def safe_relative_path(path: str, *, label: str) -> str:
    """Resolve a model-supplied path inside the working directory, or raise ``ValueError``.

    Absolute paths and ``..`` escapes (symlinks resolved) are refused; ``label`` names it in the error.
    """
    if os.path.isabs(path):
        raise ValueError(f"{label} must be relative to the working directory, not absolute: {path!r}")
    cwd = os.path.realpath(os.getcwd())
    resolved = os.path.realpath(os.path.join(cwd, path))
    if resolved != cwd and not resolved.startswith(cwd + os.sep):
        raise ValueError(f"{label} escapes the working directory: {path!r}")
    return resolved


# Largest local file a tool uploads to a presigned S3 URL.
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


def has_hidden_part(resolved: str) -> bool:
    """True when a path ``safe_relative_path`` resolved has a hidden (dot) file or directory in it."""
    relative = os.path.relpath(resolved, os.path.realpath(os.getcwd()))
    return any(part.startswith(".") for part in relative.split(os.sep))


def open_regular_file(path: str, flags: int) -> int:
    """``os.open`` (new files mode 0o600) that refuses a symlink at ``path`` and anything but a regular file.

    A FIFO or device in the working directory would otherwise block the thread that opens it.
    """
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"{os.path.basename(path)!r} is not a regular file")
    return fd


def read_local_file(
    path: str, *, label: str, max_bytes: int = MAX_UPLOAD_BYTES, extensions: tuple[str, ...] | None = None
) -> tuple[str, bytes]:
    """``(resolved path, bytes)`` of a sandboxed file; empty or over ``max_bytes`` raises ``ValueError``.

    A hidden file or directory in the resolved path is refused, and so is a name outside ``extensions`` when
    they are given: both are judged on the path that is opened, so a link retargeted after a caller's own
    check is still refused. The bounded read is the size check, so there is no stat to race.
    """
    safe_path = safe_relative_path(path, label=label)
    if has_hidden_part(safe_path):
        raise ValueError(f"{label} must not be a hidden file or inside a hidden directory: {path!r}")
    if extensions is not None and not safe_path.lower().endswith(extensions):
        raise ValueError(f"{label} must be a {' or '.join(extensions)} file: {path!r}")
    with os.fdopen(open_regular_file(safe_path, os.O_RDONLY), "rb") as fh:
        data = fh.read(max_bytes + 1)
    if not data or len(data) > max_bytes:
        raise ValueError(f"{label} must point to a file of 1 byte to {max_bytes} bytes")
    return safe_path, data


def write_local_file(path: str, data: bytes) -> None:
    """Create a new regular file (mode 0o600) at a path ``safe_relative_path`` resolved, and write ``data``.

    ``FileExistsError`` if the path exists; a symlink there is refused, not followed. A failed write
    removes the partial file.
    """
    fd = open_regular_file(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(data)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def refuse_existing(path: str, label: str) -> None:
    """Raise ``ValueError`` if ``path`` exists (a link counts), so a tool never replaces a file."""
    if os.path.lexists(path):
        raise _exists_error(label)


def _exists_error(label: str) -> ValueError:
    return ValueError(f"{label} already exists; nothing is replaced. Choose a new file name")


def write_new_local_file(path: str, data: bytes, label: str) -> None:
    """Like ``write_local_file``, but a file created after ``refuse_existing`` checked is reported as ``ValueError``."""
    try:
        write_local_file(path, data)
    except FileExistsError as exc:
        raise _exists_error(label) from exc


# A COA role id (``roleId``), as the role tools accept it.
ROLE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def confirmation_code(canonical: str) -> str:
    """The short code a destructive preview hands back: 12 hex characters of the SHA-256 of ``canonical``."""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def first_present(obj: dict[str, Any], *keys: str) -> Any:
    """First present, non-None value among ``keys`` (snake/camel tolerance)."""
    for k in keys:
        if obj.get(k) is not None:
            return obj[k]
    return None


def first_str(obj: dict[str, Any], *keys: str) -> str | None:
    """``first_present``, as a string: for ids and statuses this package returns typed."""
    value = first_present(obj, *keys)
    return None if value is None else str(value)


def datasource_ids(obj: dict[str, Any]) -> list[str]:
    """Datasource ids on a job or proposal, top level or under ``metadata``, snake or camel case."""
    candidates: list[Any] = []
    for container in (obj, obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}):
        if not isinstance(container, dict):
            continue
        val = first_present(container, "datasource_ids", "datasourceIds", "datasourceId", "datasource_id")
        if isinstance(val, list):
            candidates.extend(val)
        elif val is not None:
            candidates.append(val)
    return [str(x) for x in candidates if x is not None]


PRESIGNED_URL_OMITTED = "<presigned URL omitted>"
# Query parameters of a SigV4 presigned S3 URL.
_PRESIGNED_MARKERS = ("X-Amz-Signature=", "X-Amz-Credential=", "X-Amz-Security-Token=")


def redact_presigned_urls(value: Any) -> Any:
    """Deep copy of ``value`` with every presigned S3 URL replaced: they are bearer credentials.

    Some responses embed them (``GetProposal``'s ``ontology_url``, for one), and tool results
    reach the model and the logs.
    """
    if isinstance(value, dict):
        return {k: redact_presigned_urls(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_presigned_urls(v) for v in value]
    if isinstance(value, str) and any(m in value for m in _PRESIGNED_MARKERS):
        return PRESIGNED_URL_OMITTED
    return value


def tolerate_initial_not_found(
    fetch: Callable[[], dict[str, Any]], placeholder: dict[str, Any], grace_s: float
) -> Callable[[], dict[str, Any]]:
    """Wrap a poll's ``fetch`` so a 404 within ``grace_s`` of now reads as ``placeholder``.

    COA's job and source reads are eventually consistent, so right after a
    create they can still answer 404; past the grace a 404 raises as usual.
    """
    not_found_until = time.monotonic() + grace_s

    def tolerant() -> dict[str, Any]:
        try:
            return fetch()
        except CoaApiError as exc:
            if exc.status_code == 404 and time.monotonic() < not_found_until:
                # Visible, so a poll that later fails shows its first states were the placeholder.
                logger.info("poll_initial_not_found_tolerated", route=sanitized_route(exc.path))
                return placeholder
            raise

    return tolerant
