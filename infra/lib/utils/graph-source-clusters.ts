// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import { contextExport } from "./context-export";

const CLUSTER_RESOURCE_ID = /^cluster-[A-Z0-9]+$/;

/**
 * The `graph_source_neptune_clusters` context value: the Neptune clusters outside this deployment that its graph
 * sources may live on (comma-separated cluster resource ids, `cluster-...`, or `export:<name>`, none by default).
 * The metric API and serve read a source's
 * data, and the sources verify probes it, only on this deployment's own clusters and these. Synth validates literal
 * ids and refuses cluster names, ARNs and patterns. Export values are trusted and cannot be validated at synth:
 * the deployment owner must ensure each export contains a cluster resource id, never a name, ARN or wildcard.
 */
export function graphSourceNeptuneClusters(scope: Construct): string[] {
  const value = scope.node.tryGetContext("graph_source_neptune_clusters");
  if (value === undefined || value === null) return [];
  const ids = String(value)
    .split(",")
    .map((id) => id.trim())
    .filter((id) => id !== "");
  const resolved = ids.map(
    (id) => contextExport(id, "graph_source_neptune_clusters") ?? id,
  );
  const invalid = ids.filter(
    (id) => !id.startsWith("export:") && !CLUSTER_RESOURCE_ID.test(id),
  );
  if (invalid.length > 0) {
    throw new Error(
      "graph_source_neptune_clusters must be comma-separated Neptune cluster resource ids (cluster-...) or export:<name>, " +
        `not names, ARNs or patterns: ${invalid.join(", ")}`,
    );
  }
  return resolved;
}

/** The data-access ARN, `arn:{partition}:neptune-db:{region}:{account}:{cluster resource id}/*`, of each listed cluster. */
export function graphSourceNeptuneClusterArns(
  scope: Construct,
  region: string,
  account: string,
): string[] {
  return graphSourceNeptuneClusters(scope).map(
    (id) => `arn:${cdk.Aws.PARTITION}:neptune-db:${region}:${account}:${id}/*`,
  );
}
