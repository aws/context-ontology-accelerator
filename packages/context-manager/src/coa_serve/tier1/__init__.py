# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 — Deterministic metric resolution.

Fragment path layout (``fragment_serve`` wires it):

- ``matcher/`` — question → ``ResolvedCall``; one sub-package per mode (``spacy``).
- ``composer/`` — ``ResolvedCall`` → governed query; one sub-package per mode (``sql``).
- ``metric_types`` — the shared contract between them (``ResolvedCall``, ``FragmentMetric``).
- ``values`` / ``value_index`` — value grounding every matcher mode uses.
- ``lexicon/`` — per-language resources (model, closed-class words).
"""

from .metric_resolver import MetricDefinition, MetricMatch, MetricResolver

__all__ = ["MetricDefinition", "MetricMatch", "MetricResolver"]
