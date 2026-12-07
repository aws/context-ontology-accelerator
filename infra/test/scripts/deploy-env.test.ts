// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { execFileSync, spawnSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

/**
 * The deploy wrapper and its context carry no deployment's values. A deployment's account, profile and region
 * come from COA_DEPLOY_ACCOUNT, COA_DEPLOY_PROFILE and COA_DEPLOY_REGION, and its context from COA_DEPLOY_CONTEXT or
 * the uncommitted infra/contexts/local/<env>.json. The committed infra/contexts/example.json shows every key with a
 * placeholder. The checks before any AWS call (the reviewed digest, the SSM references) are unchanged.
 */
const INFRA = path.resolve(__dirname, "../..");
const REPO = path.resolve(INFRA, "..");
const EXAMPLE = path.join(INFRA, "contexts", "example.json");
// Every switch on: the context the stack's own deployment tests run with (not published).
const ALL_ON = path.join(INFRA, "test", "fixtures", "contexts", "all-on.json");
const WRAPPER = path.join(INFRA, "scripts", "deploy-env.sh");
const DIGEST = path.join(INFRA, "scripts", "cdkout_digest.py");

function run(args: string[], env: Record<string, string>) {
  return spawnSync("bash", [WRAPPER, ...args], {
    encoding: "utf8",
    env: { PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "", ...env },
  });
}

function python(args: string[]): string {
  return execFileSync("python3", ["-I", DIGEST, ...args], {
    encoding: "utf8",
  }).trim();
}

function assembly(files: Record<string, unknown>): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
  for (const [name, body] of Object.entries(files)) {
    fs.writeFileSync(path.join(dir, name), JSON.stringify(body));
  }
  return dir;
}

const DEPLOYMENT = {
  COA_DEPLOY_ACCOUNT: "111122223333",
  COA_DEPLOY_PROFILE: "example-profile",
  COA_DEPLOY_REGION: "us-west-2",
  COA_DEPLOY_CONTEXT: EXAMPLE,
};

describe("the example deploy context", () => {
  const context = JSON.parse(fs.readFileSync(EXAMPLE, "utf8"));

  // A deployer who copies it gets the defaults: every feature that is not yet supported off, and no demo graph
  // cluster (retained on deletion) is created.
  it("shows every switch at its default", () => {
    expect(context).toEqual({
      resource_prefix: "coa",
      env: "dev",
      project_tag: "coa-example",
      playground: "true",
      deny_bedrock: "false",
      evaluate_panel: "false",
    });
  });

  it("names the API route only by a placeholder in the all-on test context", () => {
    const allOn = JSON.parse(fs.readFileSync(ALL_ON, "utf8"));
    expect(allOn.serve_evaluate_api_url).toBe(
      "https://abc123def4.execute-api.us-west-2.amazonaws.com/prod/",
    );
  });

  const SERVE_KEYS = [
    "serve",
    "serve_graph_tier1",
    "serve_evaluate_api_url",
    "serve_tier1_refresh_interval_s",
  ];

  it("keeps every serve setting off by default (cdk.json carries none of them)", () => {
    const defaults = JSON.parse(
      fs.readFileSync(path.join(INFRA, "cdk.json"), "utf8"),
    ).context;
    for (const key of SERVE_KEYS) expect(defaults).not.toHaveProperty(key);
  });

  it("keeps a deployment's own context out of the repository", () => {
    const ignored = spawnSync(
      "git",
      ["-C", REPO, "check-ignore", "-q", "infra/contexts/local/coa-dev.json"],
      { encoding: "utf8" },
    );
    expect(ignored.status).toBe(0);
  });
});

