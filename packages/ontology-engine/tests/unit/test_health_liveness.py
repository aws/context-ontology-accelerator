# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``/health`` answers while every request thread is taken.

ECS probes ``/health`` every 30 s with a 10 s timeout and replaces the task after 5 failed
probes in a row. The engine's routes are sync, so FastAPI runs each of them on anyio's thread
pool (40 threads), and a console query can hold one of those threads for its 20 s budget. A
sync ``/health`` waits for a free thread like any of them, so one viewer who keeps 40 queries
in flight could get the only task replaced.
"""

from __future__ import annotations

import anyio
import httpx
import pytest
from anyio import to_thread
from coa_ontology.main import app

pytestmark = pytest.mark.unit


def test_health_answers_with_every_worker_thread_taken():
    async def probe() -> httpx.Response:
        limiter = to_thread.current_default_thread_limiter()
        holders = [object() for _ in range(int(limiter.total_tokens))]
        for holder in holders:
            await limiter.acquire_on_behalf_of(holder)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
                # Well under the ECS probe's 10 s; a probe that needs a thread waits forever here.
                with anyio.fail_after(5):
                    return await client.get("/health")
        finally:
            for holder in holders:
                limiter.release_on_behalf_of(holder)

    response = anyio.run(probe)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
