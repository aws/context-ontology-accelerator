// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import {
  CLAUDE_HAIKU_4_5_PRICE,
  CLAUDE_SONNET_5_PRICE,
  COHERE_EMBED_V4_INPUT_PRICE,
  tokenPriceFor,
} from "../../lib/utils/bedrock-prices";
import { KNOWN_GEO_PREFIXES } from "../../lib/utils/model-region";

/**
 * The dashboard's prices (bedrock-prices.ts) and the InductionJobCostUsd
 * prices (coa_common/bedrock_metrics.py) cannot import each other, and #1506
 * was the two drifting apart from each other and from the AWS Price List.
 * These tests pin both to the Price List values and to each other.
 */

const BEDROCK_METRICS_PY = fs.readFileSync(
  path.join(
    __dirname,
    "..",
    "..",
    "..",
    "libs",
    "common",
    "src",
    "coa_common",
    "bedrock_metrics.py",
  ),
  "utf8",
);

/**
 * USD-per-1M-token rates of one `_PRICING` entry in bedrock_metrics.py. Each
 * rate is written `<price> / <divisor>`; the divisor must be 1_000_000, and a
 * model id or rate key that appears twice is an error (Python keeps the last
 * one, a first-match regex would read the first).
 */
function pythonRates(modelId: string): Record<string, number> {
  const escaped = modelId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const blocks = [
    ...BEDROCK_METRICS_PY.matchAll(
      new RegExp(`"${escaped}":\\s*\\{([^}]*)\\}`, "g"),
    ),
  ];
  if (blocks.length === 0) throw new Error(`no _PRICING entry for ${modelId}`);
  if (blocks.length > 1)
    throw new Error(`duplicate _PRICING entry for ${modelId}`);
  const rates: Record<string, number> = {};
  for (const m of blocks[0][1].matchAll(
    /"(\w+)":\s*([0-9.]+)(?:\s*\/\s*([0-9_]+))?/g,
  )) {
    if (m[1] in rates) throw new Error(`duplicate rate ${m[1]} for ${modelId}`);
    const divisor = m[3] === undefined ? 1 : Number(m[3].replace(/_/g, ""));
    // A bare 0.0 (no divisor) is the only rate allowed without one.
    if (divisor !== 1_000_000 && Number(m[2]) !== 0) {
      throw new Error(
        `${modelId} ${m[1]}: divisor ${m[3]}, expected 1_000_000`,
      );
    }
    rates[m[1]] = Number(m[2]);
  }
  return rates;
}

describe("Bedrock token prices (#1506)", () => {
  // AWS Price List API, AmazonBedrockFoundationModels, on-demand, read
  // 2026-11-05 (Claude effective 2026-09-01, Cohere Embed v4 2026-07-01).
  it("match the AWS Price List", () => {
    expect(CLAUDE_SONNET_5_PRICE).toEqual({
      standard: { input: 2.2, output: 11.0 },
      global: { input: 2.0, output: 10.0 },
    });
    expect(CLAUDE_HAIKU_4_5_PRICE).toEqual({
      standard: { input: 1.1, output: 5.5 },
      global: { input: 1.0, output: 5.0 },
    });
    expect(COHERE_EMBED_V4_INPUT_PRICE).toBe(0.12);
  });

  it.each([
    ["anthropic.claude-sonnet-5", CLAUDE_SONNET_5_PRICE],
    ["anthropic.claude-haiku-4-5-20251001-v1:0", CLAUDE_HAIKU_4_5_PRICE],
  ])("match bedrock_metrics.py for %s", (modelId, price) => {
    expect(pythonRates(modelId)).toEqual({
      input: price.standard.input,
      output: price.standard.output,
      global_input: price.global.input,
      global_output: price.global.output,
    });
  });

  it("match bedrock_metrics.py for cohere.embed-v4:0", () => {
    expect(pythonRates("cohere.embed-v4:0")).toEqual({
      input: COHERE_EMBED_V4_INPUT_PRICE,
      output: 0,
    });
  });

  it.each([
    "us.anthropic.claude-sonnet-5",
    "eu.anthropic.claude-sonnet-5",
    "apac.anthropic.claude-sonnet-5",
    "jp.anthropic.claude-sonnet-5",
    "anthropic.claude-sonnet-5",
  ])("price %s at the Standard usage type", (modelId) => {
    expect(tokenPriceFor(CLAUDE_SONNET_5_PRICE, modelId)).toBe(
      CLAUDE_SONNET_5_PRICE.standard,
    );
  });

  it.each([
    "global.anthropic.claude-sonnet-5",
    "GLOBAL.anthropic.claude-sonnet-5",
  ])("prices %s at the Standard, Global usage type", (modelId) => {
    expect(tokenPriceFor(CLAUDE_SONNET_5_PRICE, modelId)).toBe(
      CLAUDE_SONNET_5_PRICE.global,
    );
  });

  it("prices an inference-profile ARN at the Standard usage type (documented shortcut)", () => {
    expect(
      tokenPriceFor(
        CLAUDE_SONNET_5_PRICE,
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/global.anthropic.claude-sonnet-5",
      ),
    ).toBe(CLAUDE_SONNET_5_PRICE.standard);
  });

  // The public mirror ships no terraform/ and no ci/: skip only when both are absent, so a source checkout that
  // loses monitoring.tf still fails.
  const repo = path.join(__dirname, "..", "..", "..");
  const monitoringTf = path.join(
    repo,
    "terraform",
    "ontology",
    "monitoring.tf",
  );
  const itWithTerraform =
    fs.existsSync(monitoringTf) || fs.existsSync(path.join(repo, "ci"))
      ? it
      : it.skip;

  itWithTerraform("match the copy in terraform/ontology/monitoring.tf", () => {
    const tf = fs.readFileSync(monitoringTf, "utf8");
    const block = tf.match(/bedrock_prices = \{([\s\S]*?)\n  \}\n/);
    if (!block) throw new Error("no bedrock_prices local in monitoring.tf");
    const rate = (family: string, usage: string, kind: string) => {
      const m = block[1].match(
        new RegExp(
          `${family}\\s*=\\s*\\{[^\\n]*?${usage}\\s*=\\s*\\{[^}]*?${kind}\\s*=\\s*([0-9.]+)`,
        ),
      );
      if (!m) throw new Error(`no ${family}.${usage}.${kind} in monitoring.tf`);
      return Number(m[1]);
    };
    for (const [family, price] of [
      ["sonnet", CLAUDE_SONNET_5_PRICE],
      ["haiku", CLAUDE_HAIKU_4_5_PRICE],
    ] as const) {
      for (const usage of ["standard", "global"] as const) {
        expect(rate(family, usage, "input")).toBe(price[usage].input);
        expect(rate(family, usage, "output")).toBe(price[usage].output);
      }
    }
    expect(block[1]).toMatch(
      new RegExp(`embed\\s*=\\s*${COHERE_EMBED_V4_INPUT_PRICE}\\b`),
    );
    expect(tf).not.toMatch(/\/1000\b/);
  });

  it("strip the same profile prefixes as bedrock_metrics.py", () => {
    const set = BEDROCK_METRICS_PY.match(
      /^_PROFILE_PREFIXES = frozenset\(\{([^}]*)\}\)/m,
    );
    if (!set) throw new Error("no _PROFILE_PREFIXES in bedrock_metrics.py");
    const python = [...set[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
    expect(new Set(python)).toEqual(new Set(KNOWN_GEO_PREFIXES));
  });
});