describe("cdkout_digest.py", () => {
  const template = (time: string, redeploy: string, image: string) => ({
    Resources: {
      Seed: { Properties: { Item: `{"createdAt":{"S":"${time}"}}` } },
      Redeploy: { Properties: { Create: `{"id":"api-redeploy-${redeploy}"}` } },
      Task: {
        Properties: {
          Image: `x.dkr.ecr.us-west-2.amazonaws.com/cdk-hnb659fds-container-assets-\${AWS::AccountId}-\${AWS::Region}:${image}`,
        },
      },
    },
  });
  const a = "a".repeat(64);
  const b = "b".repeat(64);

  it("prints the exact digest as sha256sum *.template.json | sort | sha256sum", () => {
    const dir = assembly({
      "s.template.json": template("2026-10-21T06:15:45.159Z", "1", a),
    });
    const exact = python(["exact", dir]);
    const shell = execFileSync(
      "bash",
      ["-c", "sha256sum *.template.json | sort | sha256sum | cut -c1-64"],
      { cwd: dir, encoding: "utf8" },
    ).trim();
    expect(exact).toBe(shell);
  });

  it("gives one normalized digest across synth time, redeploy id and image fingerprint", () => {
    const one = assembly({
      "s.template.json": template("2026-10-21T06:15:45.159Z", "1", a),
    });
    const two = assembly({
      "s.template.json": template("2026-10-22T01:02:03.004Z", "2", b),
    });
    expect(python(["normalized", one])).toBe(python(["normalized", two]));
    expect(python(["exact", one])).not.toBe(python(["exact", two]));
  });

  it("changes the normalized digest for any other change", () => {
    const one = assembly({
      "s.template.json": template("2026-10-21T06:15:45.159Z", "1", a),
    });
    const changed = template("2026-10-21T06:15:45.159Z", "1", a);
    (changed.Resources as Record<string, unknown>).Extra = {
      Type: "AWS::SNS::Topic",
    };
    const two = assembly({ "s.template.json": changed });
    expect(python(["normalized", one])).not.toBe(python(["normalized", two]));
  });
});

