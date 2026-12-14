# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Expand the packed ``SERVE_SETTINGS`` JSON object into the process environment.

The AgentCore runtime allows at most 50 environment variables, so the deployment carries serve's optional tuning
settings (timeouts, route budgets, strategies, governed Tier 1 settings) as one JSON object of string values in
``SERVE_SETTINGS`` (see ``infra/lib/stacks/services/serve-stack.ts``). ``coa_serve/__init__.py`` calls
:func:`expand_serve_settings` before any other ``coa_serve`` module is imported, so every reader, including the ones
that read the environment at import time (``timeouts.py``), sees the settings as ordinary variables.

A variable already present in the environment wins over its packed value, so local runs and tests that set one
directly behave as before. A value that is not valid JSON, not an object, or holds a non-string value fails startup
with :class:`ServeSettingsError` rather than being ignored: a silently dropped setting would run serve on a default the
deployment did not choose.

Standard library only: this runs before logging or any other ``coa_serve`` module is set up.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import MutableMapping

SERVE_SETTINGS_ENV = "SERVE_SETTINGS"

_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


class ServeSettingsError(ValueError):
    """``SERVE_SETTINGS`` is present but is not a JSON object of string values keyed by variable names."""


def expand_serve_settings(environ: MutableMapping[str, str] | None = None) -> dict[str, str]:
    """Set each packed setting that ``environ`` does not already hold; return the ones applied.

    ``environ`` defaults to ``os.environ``. An unset or empty ``SERVE_SETTINGS`` applies nothing.

    Raises:
        ServeSettingsError: the value is not a JSON object, a key is not an upper-case variable name (or is
            ``SERVE_SETTINGS`` itself), or a value is not a string.
    """
    env = os.environ if environ is None else environ
    raw = env.get(SERVE_SETTINGS_ENV, "")
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ServeSettingsError(f"{SERVE_SETTINGS_ENV} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ServeSettingsError(f"{SERVE_SETTINGS_ENV} must be a JSON object, got {type(parsed).__name__}")
    for name, value in parsed.items():
        if not _NAME.match(name) or name == SERVE_SETTINGS_ENV:
            raise ServeSettingsError(f"{SERVE_SETTINGS_ENV} has an invalid variable name: {name!r}")
        if not isinstance(value, str):
            raise ServeSettingsError(
                f"{SERVE_SETTINGS_ENV}[{name!r}] must be a string, got {type(value).__name__}: {value!r}"
            )
    applied = {name: value for name, value in parsed.items() if name not in env}
    env.update(applied)
    return applied
