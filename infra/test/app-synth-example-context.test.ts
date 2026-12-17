// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import {
  CLOSED,
  OPEN,
  SERVE_CLOSED,
  SERVE_MEMORY_OPEN,
  SERVE_MODEL_OPEN,
  SERVE_OPEN,
  SERVE_TOKEN_OPEN,
  denied,
} from "./helpers/iam-deny";

/**
 * The whole app, synthesized with the all-on test context
 * (test/fixtures/contexts/all-on.json), deploys no Bedrock resource and denies Bedrock on every
 * IAM role except embedding InvokeModel. bin/app.ts reads SSM and EC2 at module scope, so it runs here as a
 * child process with no credentials and every AWS endpoint pointed at a closed
 * local port (the credentialless synth path), and with asset bundling skipped.
 */
const INFRA = path.resolve(__dirname, "..");
// The all-on test context turns serve on; `serve: "false"` gives the serve-off shape.
const SERVE_STACKS = ["serve", "data-layer", "vkg"];
const NEVER = ["guardrail", "mcp"];
const SERVE_OFF = { serve: "false" };

type Resources = Record<string, { Type: string; Properties?: any }>;

const GRAPH_CONTEXT = {
  metric_api_graph_neptune_endpoint:
    "source.cluster-example.us-west-2.neptune.amazonaws.com",
  graph_source_neptune_clusters: "cluster-EXAMPLE",
  graph_namespace: "7c6f0e5a-0000-4000-8000-0000000000a7",
};

function synthesize(extra: Record<string, string> = {}): {
  out: string;
  stacks: Record<string, Resources>;
} {
  const out = fs.mkdtempSync(path.join(os.tmpdir(), "coa-example-synth-"));
  // The context names no graph namespace: a run here that wants one sets it itself.
  const committed = JSON.parse(
    fs.readFileSync(
      path.join(INFRA, "test", "fixtures", "contexts", "all-on.json"),
      "utf8",
    ),
  );
  const context = {
    ...JSON.parse(fs.readFileSync(path.join(INFRA, "cdk.json"), "utf8"))
      .context,
    ...committed,
    ...extra,
    "aws:cdk:bundling-stacks": [],
  };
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
  const stacks: Record<string, Resources> = {};
  for (const name of fs.readdirSync(out)) {
    if (name.endsWith(".template.json")) {
      const template = JSON.parse(
        fs.readFileSync(path.join(out, name), "utf8"),
      );
      stacks[name.replace(".template.json", "")] = template.Resources ?? {};
    }
  }
  return { out, stacks };
}

type Synth = { out: string; stacks: Record<string, Resources> };
const synths = new Map<string, Synth>();

/** One synth per context for the whole file (each takes about 90 s). */
function synthOnce(extra: Record<string, string>): Synth {
  const key = JSON.stringify(extra);
  if (!synths.has(key)) synths.set(key, synthesize(extra));
  return synths.get(key)!;
}

afterAll(() => {
  for (const { out } of synths.values()) {
    fs.rmSync(out, { recursive: true, force: true });
  }
});

function statements(document: any): any[] {
  const list = document?.Statement ?? [];
  return Array.isArray(list) ? list : [list];
}

/** Embedding InvokeModel is open and every other Bedrock and AgentCore request is denied. */
function deniesAllButEmbeddings(roleStatements: any[]): boolean {
  return (
    OPEN.every(
      ([action, resource]) => !denied(roleStatements, action, resource),
    ) &&
    CLOSED.every(([action, resource]) =>
      denied(roleStatements, action, resource),
    )
  );
}

/** Every statement that applies to the role: its inline policies and the policies attached to it by Ref. */
function roleStatements(resources: Resources, logicalId: string): any[] {
  const role = resources[logicalId];
  const inline = (role.Properties?.Policies ?? []).flatMap((p: any) =>
    statements(p.PolicyDocument),
  );
  const attached = Object.values(resources)
    .filter(
      (r) =>
        r.Type === "AWS::IAM::Policy" || r.Type === "AWS::IAM::ManagedPolicy",
    )
    .filter((r) =>
      (r.Properties?.Roles ?? []).some((ref: any) => ref?.Ref === logicalId),
    )
    .flatMap((r) => statements(r.Properties.PolicyDocument));
  return [...inline, ...attached];
}