describe("deploy-env.sh", () => {
  it.each([
    ["synth", "COA_DEPLOY_PROFILE"],
    ["synth", "COA_DEPLOY_REGION"],
    ["deploy", "COA_DEPLOY_ACCOUNT"],
  ])(
    "refuses %s without %s, naming it, before any AWS call",
    (cmd, missing) => {
      const env: Record<string, string> = { ...DEPLOYMENT };
      delete env[missing];
      const out = run(
        [cmd, fs.mkdtempSync(path.join(os.tmpdir(), "de-")), "0".repeat(64)],
        env,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(missing);
    },
  );

  it("refuses a context file that does not exist, naming it", () => {
    const out = run(["synth", os.tmpdir()], {
      ...DEPLOYMENT,
      COA_DEPLOY_CONTEXT: "/nonexistent/coa.json",
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain("/nonexistent/coa.json");
  });

  it("reads the environment's local context by default", () => {
    const env: Record<string, string> = {
      ...DEPLOYMENT,
      COA_DEPLOY_ENV: "no-such-env",
    };
    delete env.COA_DEPLOY_CONTEXT;
    const out = run(["synth", os.tmpdir()], env);
    expect(out.status).toBe(2);
    expect(out.stderr).toContain(
      path.join("infra", "contexts", "local", "no-such-env.json"),
    );
  });

  // Only arguments that change how the reviewed assembly is deployed, never what is deployed or with what, pass.
  it.each([
    ["--parameters", "coa-dev-serve:ImageUri=x"],
    ["--parameters=coa-dev-serve:ImageUri=x"],
    ["-c", "serve=false"],
    ["--context", "serve=false"],
    ["--context=serve=false"],
    ["--app", "other-cdkout"],
    ["--app=other-cdkout"],
    ["-a", "other-cdkout"],
    ["--build", "make"],
    ["-p", "./plugin.js"],
    ["--plugin", "./plugin.js"],
    ["--plugin=./plugin.js"],
    ["--role-arn", "arn:aws:iam::111122223333:role/other"],
    ["--hotswap"],
    ["--force"],
    ["coa-dev-serve"],
    ["--concurrency", "--app", "other-cdkout"],
    ["--concurrency=0"],
    ["--progress", "--plugin", "./plugin.js"],
    ["--progress=all"],
  ])(
    "refuses, before any check or AWS call, a deploy argument outside the allowed list: %s",
    (...args) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(
        ["deploy", dir, "0".repeat(64), "--exclusively", ...args],
        DEPLOYMENT,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(`refuses ${args[0]}`);
    },
  );

  // cdk reads every option from CDK_<OPTION> too (a command-line value wins), so only these may be set.
  it.each([
    "CDK_PARAMETERS",
    "CDK_PLUGIN",
    "CDK_CONTEXT",
    "CDK_CONTEXT_JSON",
    "CDK_ROLE_ARN",
    "CDK_BUILD",
    "CDK_HOTSWAP",
    "CDK_TAGS",
    "CDK_TOOLKIT_STACK_NAME",
    "CDKPARAMETERS",
    "CDKPLUGIN",
    "CDKAPP",
    "CDKROLEARN",
  ])("refuses, before any check or AWS call, %s in the environment", (name) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    const out = run(["deploy", dir, "0".repeat(64)], {
      ...DEPLOYMENT,
      [name]: "x",
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain(`refuses ${name}`);
  });

  it.each([
    "CDK_DEFAULT_ACCOUNT",
    "CDK_DEFAULT_REGION",
    "CDK_DOCKER",
    "CDK_DISABLE_VERSION_CHECK",
  ])("lets %s through to the checks", (name) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    fs.writeFileSync(
      path.join(dir, "a.template.json"),
      JSON.stringify({ Resources: {} }),
    );
    const out = run(["deploy", dir, "0".repeat(64)], {
      ...DEPLOYMENT,
      [name]: "x",
    });
    expect(out.status).toBe(3);
  });

  it("refuses, before any check or AWS call, a user ~/.cdk.json, whose plugins, tags and toolkit stack cdk merges in", () => {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), "home-"));
    fs.writeFileSync(
      path.join(home, ".cdk.json"),
      JSON.stringify({ plugin: ["./p.js"] }),
    );
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    const out = spawnSync("bash", [WRAPPER, "deploy", dir, "0".repeat(64)], {
      encoding: "utf8",
      env: { PATH: process.env.PATH ?? "", HOME: home, ...DEPLOYMENT },
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain(path.join(home, ".cdk.json"));
  });

  it("refuses deploy without the reviewed digest, naming it", () => {
    const out = run(
      ["deploy", fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"))],
      DEPLOYMENT,
    );
    expect(out.status).toBe(2);
    expect(out.stderr).toContain("normalized digest");
  });

  it.each([
    [["--exclusively"]],
    [["-e"]],
    [["--concurrency", "2"]],
    [["--concurrency=2"]],
    [["--progress", "events"]],
    [["--progress=events"]],
    [["--verbose"]],
    [["-v"]],
    [["--debug"]],
    [["--ci"]],
    [["--no-color"]],
  ])("passes the allowed deploy arguments %p on to the checks", (args) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    fs.writeFileSync(
      path.join(dir, "a.template.json"),
      JSON.stringify({ Resources: {} }),
    );
    const out = run(["deploy", dir, "0".repeat(64), ...args], DEPLOYMENT);
    expect(out.status).toBe(3);
  });

  it.each([["--concurrency"], ["--progress"]])(
    "refuses %s without its value",
    (flag) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(["deploy", dir, "0".repeat(64), flag], DEPLOYMENT);
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(flag);
    },
  );

  it("still refuses an assembly whose normalized digest is not the reviewed one", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    fs.writeFileSync(
      path.join(dir, "a.template.json"),
      JSON.stringify({ Resources: {} }),
    );
    const out = run(["deploy", dir, "0".repeat(64)], DEPLOYMENT);
    expect(out.status).toBe(3);
    expect(out.stdout + out.stderr).toContain("not the reviewed");
  });

  it("refuses, before any AWS call, a reviewed assembly whose SSM reference would replace a resource", () => {
    const dir = assembly({
      "probe.template.json": {
        Parameters: {
          AmiParam: {
            Type: "AWS::SSM::Parameter::Value<AWS::EC2::Image::Id>",
            Default:
              "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-6.1-arm64",
          },
        },
        Resources: {
          Probe: {
            Type: "AWS::EC2::Instance",
            Properties: { ImageId: { Ref: "AmiParam" } },
          },
        },
      },
    });
    const reviewed = python(["normalized", dir]);
    // No usable AWS credentials or network: if the check were missing, the wrapper must fail, never deploy.
    const hermetic = {
      PATH: process.env.PATH ?? "",
      HOME: fs.mkdtempSync(path.join(os.tmpdir(), "home-")),
      AWS_CONFIG_FILE: "/dev/null",
      AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
      AWS_EC2_METADATA_DISABLED: "true",
      HTTPS_PROXY: "http://127.0.0.1:9",
      HTTP_PROXY: "http://127.0.0.1:9",
    };
    let status = 0;
    let output = "";
    try {
      execFileSync("bash", [WRAPPER, "deploy", dir, reviewed], {
        encoding: "utf8",
        env: { ...hermetic, ...DEPLOYMENT },
        stdio: "pipe",
      });
    } catch (err: unknown) {
      const e = err as { status: number; stdout: string; stderr: string };
      status = e.status;
      output = `${e.stdout}${e.stderr}`;
    }
    expect(status).toBe(5);
    expect(output).toMatch(/REFUSE.*ImageId/);
    expect(output).not.toMatch(/is account/);
  });

  it("names no account, profile or region of its own", () => {
    const text = fs.readFileSync(WRAPPER, "utf8");
    expect(text).not.toMatch(/\b\d{12}\b/);
    expect(text).not.toMatch(/--profile [a-z]/);
    execFileSync("bash", ["-n", WRAPPER]);
  });
});

