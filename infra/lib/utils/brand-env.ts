// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { IAspect } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { IConstruct } from "constructs";

import { resolveContext } from "../context";

const SKIP_BRAND_ENV_METADATA = "scl:skip-brand-env";

/** Exclude a Lambda that cannot accept environment variables, such as Lambda@Edge. */
export function excludeFromBrandEnv(fn: lambda.IFunction): void {
  fn.node.addMetadata(SKIP_BRAND_ENV_METADATA, true);
}

/**
 * Data-plane brand tokens for the runtime. They are static by design (see the
 * BRAND block in libs/ts-shared/src/constants.ts). Injecting them lets the
 * `graph_base_uri` and `event_source_prefix` context overrides reach the
 * runtime, and stops the runtime inferring graph IRIs from RESOURCE_PREFIX
 * (`{prefix}-{env}-`), which would not match the IRIs already in the graph.
 */
export function brandEnv(node: IConstruct["node"]): Record<string, string> {
  const { graphBaseUri, eventSourcePrefix } = resolveContext(node);
  return {
    GRAPH_BASE_URI: graphBaseUri,
    EVENT_SOURCE_PREFIX: eventSourcePrefix,
  };
}

/**
 * Applies {@link brandEnv} to every Lambda function and ECS container.
 *
 * Done as an aspect rather than by editing each of the ~32 `environment:` blocks
 * so a newly added function cannot miss it. Adding env vars changes only
 * resource properties, never construct paths, so no CloudFormation logical ID
 * moves.
 */
export class BrandEnvAspect implements IAspect {
  public visit(construct: IConstruct): void {
    if (construct instanceof lambda.Function) {
      if (
        construct.node.metadata.some(
          ({ type, data }) =>
            type === SKIP_BRAND_ENV_METADATA && data === true,
        )
      ) {
        return;
      }
      for (const [k, v] of Object.entries(brandEnv(construct.node))) {
        construct.addEnvironment(k, v);
      }
      return;
    }
    if (construct instanceof ecs.ContainerDefinition) {
      for (const [k, v] of Object.entries(brandEnv(construct.node))) {
        construct.addEnvironment(k, v);
      }
    }
  }
}
