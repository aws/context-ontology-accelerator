# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Always-loaded pytest entry point. It loads the local AWS lane only when ``COA_AWS_TARGET=local``.

Kept free of boto3/moto imports so test runs that do not opt in pay nothing.
"""

from __future__ import annotations

import os

import pytest

TARGET_ENV = "COA_AWS_TARGET"
LANE_PLUGIN = "coa_local_aws.lane"
_STARTED: list[bool] = []


def lane_requested() -> bool:
    """Whether this run opted into the local lane with ``COA_AWS_TARGET=local``."""
    return os.environ.get(TARGET_ENV, "").strip().lower() == "local"


def lane_active() -> bool:
    """Whether the lane is on; fails closed when it was requested but the plugin never started.

    That happens with ``PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`` or ``-p no:coa_local_aws``: without the guard and the
    hermetic env, a lane test would run against whatever AWS credentials the shell holds.
    """
    if not lane_requested():
        return False
    if not _STARTED:
        raise pytest.UsageError(
            f"{TARGET_ENV}=local but the coa_local_aws plugin did not start; "
            "unset PYTEST_DISABLE_PLUGIN_AUTOLOAD or pass -p coa_local_aws, and remove any -p no:coa_local_aws"
        )
    return True


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Start the lane before any conftest runs, because conftests resolve AWS resources at import time."""
    if not lane_requested():
        return
    # moto reads this when its settings module is first imported: no CORS headers for a local process or browser page.
    os.environ["MOTO_DISABLE_GLOBAL_CORS"] = "true"
    early_config.pluginmanager.import_plugin(LANE_PLUGIN)
    lane = early_config.pluginmanager.get_plugin(LANE_PLUGIN)
    if lane is None:
        raise pytest.UsageError(f"{TARGET_ENV}=local but {LANE_PLUGIN} did not register")
    lane.start(early_config)
    _STARTED.append(True)
