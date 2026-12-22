// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { spawnSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import * as cdk from "aws-cdk-lib";

import { assertDestroyAccount } from "../../lib/context";

/**
 * scripts/destroy.sh approves the account the AWS CLI sees, but `cdk ls` and `cdk destroy` use the CDK CLI's
 * credentials, and a "profile" in ~/.cdk.json or cdk.json beats AWS_PROFILE and the key variables. The script
 * passes `-c destroy_expected_account=<approved>`: a synth for another account, or for none, must fail.
 */

const check = (context: Record<string, string>, account: string | undefined) =>
  assertDestroyAccount(new cdk.App({ context }).node, account);

describe("the account destroy.sh approved", () => {
  test("a synth for that account goes on", () => {
    expect(() =>
      check({ destroy_expected_account: "123456789012" }, "123456789012"),
    ).not.toThrow();
  });

  test.each([
    ["another account", "999999999999"],
    ["no account", undefined],
  ])("a synth for %s fails", (_label, account) => {
    expect(() =>
      check({ destroy_expected_account: "123456789012" }, account),
    ).toThrow(/destroy_expected_account is 123456789012/);
  });

  test("the error names what sets the two CLIs apart, not the key variables both use first", () => {
    let message = "";
    try {
      check({ destroy_expected_account: "123456789012" }, "999999999999");
    } catch (error) {
      message = (error as Error).message;
    }
    expect(message).toContain(
      'check "profile" in ~/.cdk.json and infra/cdk.json, CDK_PROFILE, AWS_DEFAULT_PROFILE, ' +
        "AMAZON_ACCESS_KEY_ID and AWS_WEB_IDENTITY_TOKEN_FILE.",
    );
    expect(message).not.toContain("AWS_ACCESS_KEY_ID variables");
  });

  test("with no account, the error names the session token only the AWS CLI reads", () => {
    const messageFor = (account: string | undefined) => {
      try {
        check({ destroy_expected_account: "123456789012" }, account);
      } catch (error) {
        return (error as Error).message;
      }
      return "";
    };
    const hint = "it reads AWS_SESSION_TOKEN, not AWS_SECURITY_TOKEN";
    expect(messageFor(undefined)).toContain(hint);
    expect(messageFor("999999999999")).not.toContain(hint);
  });

  test("without it (deploys, CI) nothing is checked", () => {
    expect(() => check({}, undefined)).not.toThrow();
    expect(() => check({}, "999999999999")).not.toThrow();
  });
});

describe("bin/app.ts", () => {
  /**
   * Run as destroy.sh runs it, with the CDK CLI's account another one. Credentialless and every AWS endpoint
   * pointed at a closed local port, as test/app-synth-example-context.test.ts does, so nothing leaves the host.
   */
  test("stops a synth for another account before it synthesizes anything", () => {
    const infra = path.resolve(__dirname, "..", "..");
    const out = fs.mkdtempSync(path.join(os.tmpdir(), "coa-destroy-account-"));
    try {
      const context = {
        ...JSON.parse(fs.readFileSync(path.join(infra, "cdk.json"), "utf8"))
          .context,
        env: "dev",
        destroy_expected_account: "123456789012",
        "aws:cdk:bundling-stacks": [],
      };
      const run = spawnSync("npx", ["tsx", "bin/app.ts"], {
        cwd: infra,
        encoding: "utf8",
        timeout: 300_000,
        env: {
          PATH: process.env.PATH ?? "",
          HOME: process.env.HOME ?? "",
          AWS_CONFIG_FILE: "/dev/null",
          AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
          AWS_EC2_METADATA_DISABLED: "true",
          AWS_ACCESS_KEY_ID: "none",
          AWS_SECRET_ACCESS_KEY: "none",
          AWS_ENDPOINT_URL: "http://127.0.0.1:9",
          CDK_DEFAULT_ACCOUNT: "999999999999",
          CDK_DEFAULT_REGION: "us-west-2",
          CDK_OUTDIR: out,
          CDK_CONTEXT_JSON: JSON.stringify(context),
        },
      });
      expect(run.status).not.toBe(0);
      expect(run.stderr).toContain(
        "destroy_expected_account is 123456789012, but the CDK CLI's credentials are for account 999999999999",
      );
      expect(
        fs.readdirSync(out).filter((name) => name.endsWith(".template.json")),
      ).toEqual([]);
    } finally {
      fs.rmSync(out, { recursive: true, force: true });
    }
  }, 300_000);
});
