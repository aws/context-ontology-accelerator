// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { graphSourceNeptuneClusters } from "../../lib/utils/graph-source-clusters";
import { metricApiGraphNeptuneEndpoint } from "../../lib/utils/metric-graph-endpoint";

function scope(context: Record<string, unknown>) {
  return new cdk.Stack(new cdk.App({ context }), "Context");
}

describe("explicit external graph references", () => {
  it.each([
    "export:",
    "export:*",
    "export:has space",
    "export:bad,comma",
    "export:\nsource",
    `export:${"a".repeat(256)}`,
  ])("refuses malformed endpoint export %p", (value) => {
    expect(() =>
      metricApiGraphNeptuneEndpoint(
        scope({
          metric_api_graph_neptune_endpoint: value,
          graph_source_neptune_clusters: "cluster-ABC",
        }),
      ),
    ).toThrow(/metric_api_graph_neptune_endpoint/);
  });
  it.each([
    "export:",
    "export:*",
    "export:has space",
    "arn:aws:neptune-db:us-east-1:123456789012:cluster-ABC/*",
    "demo-name",
  ])("refuses malformed cluster reference %p", (value) => {
    expect(() =>
      graphSourceNeptuneClusters(
        scope({ graph_source_neptune_clusters: value }),
      ),
    ).toThrow(/graph_source_neptune_clusters/);
  });
  it("supports literal and exported cluster IDs in the same grant list", () => {
    const stack = scope({
      graph_source_neptune_clusters:
        "cluster-ABC,export:external:ClusterResourceId",
    });
    expect(stack.resolve(graphSourceNeptuneClusters(stack))).toEqual([
      "cluster-ABC",
      { "Fn::ImportValue": "external:ClusterResourceId" },
    ]);
  });
});
