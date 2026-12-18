# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Context Ontology Accelerator — Serve layer Context Manager."""

from __future__ import annotations

from .settings_env import expand_serve_settings

# Before any other coa_serve module is imported: several read the environment at import time.
expand_serve_settings()

__version__ = "0.4.1"
