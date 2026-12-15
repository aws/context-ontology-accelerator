# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Enable the same local CLI through python -m."""

from __future__ import annotations

from coa_metric_graph.cli import main

raise SystemExit(main())