describe("deploy-env.sh synth and digest", () => {
  /** synth with this context file, and a fake npx that records the arguments cdk would get. */
  const synthWith = (context: Record<string, unknown>) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "synth-"));
    const contextFile = path.join(dir, "context.json");
    fs.writeFileSync(contextFile, JSON.stringify(context));
    const bin = path.join(dir, "bin");
    fs.mkdirSync(bin);
    const argsFile = path.join(dir, "npx-args");
    fs.writeFileSync(
      path.join(bin, "npx"),
      `#!/bin/bash\nprintf '%s\\n' "$@" > "${argsFile}"\n`,
      { mode: 0o755 },
    );
    // The VPC-CIDR guard reads the deployed network stack first; this fake AWS CLI answers as for a new
    // deployment ("does not exist"), so the guard passes and nothing reaches AWS or a real profile.
    fs.writeFileSync(
      path.join(bin, "aws"),
      `#!/bin/bash\necho "An error occurred (ValidationError): Stack does not exist" >&2\nexit 254\n`,
      { mode: 0o755 },
    );
    const out = run(["synth", path.join(dir, "out")], {
      ...DEPLOYMENT,
      COA_DEPLOY_CONTEXT: contextFile,
      PATH: `${bin}:${process.env.PATH ?? ""}`,
    });
    const args = fs.existsSync(argsFile)
      ? fs.readFileSync(argsFile, "utf8").split("\n")
      : null;
    return { out, args };
  };

  it("passes JSON booleans and numbers to cdk as cdk reads them: true, false, 60", () => {
    const { out, args } = synthWith({
      env: "dev",
      deny_bedrock: true,
      playground: false,
      serve_tier1_refresh_interval_s: 60,
    });
    expect(out.status).toBe(0);
    expect(args).toEqual(
      expect.arrayContaining([
        "env=dev",
        "deny_bedrock=true",
        "playground=false",
        "serve_tier1_refresh_interval_s=60",
      ]),
    );
  });

  it.each([[["a", "b"]], [{ nested: 1 }], [null]])(
    "refuses, before cdk runs, a context value that is not a string, number or boolean: %p",
    (value) => {
      const { out, args } = synthWith({ env: "dev", resource_prefix: value });
      expect(out.status).toBe(2);
      expect(out.stderr).toContain("resource_prefix");
      expect(args).toBeNull();
    },
  );

  it("refuses, before cdk runs, a context value holding a newline, which would become extra cdk arguments", () => {
    const { out, args } = synthWith({
      env: "dev",
      resource_prefix: "coa\n-c\ndeny_bedrock=false",
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain("resource_prefix");
    expect(args).toBeNull();
  });

  it.each([
    ["a missing assembly", "/nonexistent/cdkout"],
    ["an assembly with no templates", "EMPTY"],
  ])("fails the digest step for %s, printing no digest", (_what, dir) => {
    const folder =
      dir === "EMPTY" ? fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-")) : dir;
    const out = run(["digest", folder], DEPLOYMENT);
    expect(out.status).not.toBe(0);
    expect(out.stdout).not.toMatch(/[0-9a-f]{64}/);
  });
});
