// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";

describe("deployment model configuration wiring", () => {
  it("passes the SSM vision model setting to SourcesStack without inheriting the query LLM", () => {
    const appSource = fs.readFileSync(
      path.join(__dirname, "..", "bin", "app.ts"),
      "utf8",
    );

    expect(appSource).toMatch(/visionModelId:\s*config\.bedrockVisionModelId,/);
    expect(appSource).not.toMatch(/visionModelId:[^\n]*bedrockLlmModelId/);
  });

  it("passes the region-aware rule model to OntologyStack", () => {
    const appSource = fs.readFileSync(
      path.join(__dirname, "..", "bin", "app.ts"),
      "utf8",
    );

    expect(appSource).toMatch(
      /bedrockRuleModelId:\s*effectiveRuleModelId\(config,\s*deployRegion\),/,
    );
  });

  it("includes the configured vision model in deploy preflight checks", () => {
    const preflightSource = fs.readFileSync(
      path.join(__dirname, "..", "..", "scripts", "preflight-deploy.sh"),
      "utf8",
    );

    expect(preflightSource).toContain('"bedrockVisionModelId"');
    expect(preflightSource).toContain('"bedrockLlmModelId"');
  });

  it("counts only the VKG Lambda when checking reserved concurrency", () => {
    const preflightSource = fs.readFileSync(
      path.join(__dirname, "..", "..", "scripts", "preflight-deploy.sh"),
      "utf8",
    );

    expect(preflightSource).toContain("NUM_RESERVED_FNS=1 # VkgReloadFn");
    expect(preflightSource).not.toContain("SourcesPreProcessingFn");
  });

  it("keeps all vision-model defaults identical", () => {
    // The TS constant lives in @coa/shared next to the other model ids and is
    // only re-exported from infra/lib/constants.ts — a second definition there
    // would be exactly the drift this test exists to catch.
    const tsSharedConstants = fs.readFileSync(
      path.join(
        __dirname,
        "..",
        "..",
        "libs",
        "ts-shared",
        "src",
        "constants.ts",
      ),
      "utf8",
    );
    const infraConstants = fs.readFileSync(
      path.join(__dirname, "..", "lib", "constants.ts"),
      "utf8",
    );
    const pyConstants = fs.readFileSync(
      path.join(
        __dirname,
        "..",
        "..",
        "libs",
        "common",
        "src",
        "coa_common",
        "constants.py",
      ),
      "utf8",
    );
    const preflightSource = fs.readFileSync(
      path.join(__dirname, "..", "..", "scripts", "preflight-deploy.sh"),
      "utf8",
    );

    const tsDefault = tsSharedConstants.match(
      /DEFAULT_VISION_MODEL_ID\s*=\s*"([^"]+)"/,
    )?.[1];
    const pyDefault = pyConstants.match(
      /DEFAULT_VISION_MODEL_ID:\s*str\s*=\s*"([^"]+)"/,
    )?.[1];
    const preflightDefault = preflightSource.match(
      /_DEFAULT_VISION_MODEL_ID="([^"]+)"/,
    )?.[1];
    expect(tsDefault).toBeDefined();
    expect(pyDefault).toBe(tsDefault);
    expect(preflightDefault).toBe(tsDefault);
    expect(infraConstants).not.toMatch(/DEFAULT_VISION_MODEL_ID\s*=/);
  });
});
