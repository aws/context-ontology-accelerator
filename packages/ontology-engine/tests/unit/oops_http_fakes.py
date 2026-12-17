# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""httpx stand-ins for the OoPS! validator tests.

The validator streams the response (``client.stream(...)`` and
``response.iter_raw()``) so it can abandon an oversized body. These fakes
record what was sent and how much of the body was read. Not named ``test_*``,
so pytest does not collect it.
"""

from __future__ import annotations

import json
from collections.abc import Callable


class FakeStream:
    """Minimal stand-in for an httpx streaming response."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        status_exc: Exception | None = None,
        charset: str | None = None,
        chunk_size: int = 64 * 1024,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = body
        self._status_exc = status_exc
        self.encoding = charset or "utf-8"
        # Lower-case keys: the validator reads them the way httpx.Headers allows.
        self.headers = headers or {}
        self.chunk_size = chunk_size
        self.bytes_yielded = 0
        self.closed = False

    def raise_for_status(self) -> FakeStream:
        if self._status_exc is not None:
            raise self._status_exc
        return self

    def iter_raw(self):
        for start in range(0, len(self._body), self.chunk_size):
            chunk = self._body[start : start + self.chunk_size]
            self.bytes_yielded += len(chunk)
            yield chunk

    def __enter__(self) -> FakeStream:
        return self

    def __exit__(self, *exc_info) -> bool:
        self.closed = True
        return False


class FakeClient:
    """Records every ``stream`` call so request behaviour can be asserted."""

    def __init__(
        self,
        stream: FakeStream | None = None,
        *,
        raises: Exception | None = None,
        on_stream: Callable[[], None] | None = None,
    ) -> None:
        self.stream_obj = stream if stream is not None else FakeStream(b"<OOPSResponse><pitfalls /></OOPSResponse>")
        self.raises = raises
        # Called when the request is sent, so a test can move a fake clock while the headers are awaited.
        self.on_stream = on_stream
        self.calls: list[dict] = []

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def stream(self, method, url, *, content=None, headers=None):
        self.calls.append({"method": method, "url": url, "content": content, "headers": headers or {}})
        if self.on_stream is not None:
            self.on_stream()
        if self.raises is not None:
            raise self.raises
        return self.stream_obj


def xml_stream(body: str) -> FakeStream:
    return FakeStream(body.encode())


def json_stream(payload: dict) -> FakeStream:
    return FakeStream(json.dumps(payload).encode())