describe("the app synth with the all-on test context and serve off (serve=false)", () => {
  let synth: Synth;

  beforeAll(() => {
    synth = synthOnce(SERVE_OFF);
  }, 600_000);

  it("has no guardrail stack and none of the Playground stacks", () => {
    const names = Object.keys(synth.stacks);
    expect(names).toContain("coa-dev-sources");
    for (const omitted of [...NEVER, ...SERVE_STACKS]) {
      expect(names).not.toContain(`coa-dev-${omitted}`);
    }
  });

  it("creates no Bedrock resource in any stack", () => {
    const bedrock = Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.entries(resources)
        .filter(([, r]) => r.Type.startsWith("AWS::Bedrock"))
        .map(([id, r]) => `${stack}/${id} ${r.Type}`),
    );
    expect(bedrock).toEqual([]);
  });

  it("denies Bedrock and AgentCore on every IAM role except embedding InvokeModel", () => {
    const roles = Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.entries(resources)
        .filter(([, r]) => r.Type === "AWS::IAM::Role")
        .map(([id]) => ({
          stack,
          id,
          ok: deniesAllButEmbeddings(roleStatements(resources, id)),
        })),
    );
    expect(roles.length).toBeGreaterThan(50);
    expect(roles.filter((r) => !r.ok).map((r) => `${r.stack}/${r.id}`)).toEqual(
      [],
    );
  });

  it("publishes the metric API role as the query consumer the sources pipeline grants", () => {
    const metric = synth.stacks["coa-dev-metric-service"];
    const param = Object.values(metric).find(
      (r) =>
        r.Type === "AWS::SSM::Parameter" &&
        r.Properties?.Name === "/coa/dev/serve/runtime-role-arn",
    );
    expect(param?.Properties?.Value?.["Fn::GetAtt"]?.[0]).toMatch(
      /^MetricApiFnServiceRole/,
    );
  });

  it("points sources and ontology at no guardrail parameter", () => {
    for (const stack of ["coa-dev-sources", "coa-dev-ontology"]) {
      const text = JSON.stringify(synth.stacks[stack]);
      expect(text).not.toMatch(
        /\/bedrock\/(retrieval-)?guardrail-(id|version)/,
      );
      expect(text).not.toContain("bedrock:ApplyGuardrail");
    }
  });
});

describe("an external graph-source context", () => {
  let synth: Synth;

  beforeAll(() => {
    synth = synthOnce(GRAPH_CONTEXT);
  }, 600_000);

  it("no longer points the metric API at one graph namespace, even with graph_namespace in the context", () => {
    const metric = synth.stacks["coa-dev-metric-service"];
    const api = Object.values(metric).find(
      (r) =>
        r.Type === "AWS::Lambda::Function" &&
        r.Properties?.FunctionName === "coa-dev-metric-api",
    );
    const vars = api?.Properties?.Environment?.Variables ?? {};
    expect(GRAPH_CONTEXT.graph_namespace).toBeTruthy();
    expect(vars).not.toHaveProperty("COA_GRAPH_NAMESPACE");
    expect(vars).not.toHaveProperty("COA_GRAPH_CATALOG_DIR");
    expect(vars.COA_GRAPH_NEPTUNE_ENDPOINT).toBe(
      `https://${GRAPH_CONTEXT.metric_api_graph_neptune_endpoint}:8182`,
    );
  });
});

/** The stack names each stack in the assembly waits for (manifest.json). */
function dependencies(out: string): Record<string, string[]> {
  const manifest = JSON.parse(
    fs.readFileSync(path.join(out, "manifest.json"), "utf8"),
  );
  return Object.fromEntries(
    Object.entries(manifest.artifacts as Record<string, any>)
      .filter(([, a]) => a.type === "aws:cloudformation:stack")
      .map(([name, a]) => [
        name,
        (a.dependencies ?? []).filter((d: string) => !d.endsWith(".assets")),
      ]),
  );
}

