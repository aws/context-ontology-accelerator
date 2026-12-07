# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The client repositories the client-contract freshness check reads: named by the environment only."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path


def client_repos(env: Mapping[str, str]) -> tuple[Path, Path] | None:
    """(demo UI, plain-language front end) from DEMO_UI_REPO and NL_FRONTEND_REPO; None unless both are set."""
    demo, nl = env.get("DEMO_UI_REPO"), env.get("NL_FRONTEND_REPO")
    return (Path(demo), Path(nl)) if demo and nl else None
