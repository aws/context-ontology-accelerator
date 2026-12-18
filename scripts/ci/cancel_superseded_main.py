#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Cancel this deploy-test-stack job when main has moved on and the new head has a live pipeline.

Live means not failed, canceled or skipped: it has deployed, or still can. GitLab then skips the dev chain.
Fails open without a token or on any API error. See ci/README.md ("Superseded commits stand down").
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

# Statuses of the newer head pipeline that mean it will not deploy, so this one must not stand down. Any other
# status (running, success, ...) means it has deployed or still can.
_DEAD = frozenset({"failed", "canceled", "canceling", "skipped"})
_TIMEOUT_S = 20
_WAIT_FOR_CANCEL_S = 60


@dataclass(frozen=True)
class Decision:
    cancel: bool
    reason: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Raise on a redirect instead of re-sending the token to wherever it points."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def decide(env: dict[str, str], head_sha: str, head_statuses: list[str]) -> Decision:
    """Pure decision: cancel only a main push whose commit is no longer main's live head."""
    if env.get("CI_PIPELINE_SOURCE") != "push" or env.get("CI_COMMIT_BRANCH") != env.get("CI_DEFAULT_BRANCH"):
        return Decision(False, "not a main push pipeline")
    if head_sha == env.get("CI_COMMIT_SHA"):
        return Decision(False, "this commit is still the head of main")
    if not any(status not in _DEAD for status in head_statuses):
        return Decision(False, f"head {head_sha[:9]} has no pipeline that can deploy")
    return Decision(True, f"main moved to {head_sha[:9]}, which has its own pipeline")


def _api(env: dict[str, str], method: str, path: str) -> object:
    base = env["CI_API_V4_URL"].rstrip("/")
    project = env["CI_PROJECT_ID"]
    if not base.startswith("https://") or not project.isdigit():
        raise ValueError("unexpected CI_API_V4_URL or CI_PROJECT_ID")
    request = urllib.request.Request(
        f"{base}/projects/{project}/{path}", method=method, headers={"PRIVATE-TOKEN": env["GITLAB_API_TOKEN"]}
    )
    with _OPENER.open(request, timeout=_TIMEOUT_S) as response:
        return json.load(response)


def _head(env: dict[str, str]) -> tuple[str, list[str]]:
    branch = urllib.parse.quote(env["CI_DEFAULT_BRANCH"], safe="")
    head = _api(env, "GET", f"repository/branches/{branch}")["commit"]["id"]  # type: ignore[index]
    query = urllib.parse.urlencode({"ref": env["CI_DEFAULT_BRANCH"], "sha": head, "source": "push"})
    pipelines = _api(env, "GET", f"pipelines?{query}")
    return head, [p["status"] for p in pipelines]  # type: ignore[union-attr]


def main(env: dict[str, str]) -> int:
    if env.get("SUPERSEDED_CHECK") == "off":
        print("superseded check: SUPERSEDED_CHECK=off; deploying as usual")
        return 0
    if not env.get("GITLAB_API_TOKEN"):
        print("superseded check: GITLAB_API_TOKEN is not set; deploying as usual")
        return 0
    try:
        decision = decide(env, *_head(env))
        print(f"superseded check: {decision.reason}")
        if not decision.cancel:
            return 0
        job = env["CI_JOB_ID"]
        if not job.isdigit():
            raise ValueError("unexpected CI_JOB_ID")
        _api(env, "POST", f"jobs/{job}/cancel")
    except Exception as error:  # any failure must fall back to the normal deploy
        print(f"superseded check: {type(error).__name__} {getattr(error, 'code', '')}; deploying as usual")
        return 0
    print(f"superseded check: canceled job {job}; waiting for GitLab to stop it")
    time.sleep(_WAIT_FOR_CANCEL_S)
    print("superseded check: the job was not stopped; failing instead of deploying a superseded commit")
    return 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