/** Every stack `from` waits for, directly or through others. */
function reaches(deps: Record<string, string[]>, from: string): Set<string> {
  const seen = new Set<string>();
  const walk = (name: string) =>
    (deps[name] ?? []).forEach((d) => {
      if (!seen.has(d)) {
        seen.add(d);
        walk(d);
      }
    });
  walk(from);
  return seen;
}

describe("the product app uses an external graph source", () => {
  let synth: Synth;
  beforeAll(() => {
    synth = synthOnce(GRAPH_CONTEXT);
  }, 600_000);
  it("adds no demo graph stack or example Neptune resources", () => {
    expect(Object.keys(synth.stacks)).not.toContain("coa-dev-demo-graph");
    expect(JSON.stringify(synth.stacks)).not.toContain("DemoGraphCluster");
  });
  it("keeps the configured graph route and the platform endpoint", () => {
    const vars =
      Object.values(synth.stacks["coa-dev-metric-service"]).find(
        (r) =>
          r.Type === "AWS::Lambda::Function" &&
          r.Properties?.FunctionName === "coa-dev-metric-api",
      )?.Properties?.Environment?.Variables ?? {};
    expect(vars.COA_GRAPH_NEPTUNE_ENDPOINT).toBe(
      `https://${GRAPH_CONTEXT.metric_api_graph_neptune_endpoint}:8182`,
    );
    expect(JSON.stringify(vars.NEPTUNE_ENDPOINT)).toContain(
      "coa-dev-storage:ExportsOutputFnGetAttNeptuneCluster",
    );
  });
  it("has no product dependency on the example stack", () => {
    const deps = dependencies(synth.out);
    expect(reaches(deps, "coa-dev-metric-service")).not.toContain(
      "coa-dev-demo-graph",
    );
    expect(deps).not.toHaveProperty("coa-dev-demo-graph");
  });
  it("deploys serve and API before web, and API before metric-service", () => {
    const deps = dependencies(synth.out);
    expect(deps["coa-dev-web"]).toEqual(
      expect.arrayContaining(["coa-dev-serve", "coa-dev-api"]),
    );
    expect(deps["coa-dev-metric-service"]).toContain("coa-dev-api");
  });
});

describe("without the external graph-source endpoint", () => {
  it("has no graph route", () => {
    const synth = synthOnce(SERVE_OFF);
    expect(
      JSON.stringify(synth.stacks["coa-dev-metric-service"]),
    ).not.toContain("COA_GRAPH_NAMESPACE");
  }, 600_000);
});

/**
 * `-c serve=true` deploys serve, data-layer and vkg without
 * mcp, keeps the metric API role as the Athena query consumer, and opens Bedrock on
 * the serve runtime role alone (its query model and 8 AgentCore actions).
 */
