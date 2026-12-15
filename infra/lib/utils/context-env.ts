// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { IConstruct } from "constructs";

/**
 * Runtime environment variables taken from optional CDK context keys.
 *
 * Each `contextKey -> ENV_NAME` pair is emitted only when the context key is
 * present (`!== undefined`, so an explicit "0" or "false" still reaches the
 * runtime, which validates it). An absent key sets nothing, so the runtime's
 * own default stays the single source of truth for what "default" means.
 * `String()` keeps a JSON-number value from cdk.json a string env var.
 */
export function optionalContextEnv(
  node: IConstruct["node"],
  mapping: Readonly<Record<string, string>>,
): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [contextKey, envName] of Object.entries(mapping)) {
    const value: unknown = node.tryGetContext(contextKey);
    if (value !== undefined) env[envName] = String(value);
  }
  return env;
}

/** The governed-refusal policies serve accepts (`COA_GOVERNED_REFUSAL_POLICY`). */
export const GOVERNED_REFUSAL_POLICIES: readonly string[] = [
  "fallthrough",
  "answer",
];
