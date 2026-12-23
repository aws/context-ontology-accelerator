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

// An empty home of the tests' own: the wrapper refuses a user ~/.cdk.json, and the developer's must not
// decide the result. A test that wants one passes HOME itself.
const EMPTY_HOME = fs.mkdtempSync(path.join(os.tmpdir(), "deploy-env-home-"));
// With a home of its own, a python3 shim (asdf, mise) on PATH may find no install: put the
// interpreter this run's python3 resolves to first on the wrapper's PATH. Asked with -I -S, so no start-up
// hook (a sitecustomize, a .pth) can add a line to what it prints.
const PY_BIN = fs.mkdtempSync(path.join(os.tmpdir(), "deploy-env-bin-"));
fs.symlinkSync(
  execFileSync(
    "python3",
    ["-I", "-S", "-c", "import sys; print(sys.executable)"],
    {
      encoding: "utf8",
    },
  ).trim(),
  path.join(PY_BIN, "python3"),
);

function withPython(env: Record<string, string>): Record<string, string> {
  return {
    ...env,
    PATH: `${PY_BIN}${path.delimiter}${env.PATH ?? process.env.PATH ?? ""}`,
  };
}

function run(args: string[], env: Record<string, string>, bash = "bash") {
  return spawnSync(bash, [WRAPPER, ...args], {
    encoding: "utf8",
    env: withPython({ HOME: EMPTY_HOME, ...env }),
  });
}