describe.each([
  ["the app synth with the all-on test context (serve on)", {}],
  [
    "the app synth with an external graph-source endpoint (serve on)",
    GRAPH_CONTEXT,
  ],
])("%s", (_, extra: Record<string, string>) => {
  let synth: Synth;

  beforeAll(() => {
    synth = synthOnce(extra);
  }, 600_000);

  const isServeRuntimeRole = (stack: string, id: string) =>
    stack === "coa-dev-serve" && id.includes("AgentCoreRuntimeExecutionRole");

  it("adds the serve, data-layer and vkg stacks, and still no mcp or guardrail stack", () => {
    const names = Object.keys(synth.stacks);
    for (const added of SERVE_STACKS) {
      expect(names).toContain(`coa-dev-${added}`);
    }
    for (const omitted of NEVER) {
      expect(names).not.toContain(`coa-dev-${omitted}`);
    }
  });

  it("keeps the metric API role as the only query consumer the sources pipeline grants", () => {
    const params = Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.values(resources)
        .filter(
          (r) =>
            r.Type === "AWS::SSM::Parameter" &&
            r.Properties?.Name === "/coa/dev/serve/runtime-role-arn",
        )
        .map((r) => [stack, r.Properties?.Value?.["Fn::GetAtt"]?.[0]]),
    );
    expect(params).toHaveLength(1);
    expect(params[0][0]).toBe("coa-dev-metric-service");
    expect(params[0][1]).toMatch(/^MetricApiFnServiceRole/);
  });

  it("creates only the serve stack's AgentCore runtime and memory as Bedrock resources", () => {
    const bedrock = Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.values(resources)
        .filter((r) => r.Type.startsWith("AWS::Bedrock"))
        .map((r) => `${stack} ${r.Type}`),
    );
    expect(bedrock.sort()).toEqual([
      "coa-dev-serve AWS::BedrockAgentCore::Memory",
      "coa-dev-serve AWS::BedrockAgentCore::Runtime",
    ]);
  });

  it("points sources and ontology at no guardrail parameter", () => {
    for (const stack of ["coa-dev-sources", "coa-dev-ontology"]) {
      const text = JSON.stringify(synth.stacks[stack]);
      expect(text).not.toMatch(
        /\/bedrock\/(retrieval-)?guardrail-(id|version)/,
      );
      expect(text).not.toContain("bedrock:ApplyGuardrail");
    }
  });

  // Models, embeddings and memory are confined to the model-access role; the 3 workload-token
  // actions on the serve runtime role only; every other role exactly the two Bedrock deny statements.
  it("opens models and memory only on the model-access role and workload tokens only on the serve runtime role", () => {
    const roles = Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.entries(resources)
        .filter(([, r]) => r.Type === "AWS::IAM::Role")
        .map(([id, r]) => ({
          stack,
          id,
          name: r.Properties?.RoleName,
          statements: roleStatements(resources, id),
        })),
    );
    const isBedrockRole = (r: { stack: string; name?: unknown }) =>
      r.stack === "coa-dev-serve" && r.name === "coa-dev-serve-bedrock";
    expect(roles.filter(isBedrockRole)).toHaveLength(1);
    expect(roles.filter((r) => isServeRuntimeRole(r.stack, r.id))).toHaveLength(
      1,
    );
    const wrong = roles.flatMap((role) => {
      const [open, closed] = isBedrockRole(role)
        ? [
            [...OPEN, ...SERVE_MODEL_OPEN, ...SERVE_MEMORY_OPEN],
            [...CLOSED, ...SERVE_CLOSED, ...SERVE_TOKEN_OPEN],
          ]
        : isServeRuntimeRole(role.stack, role.id)
          ? [
              [...OPEN, ...SERVE_TOKEN_OPEN],
              [
                ...CLOSED,
                ...SERVE_CLOSED,
                ...SERVE_MODEL_OPEN,
                ...SERVE_MEMORY_OPEN,
              ],
            ]
          : [OPEN, [...CLOSED, ...SERVE_OPEN]];
      return [
        ...open
          .filter(([a, r]) => denied(role.statements, a, r))
          .map(([a, r]) => `${role.stack}/${role.id} denies ${a} ${r}`),
        ...closed
          .filter(([a, r]) => !denied(role.statements, a, r))
          .map(([a, r]) => `${role.stack}/${role.id} allows ${a} ${r}`),
      ];
    });
    expect(wrong).toEqual([]);
  });
});

/**
 * An explicitly named SSM parameter can be created by only one stack at a time, and a stack the app stops
 * synthesizing is not deleted. So no flag combination may declare a name in two stacks, and the query consumer
 * role parameter stays with the owner main gives it in each combination: upgrading an environment from main,
 * or rolling it back, then never moves the parameter between stacks.
 */
