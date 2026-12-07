# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed metric model: separate stored objects instead of one fragment record.

ADR-001 splits today's single ``MetricDefinition`` + ``FragmentSpec`` record into
namespace-scoped objects: source, dataset (with fields), entity (member space),
relationship, segment and metric. Each object has a strict document codec that refuses
with a typed code, and ``catalog.Catalog`` validates references across objects inside
one namespace before anything is stored.

This package is store-agnostic and serves nothing yet. The serving routes keep reading
the legacy and fragment records unchanged.
"""