// One bash on this host per version, macOS's 3.2 and a bash 5 among them where both are installed: bash 4.1
// and later pass on to children a name that is not an identifier (CDK-BUILD) without listing it in
// compgen -e, while 3.2 lists it, and the check of the CDK names must hold on both.
const BASHES: string[] = (() => {
  const found = new Map<string, string>();
  const onPath = spawnSync("bash", ["-c", 'printf %s "$BASH"'], {
    encoding: "utf8",
  }).stdout;
  for (const candidate of [
    "/bin/bash",
    "/usr/bin/bash",
    "/opt/homebrew/bin/bash",
    "/usr/local/bin/bash",
    onPath,
  ]) {
    if (!candidate || !fs.existsSync(candidate)) continue;
    // One that does not run here (another CPU's binary) gives no status, and is skipped.
    const probe = spawnSync(
      candidate,
      ["-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'],
      { encoding: "utf8", timeout: 10000 },
    );
    const version = (probe.stdout ?? "").trim();
    if (probe.status === 0 && version && !found.has(version)) {
      found.set(version, candidate);
    }
  }
  return [...found.values()];
})();

function python(args: string[]): string {
  // -I as the wrapper runs it, so a digest computed here is the one the wrapper compares.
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

  it("names no API route in the all-on test context: serve invokes the metric API function directly", () => {
    const allOn = JSON.parse(fs.readFileSync(ALL_ON, "utf8"));
    expect(allOn).not.toHaveProperty("serve_evaluate_api_url");
    expect(allOn).not.toHaveProperty("evaluate_api");
  });

  const SERVE_KEYS = [
    "serve",
    "serve_graph_tier1",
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
  it.each(
    [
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
      // cdk takes the account from the cache under CDK_HOME without asking STS.
      "CDK_HOME",
    ].flatMap((name) => BASHES.map((bash) => [name, bash])),
  )(
    "refuses, before any check or AWS call, %s in the environment, on %s",
    (name, bash) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(
        ["deploy", dir, "0".repeat(64)],
        { ...DEPLOYMENT, [name]: "x" },
        bash,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(`refuses ${name}`);
    },
  );

  // cdk reads such a name as an option too (CDK-BUILD as --build), from the environment it gets.
  it.each(
    BASHES.flatMap((bash) =>
      ["CDK-BUILD", "CDK.ROLE.ARN"].map((name) => [bash, name]),
    ),
  )(
    "refuses, before any check or AWS call, on %s, %s in the environment, a name that is not an identifier",
    (bash, name) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(
        ["deploy", dir, "0".repeat(64)],
        { ...DEPLOYMENT, [name]: "x" },
        bash,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(`refuses ${name}`);
    },
  );

  it.each(BASHES)(
    "refuses, on %s, a name with a line break, shown as its JSON on one line",
    (bash) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(
        ["deploy", dir, "0".repeat(64)],
        { ...DEPLOYMENT, "CDK\nX": "x" },
        bash,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain('refuses "CDK\\nX" in the environment');
    },
  );

  it.each(BASHES)(
    "refuses, on %s, an allowed name with a space after it, shown as its JSON",
    (bash) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = run(
        ["deploy", dir, "0".repeat(64)],
        { ...DEPLOYMENT, "CDK_DOCKER ": "x" },
        bash,
      );
      expect(out.status).toBe(2);
      expect(out.stderr).toContain('refuses "CDK_DOCKER " in the environment');
    },
  );

  // The check asks the python3 on PATH which interpreter it runs and runs that one directly: a script in front
  // of it (a shim, or a wrapper handing it less, here without a harmless name) hides nothing from the check.
  const SCRIPTS: [string, string][] = [
    ["a shim", `exec "${path.join(PY_BIN, "python3")}" "$@"`],
    [
      "a wrapper that drops a name",
      `exec env -u CDK-X "${path.join(PY_BIN, "python3")}" "$@"`,
    ],
  ];
  function withScript(body: string): string {
    const bin = fs.mkdtempSync(path.join(os.tmpdir(), "deploy-env-script-"));
    fs.writeFileSync(path.join(bin, "python3"), `#!/bin/sh\n${body}\n`, {
      mode: 0o755,
    });
    return bin;
  }

  it.each(
    BASHES.flatMap((bash) =>
      SCRIPTS.map(([label, body]) => [bash, label, body]),
    ),
  )(
    "refuses deploy, on %s, with %s in front of python3, for the name it would hide",
    (bash, _label, body) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = spawnSync(bash, [WRAPPER, "deploy", dir, "0".repeat(64)], {
        encoding: "utf8",
        env: {
          HOME: EMPTY_HOME,
          PATH: `${withScript(body)}${path.delimiter}${process.env.PATH ?? ""}`,
          ...DEPLOYMENT,
          "CDK-X": "x",
        },
      });
      expect(out.status).toBe(2);
      expect(out.stderr).toContain("refuses CDK-X in the environment");
    },
  );

  it.each(BASHES)(
    "lets deploy through to the checks, on %s, with a python3 shim in front of the interpreter",
    (bash) => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      fs.writeFileSync(
        path.join(dir, "a.template.json"),
        JSON.stringify({ Resources: {} }),
      );
      const out = spawnSync(bash, [WRAPPER, "deploy", dir, "0".repeat(64)], {
        encoding: "utf8",
        env: {
          HOME: EMPTY_HOME,
          PATH: `${withScript(SCRIPTS[0][1])}${path.delimiter}${process.env.PATH ?? ""}`,
          ...DEPLOYMENT,
        },
      });
      expect(out.status).toBe(3);
    },
  );

  it("refuses deploy when it cannot check the CDK names in the environment", () => {
    // An executable python3 that fails: nothing tells which names cdk would get.
    const bin = fs.mkdtempSync(path.join(os.tmpdir(), "deploy-env-nopython-"));
    const failing = ["/usr/bin/false", "/bin/false"].find((p) =>
      fs.existsSync(p),
    );
    expect(failing).toBeDefined();
    fs.symlinkSync(failing as string, path.join(bin, "python3"));
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    const out = spawnSync("bash", [WRAPPER, "deploy", dir, "0".repeat(64)], {
      encoding: "utf8",
      env: {
        HOME: EMPTY_HOME,
        PATH: `${bin}${path.delimiter}${process.env.PATH ?? ""}`,
        ...DEPLOYMENT,
      },
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain("did not say which interpreter it runs");
    expect(out.stderr).toContain(
      "could not check the names in the environment that start with CDK",
    );
    expect(out.stderr).not.toContain("is not an executable file");
  });

  it.each(BASHES)(
    "says why the check of the CDK names failed, on %s in POSIX mode too",
    (bash) => {
      // A shell in POSIX mode hands -e on to a command substitution: the check's status must still be told.
      const failing = native("false");
      expect(failing).toBeDefined();
      const bin = withScript(
        `case "$*" in *sys.executable*) echo "${failing}"; exit 0 ;; esac\nexec "${path.join(PY_BIN, "python3")}" "$@"`,
      );
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
      const out = spawnSync(bash, [WRAPPER, "deploy", dir, "0".repeat(64)], {
        encoding: "utf8",
        env: {
          HOME: EMPTY_HOME,
          PATH: `${bin}${path.delimiter}${process.env.PATH ?? ""}`,
          ...DEPLOYMENT,
          POSIXLY_CORRECT: "1",
        },
      });
      expect(out.status).toBe(2);
      expect(out.stderr).toContain("ended with status 1");
    },
  );

  // A native program that runs no check: it prints what FAKE_CHECK_OUTPUT holds and exits 0. Built with the
  // host's C compiler: required under CI, else the cases that need it are skipped, saying why.
  const STAND_IN: { path?: string; reason?: string } = (() => {
    const compiler = ["cc", "gcc", "clang"].find(
      (c) => spawnSync("sh", ["-c", `command -v ${c}`]).status === 0,
    );
    // macOS's /usr/bin/cc without the Command Line Tools only asks to install them.
    const tools =
      process.platform !== "darwin" ||
      spawnSync("xcode-select", ["-p"]).status === 0;
    if (!compiler || !tools) {
      return {
        reason: "no C compiler on this host to build a native stand-in",
      };
    }
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "deploy-env-stand-in-"));
    fs.writeFileSync(
      path.join(dir, "stand-in.c"),
      [
        "#include <stdio.h>",
        "#include <stdlib.h>",
        "int main(void) {",
        '  const char *text = getenv("FAKE_CHECK_OUTPUT");',
        "  if (text != NULL) fputs(text, stdout);",
        "  return 0;",
        "}",
        "",
      ].join("\n"),
    );
    const built = spawnSync(
      compiler,
      ["-o", path.join(dir, "stand-in"), path.join(dir, "stand-in.c")],
      { encoding: "utf8", timeout: 120000 },
    );
    if (built.status === 0) return { path: path.join(dir, "stand-in") };
    const why = String(built.error ?? built.stderr)
      .trim()
      .slice(0, 200);
    return { reason: `the C compiler could not build the stand-in: ${why}` };
  })();
  if (STAND_IN.reason) {
    (process.env.CI ? it : it.skip)(
      `refuses deploy when the interpreter prints a line of its own: ${STAND_IN.reason}`,
      () => {
        throw new Error(`${STAND_IN.reason}; the CI test images have gcc`);
      },
    );
  }
  const native = (name: string) =>
    [`/usr/bin/${name}`, `/bin/${name}`].find((p) => fs.existsSync(p));
  const NO_VERDICT: [string, string | undefined, string, string][] = [
    ["no output and status 0 (true)", native("true"), "", "did not report"],
    ["several lines (echo)", native("echo"), "", "did not report"],
    [
      "the pass line of another run",
      STAND_IN.path,
      `pass ${"0".repeat(32)}`,
      "did not report",
    ],
    ["a line of another shape", STAND_IN.path, "pass", "did not report"],
    [
      "several lines that start with CDK",
      STAND_IN.path,
      "CDK_SAMPLE\nCDK_OTHER",
      "did not report",
    ],
    ["status 1 (false)", native("false"), "", "ended with status 1"],
  ];

  it.each(
    BASHES.flatMap((bash) =>
      NO_VERDICT.flatMap(
        ([label, interpreter, printed, said]): [
          string,
          string,
          string,
          string,
          string,
        ][] => (interpreter ? [[bash, label, interpreter, printed, said]] : []),
      ),
    ),
  )(
    "refuses deploy, on %s, before any AWS or cdk call, when the interpreter python3 names gives %s",
    (bash, _label, interpreter, printed, said) => {
      // python3 names an executable file, so the check runs it, but what it prints is not the line the check
      // prints once it has gone through every name, or it fails: nothing counts as checked.
      const bin = withScript(
        `case "$*" in *sys.executable*) echo "${interpreter}"; exit 0 ;; esac\nexec "${path.join(PY_BIN, "python3")}" "$@"`,
      );
      const log = path.join(bin, "calls.log");
      for (const name of ["aws", "npx", "cdk"]) {
        fs.writeFileSync(
          path.join(bin, name),
          `#!/bin/sh\necho "${name} $*" >> "${log}"\nexit 1\n`,
          { mode: 0o755 },
        );
      }
      // A reviewed assembly and its digest: had the check passed, deploy would go on to its AWS calls.
      const dir = assembly({ "a.template.json": { Resources: {} } });
      const reviewed = python(["normalized", dir]);
      const out = spawnSync(bash, [WRAPPER, "deploy", dir, reviewed], {
        encoding: "utf8",
        env: {
          HOME: EMPTY_HOME,
          PATH: `${bin}${path.delimiter}${process.env.PATH ?? ""}`,
          ...DEPLOYMENT,
          FAKE_CHECK_OUTPUT: printed,
        },
      });
      expect(out.status).toBe(2);
      expect(out.stderr).toContain(said);
      expect(out.stderr).toContain(
        "could not check the names in the environment that start with CDK",
      );
      expect(fs.existsSync(log)).toBe(false);
    },
  );

  it("says why it refuses CDK_HOME: cdk takes the account from the cache under it", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    const out = run(["deploy", dir, "0".repeat(64)], {
      ...DEPLOYMENT,
      CDK_HOME: "/nonexistent/cdk-home",
    });
    expect(out.status).toBe(2);
    expect(out.stderr).toContain(
      "takes the account from the cache under it without asking STS",
    );
  });

  it.each(
    [
      "CDK_DEFAULT_ACCOUNT",
      "CDK_DEFAULT_REGION",
      "CDK_DOCKER",
      "CDK_DISABLE_VERSION_CHECK",
      "CDK_DISABLE_CLI_TELEMETRY",
    ].flatMap((name) => BASHES.map((bash) => [name, bash])),
  )("lets %s through to the checks, on %s", (name, bash) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cdkout-"));
    fs.writeFileSync(
      path.join(dir, "a.template.json"),
      JSON.stringify({ Resources: {} }),
    );
    const out = run(
      ["deploy", dir, "0".repeat(64)],
      { ...DEPLOYMENT, [name]: "x" },
      bash,
    );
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
      env: withPython({ HOME: home, ...DEPLOYMENT }),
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
        env: withPython({ ...hermetic, ...DEPLOYMENT }),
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
