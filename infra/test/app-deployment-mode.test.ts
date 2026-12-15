// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

/**
 * `deployment_mode` (#1769) must not change a public deployment: the whole app
 * synthesized with the switch unset and with `deployment_mode=public` gives the
 * same templates. A valid private config synthesizes with no public entry point.
 *
 * bin/app.ts reads SSM and EC2 at module scope, so it runs here as a
 * subprocess with no credentials, like app-synth-example-context.test.ts.
 */
const INFRA = path.resolve(__dirname, "..");
const CERT =
  "arn:aws:acm:us-west-2:111122223333:certificate/00000000-0000-0000-0000-000000000000";

function run(extra: Record<string, string>): { out: string; error?: string } {
  const out = fs.mkdtempSync(path.join(os.tmpdir(), "coa-mode-synth-"));
  const context = {
    ...JSON.parse(fs.readFileSync(path.join(INFRA, "cdk.json"), "utf8"))
      .context,
    ...JSON.parse(
      fs.readFileSync(
        path.join(INFRA, "test", "fixtures", "contexts", "all-on.json"),
        "utf8",
      ),
    ),
    ...extra,
    "aws:cdk:bundling-stacks": [],
  };
  try {
    execFileSync("npx", ["tsx", "bin/app.ts"], {
      cwd: INFRA,
      stdio: "pipe",
      env: {
        PATH: process.env.PATH ?? "",
        HOME: process.env.HOME ?? "",
        AWS_CONFIG_FILE: "/dev/null",
        AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
        AWS_EC2_METADATA_DISABLED: "true",
        AWS_ACCESS_KEY_ID: "none",
        AWS_SECRET_ACCESS_KEY: "none",
        AWS_ENDPOINT_URL: "http://127.0.0.1:9",
        CDK_DEFAULT_REGION: "us-west-2",
        CDK_OUTDIR: out,
        CDK_CONTEXT_JSON: JSON.stringify(context),
      },
    });
    return { out };
  } catch (e) {
    const err = e as { stderr?: Buffer; message: string };
    return { out, error: err.stderr?.toString() ?? err.message };
  }
}

// Two synths of the same code differ in values stamped at synth time: the
// authnz seed items' createdAt/updatedAt and the web stack's API redeploy ID
// (`api-redeploy-<epoch ms>`). Mask both before comparing.
const ISO_TIMESTAMP = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z/g;
const REDEPLOY_ID = /api-redeploy-\d+/g;

function templates(out: string): Record<string, string> {
  const result: Record<string, string> = {};
  for (const name of fs.readdirSync(out).sort()) {
    if (name.endsWith(".template.json")) {
      result[name] = fs
        .readFileSync(path.join(out, name), "utf8")
        .replace(ISO_TIMESTAMP, "<timestamp>")
        .replace(REDEPLOY_ID, "api-redeploy-<epoch>");
    }
  }
  return result;
}

describe("deployment_mode (#1769)", () => {
  jest.setTimeout(400_000);

  // `deployment_mode` unset and `public` resolve to the same mode before any
  // stack is built, so this guards the switch's parsing only. That public
  // templates match main is guarded by the public-mode shape tests in
  // test/foundation/web-stack.test.ts and the other stack tests.
  it("synthesizes the same templates with deployment_mode unset or public", () => {
    const unset = run({});
    const pub = run({ deployment_mode: "public" });
    expect(unset.error).toBeUndefined();
    expect(pub.error).toBeUndefined();
    const a = templates(unset.out);
    const b = templates(pub.out);
    expect(Object.keys(a).length).toBeGreaterThan(5);
    expect(Object.keys(b)).toEqual(Object.keys(a));
    for (const name of Object.keys(a)) {
      expect({ name, template: b[name] }).toEqual({ name, template: a[name] });
    }
  });

  it("fails private mode on missing settings before any stack is built", () => {
    const r = run({ deployment_mode: "private" });
    expect(r.error).toMatch(/Private mode requires context `ui_domain`/);
  });

  it("fails private mode on open ingress", () => {
    const r = run({
      deployment_mode: "private",
      ui_domain: "coa.acme.internal",
      ui_cert_arn: CERT,
      ingress_cidrs: "0.0.0.0/0",
    });
    expect(r.error).toMatch(/must not include "0.0.0.0\/0"/);
  });

  it("synthesizes a valid private config with no public entry point", () => {
    const r = run({
      deployment_mode: "private",
      ui_domain: "coa.acme.internal",
      ui_cert_arn: CERT,
      ingress_cidrs: "10.20.0.0/16",
    });
    expect(r.error).toBeUndefined();
    const t = templates(r.out);
    const names = Object.keys(t);
    expect(names.some((n) => n.includes("edge-waf"))).toBe(false);
    for (const name of names) {
      expect({
        name,
        cloudFront: t[name].includes("AWS::CloudFront::Distribution"),
      }).toEqual({
        name,
        cloudFront: false,
      });
    }
    const web = names.find((n) => n.endsWith("-web.template.json"));
    expect(web).toBeDefined();
    expect(t[web!]).toContain('"Scheme":"internal"');
    const serve = names.find((n) => n.endsWith("-serve.template.json"));
    expect(serve).toBeDefined();
    expect(
      t[serve!].match(/"AWS::BedrockAgentCore::ResourcePolicy"/g),
    ).toHaveLength(2);
  });

  it("locks the MCP and Context Manager runtimes with the playground on", () => {
    const r = run({
      deployment_mode: "private",
      ui_domain: "coa.acme.internal",
      ui_cert_arn: CERT,
      ingress_cidrs: "10.20.0.0/16",
      playground: "true",
    });
    expect(r.error).toBeUndefined();
    const t = templates(r.out);
    for (const stack of ["-serve.template.json", "-mcp.template.json"]) {
      const name = Object.keys(t).find((n) => n.endsWith(stack));
      expect(name).toBeDefined();
      expect({
        stack,
        policies:
          t[name!].match(/"AWS::BedrockAgentCore::ResourcePolicy"/g)?.length ??
          0,
      }).toEqual({ stack, policies: 2 });
    }
  });

  it("adds no runtime lock in public mode with the playground on", () => {
    const r = run({ playground: "true" });
    expect(r.error).toBeUndefined();
    const all = Object.values(templates(r.out)).join("");
    expect(all).not.toContain("AWS::BedrockAgentCore::ResourcePolicy");
  });

  it("rejects an unknown mode", () => {
    const r = run({ deployment_mode: "hybrid" });
    expect(r.error).toMatch(/must be one of public, private/);
  });
});
