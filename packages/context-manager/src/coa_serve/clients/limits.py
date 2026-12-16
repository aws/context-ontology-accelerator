# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Limits shared by the graph clients and the code that checks queries for them.

Kept apart from ``neptune.py`` because that module imports the HTTP retry and signing libraries, which the metric API
Lambda's bundle does not carry: the SPARQL firewall, which the metric service uses to check a stored query, needs only
this number.
"""

from __future__ import annotations

DEFAULT_MAX_RESULTS = 10_000
"""The most rows one graph query returns, whatever the query's own LIMIT."""
