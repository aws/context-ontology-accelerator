// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * On-demand Bedrock token prices (USD per 1M tokens) for the ontology
 * dashboard's "Estimated run cost from AWS/Bedrock tokens" widget (#1506).
 *
 * CloudWatch metric math cannot look prices up, so these are copied by hand
 * from the AWS Price List API (service `AmazonBedrockFoundationModels`,
 * on-demand), read on 2026-11-05. Each rate was the same in us-east-1,
 * us-west-2, ap-northeast-1 and eu-west-1. Re-read them from the Price List
 * when AWS changes Bedrock pricing.
 *
 * `libs/common/src/coa_common/bedrock_metrics.py` keeps the same prices for
 * the `InductionJobCostUsd` metric, and `terraform/ontology/monitoring.tf`
 * (`bedrock_prices`) for Terraform deployments;
 * `infra/test/utils/bedrock-prices.test.ts` fails when any of them disagrees.
 *
 * The usage type follows the inference-profile prefix. Geographic profiles
 * (`us.`, `eu.`, `apac.`, `jp.`, ...) bill at the "Standard" usage type and
 * `global.` profiles at "Standard, Global", about 10% lower
 * (https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html).
 * A bare in-region model id is priced as Standard too.
 */

import { geoPrefixOf } from "./model-region";

export interface TokenPrice {
  /** USD per 1M input tokens. */
  readonly input: number;
  /** USD per 1M output tokens. */
  readonly output: number;
}

export interface ProfileTokenPrice {
  /** "Standard" usage type: geographic profiles and in-region ids. */
  readonly standard: TokenPrice;
  /** "Standard, Global" usage type: `global.` profiles. */
  readonly global: TokenPrice;
}

/**
 * Claude Sonnet 5, effective 2026-09-01. Standard: `*_input_tokens_standard`
 * / `*_output_tokens_standard`; Standard, Global:
 * `*_input_tokens_global_standard` / `*_output_tokens_global_standard`. The
 * Price List lists no separate long-context rate for this model.
 */
export const CLAUDE_SONNET_5_PRICE: ProfileTokenPrice = {
  standard: { input: 2.2, output: 11.0 },
  global: { input: 2.0, output: 10.0 },
};

/**
 * Claude Haiku 4.5, effective 2026-09-01. Standard: `*_InputTokenCount` /
 * `*_OutputTokenCount` ("Regional"); Standard, Global:
 * `*_InputTokenCount_Global` / `*_OutputTokenCount_Global`.
 */
export const CLAUDE_HAIKU_4_5_PRICE: ProfileTokenPrice = {
  standard: { input: 1.1, output: 5.5 },
  global: { input: 1.0, output: 5.0 },
};

/**
 * Cohere Embed v4, effective 2026-07-01: `*_InputTokenCount` (input only).
 * The Price List gives it no separate global usage type.
 */
export const COHERE_EMBED_V4_INPUT_PRICE = 0.12;

/**
 * The rates `modelId` is billed at, chosen by its inference-profile prefix.
 * shortcut: an inference-profile ARN has no recognised prefix, so a global
 * profile given as an ARN is priced at the Standard rate; parse the ARN's
 * resource id if deployments start configuring model ARNs.
 */
export function tokenPriceFor(
  price: ProfileTokenPrice,
  modelId: string,
): TokenPrice {
  return geoPrefixOf(modelId) === "global" ? price.global : price.standard;
}