describe("explicitly named SSM parameters across the playground and serve flags", () => {
  const COMBINATIONS: Record<string, Record<string, string>> = {
    "playground=true": { playground: "true" },
    "playground=false serve=true": {},
    "playground=false serve=false": SERVE_OFF,
  };
  it.each(Object.keys(COMBINATIONS))(
    "deploys identity producers before their consumers (%s)",
    (name) => {
      const { out } = synthOnce(COMBINATIONS[name]);
      const manifest = JSON.parse(
        fs.readFileSync(path.join(out, "manifest.json"), "utf8"),
      );
      const stacks = manifest.artifacts;
      const producers = [
        "coa-dev-api",
        ...(name === "playground=true" ? ["coa-dev-mcp"] : []),
      ];
      const consumers = [
        "coa-dev-metric-service",
        ...(name.endsWith("serve=false") ? [] : ["coa-dev-data-layer"]),
      ];
      for (const consumer of consumers) {
        expect(stacks[consumer].dependencies).toEqual(
          expect.arrayContaining(producers),
        );
      }
      expect(stacks["coa-dev-api"].dependencies).not.toContain(
        "coa-dev-metric-service",
      );
      expect(stacks["coa-dev-api"].dependencies).not.toContain(
        "coa-dev-data-layer",
      );
    },
  );

  const MAINS_OWNER: Record<string, string> = {
    "playground=true": "coa-dev-serve/AgentRuntimeRoleArnParamA23EC350",
    "playground=false serve=true":
      "coa-dev-metric-service/SsmQueryConsumerRoleArnB26F59FD",
    "playground=false serve=false":
      "coa-dev-metric-service/SsmQueryConsumerRoleArnB26F59FD",
  };

  const declarations = (synth: Synth): [string, string][] =>
    Object.entries(synth.stacks).flatMap(([stack, resources]) =>
      Object.entries(resources)
        .filter(
          ([, r]) => r.Type === "AWS::SSM::Parameter" && r.Properties?.Name,
        )
        .map(([id, r]): [string, string] => [
          JSON.stringify(r.Properties?.Name),
          `${stack}/${id}`,
        ]),
    );

  it.each(Object.keys(COMBINATIONS))(
    "declares each name in one stack only (%s)",
    (name) => {
      const byName = new Map<string, string[]>();
      for (const [param, owner] of declarations(
        synthOnce(COMBINATIONS[name]),
      )) {
        byName.set(param, [...(byName.get(param) ?? []), owner]);
      }
      const twice = [...byName].filter(([, owners]) => owners.length > 1);
      expect(twice).toEqual([]);
    },
    900_000,
  );

  it.each(Object.keys(COMBINATIONS))(
    "keeps the query consumer role parameter with main's owner (%s)",
    (name) => {
      const owners = declarations(synthOnce(COMBINATIONS[name]))
        .filter(([param]) => param === '"/coa/dev/serve/runtime-role-arn"')
        .map(([, owner]) => owner);
      expect(owners).toEqual([MAINS_OWNER[name]]);
    },
    900_000,
  );
});

describe("the standalone demo graph and the product context", () => {
  it("ignores an unused demo graph context key without provisioning the example", () => {
    // Auth seeds and the API redeploy command record time at each synth.
    const withoutSynthTimes = (resources: Synth["stacks"]) =>
      JSON.stringify(resources, (_key, value: unknown) =>
        typeof value === "string"
          ? value
              .replace(
                /("(?:createdAt|updatedAt|grantedAt)":\{"S":")\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z("})/g,
                "$1<synth-time>$2",
              )
              .replace(/("id":"api-redeploy-)\d+(")/g, "$1<synth-time>$2")
          : value,
      );
    const { stacks } = synthOnce({ demo_graph_location: "own" });
    expect(withoutSynthTimes(stacks)).toEqual(
      withoutSynthTimes(synthOnce({}).stacks),
    );
    expect(Object.keys(stacks)).not.toContain("coa-dev-demo-graph");
  }, 900_000);
  it("keeps examples out of the product's default context", () => {
    const context = JSON.parse(
      fs.readFileSync(path.join(INFRA, "contexts/example.json"), "utf8"),
    );
    expect(context).not.toHaveProperty("demo_graph_location");
    expect(context).not.toHaveProperty("metric_api_graph_neptune_endpoint");
    expect(context).not.toHaveProperty("graph_source_neptune_clusters");
  });
});

describe("a retired context key", () => {
  // bin/app.ts checks the context before it builds any stack, so this fails in seconds.
  it.each([
    "graph_sources",
    "evaluate_api",
    "metric_interchange",
    "serve_evaluate_api_url",
    "serve_metric_transport",
  ])(
    "fails the app synth with %s set, naming the key",
    (key) => {
      let stderr = "";
      try {
        synthesize({ [key]: "off" });
      } catch (error) {
        stderr = String((error as { stderr?: Buffer }).stderr ?? error);
      }
      expect(stderr).toMatch(new RegExp(`${key} was removed`));
    },
    120_000,
  );
});
