# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On/off configuration flags read one way everywhere (e.g. ``COA_ALLOW_EXCLUSION``)."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

ON = frozenset({"on", "true", "1", "yes"})
OFF = frozenset({"off", "false", "0", "no"})


def flag_on(name: str, default: bool) -> bool:
    """Whether the flag ``name`` is on: unset or blank is ``default``, and on, true, 1 and yes are on.

    Off, false, 0 and no are off. Any other word is off too, whatever the default, and logged: a mistyped off never
    leaves a feature on.
    """
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in ON:
        return True
    if value not in OFF:
        logger.warning("flag_value_unknown", extra={"flag": name, "value": value})
    return False
