// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { Construct } from "constructs";
import { contextExport } from "./context-export";
import { graphSourceNeptuneClusters } from "./graph-source-clusters";

/** Preserve the optional endpoint setting and export imports used by existing graph-route deployments. */
export function metricApiGraphNeptuneEndpoint(
  scope: Construct,
): string | undefined {
  const key = "metric_api_graph_neptune_endpoint";
  const raw: unknown = scope.node.tryGetContext(key);
  if (raw === undefined) return undefined;
  if (typeof raw !== "string" || !raw.trim()) {
    throw new Error(`${key} must be a Neptune endpoint host or export:<name>`);
  }
  const value = raw.trim();
  const imported = contextExport(value, key);
  if (
    imported === undefined &&
    !/^(?=.{1,253}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$/.test(
      value,
    )
  ) {
    throw new Error(`${key} must be a Neptune endpoint host or export:<name>`);
  }
  if (graphSourceNeptuneClusters(scope).length === 0) {
    throw new Error(`${key} needs non-empty graph_source_neptune_clusters`);
  }
  return imported ?? value;
}
