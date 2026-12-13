// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { spawnSync } from "node:child_process";
import * as path from "node:path";

const INFRA = path.resolve(__dirname, "..");

describe("the product app agent-access gate", () => {
  it("fails synth before creating agent resources when enablement is requested early", () => {
    const result = spawnSync("npx", ["tsx", "bin/app.ts"], {
      cwd: INFRA,
      encoding: "utf8",
      env: {
        ...process.env,
        AWS_EC2_METADATA_DISABLED: "true",
        CDK_CONTEXT_JSON: JSON.stringify({
          agent_access_enabled: "true",
        }),
      },
    });

    expect(result.status).not.toBe(0);
    expect(`${result.stdout}\n${result.stderr}`).toContain(
      "agent_access_enabled=true requires all agent-access prerequisites",
    );
  });
});
