// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Annotations, Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";
import { SourcesStack } from "../../lib/stacks/services/sources-stack";
import { expectAossGrantsCoveredByDataPolicies } from "../utils/aoss-access-assertions";
import { expectEveryTaskCanPullGuardDutyAgent } from "../utils/guardduty-agent-assertions";
import { expectNoVendoredPipSbom } from "../utils/pip-sbom-assertions";
import { DEFAULT_VISION_MODEL_ID } from "../../lib/constants";

// Mock bundlePython to avoid fingerprinting the entire repo root during tests.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-east-1" };

// Provide fake ECR context so CDK uses fromEcr() instead of fromImageAsset()
// (which would trigger a real Docker build and hang the test).
// Mirrors the approach used in unstructured-stack.test.ts.
const TEST_CONTEXT = {
  ecr_repository_arn: "arn:aws:ecr:us-east-1:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  sources_db_enrichment_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:db-enrichment-test",
  sources_preprocessing_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:preprocessing-test",
  sources_kg_build_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:kg-build-test",
  "aws:cdk:bundling-stacks": [],
};

function synthSources(extraContext: Record<string, unknown> = {}): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
  const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  const storage = new StorageStack(app, "TestStorage", {
    network,
    env: TEST_ENV,
  });
  return Template.fromStack(
    new SourcesStack(app, "TestSources", {
      network,
      storage,
      allowedOrigin: "https://test.example.com",
      env: TEST_ENV,
    }),
  );
}

describe("SourcesStack", () => {
  let template: Template;

  beforeAll(() => {
    template = synthSources();
  });

  it("lets every task execution role pull the GuardDuty Fargate agent", () => {
    expectEveryTaskCanPullGuardDutyAgent(template, 3, TEST_ENV.region);
  });

  it("names every aoss:APIAccessAll role in an AOSS data-access policy", () => {
    expectAossGrantsCoveredByDataPolicies(template);
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-sources-api"]);
  });

  describe("DynamoDB Tables", () => {
    it("creates sources-table with PK and SK string keys", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        KeySchema: Match.arrayWith([
          { AttributeName: "PK", KeyType: "HASH" },
          { AttributeName: "SK", KeyType: "RANGE" },
        ]),
        BillingMode: "PAY_PER_REQUEST",
      });
    });

    it("sources-table has ByNamespace GSI on namespaceId + createdAt", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "ByNamespace",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "createdAt", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });

    it("sources-table has BySourceType GSI on namespaceId + sourceTypeCreatedAt", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "BySourceType",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "sourceTypeCreatedAt", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });

    it("sources-table has ByName GSI on namespaceId + name for O(1) uniqueness checks", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "ByName",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "name", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });
  });

  describe("Sources API Lambda", () => {
    it("creates a Python 3.12 ARM64 Lambda function", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 30,
        MemorySize: 256,
      });
    });

    it("Lambda has SOURCES_TABLE environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has SOURCE_SCAN_JOBS_TABLE environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            SOURCE_SCAN_JOBS_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has ALLOWED_ORIGIN environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            ALLOWED_ORIGIN: "https://test.example.com",
          }),
        },
      });
    });

    it("Lambda has REVIEW_QUEUE_URL environment variable for bulk approve/reject dispatch", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            REVIEW_QUEUE_URL: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has RESOURCE_PREFIX so derived Athena catalog names match the deployment", () => {
      // `_build_catalog_name` falls back to a hard-coded `coa-dev-` when this is
      // unset, which would collapse every environment onto one catalog prefix.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            RESOURCE_PREFIX: "coa-dev-",
          }),
        },
      });
    });

    it("grants the sources-api role prefix-scoped Athena data-catalog create/delete/get", () => {
      // Custom-connector sources register a LAMBDA-type Athena data catalog at
      // source-create and delete it at teardown. GetDataCatalog backs the
      // get-then-create idempotency check — CreateDataCatalog declares no
      // AlreadyExistsException, so a duplicate name is an opaque 400.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      expect(
        statements.find((s: any) => s.Sid === "AthenaDataCatalogLifecycle"),
      ).toEqual({
        Sid: "AthenaDataCatalogLifecycle",
        Effect: "Allow",
        Action: [
          "athena:CreateDataCatalog",
          "athena:DeleteDataCatalog",
          "athena:GetDataCatalog",
        ],
        // Prefix-scoped, matching `_build_catalog_name`'s `{prefix}ds_{hash}`.
        Resource:
          "arn:aws:athena:us-east-1:123456789012:datacatalog/coadevds_*",
      });
    });

    it("grants the sources-api role in-account DescribeSecret for the namespace-binding check, and NOT GetSecretValue", () => {
      // At source registration the API verifies a JDBC credential secret carries
      // a `{prefix}:namespace` tag LISTING the registering namespace. That check
      // reads TAGS only (DescribeSecret) — it must never be able to read secret
      // VALUES on this role, and must be scoped to this account (cross-account
      // secrets are gated by their own resource policy, not by this grant).
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      expect(
        statements.find(
          (s: any) => s.Sid === "DescribeSecretForNamespaceBinding",
        ),
      ).toEqual({
        Sid: "DescribeSecretForNamespaceBinding",
        Effect: "Allow",
        Action: "secretsmanager:DescribeSecret",
        Resource: "arn:aws:secretsmanager:*:123456789012:secret:*",
      });

      // Least privilege: the registration path reads tags, never values.
      const grantsGetSecretValue = statements.some((s: any) => {
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        return actions.includes("secretsmanager:GetSecretValue");
      });
      expect(grantsGetSecretValue).toBe(false);
    });

    it("grants the sources-api role Glue GetTags AND GetDatabase for the namespace-ownership check", () => {
      // Source-create refuses a Glue database whose owner has not tagged it for
      // the caller's namespace. The check fails closed, so without this grant every
      // native Glue source create would 403.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      const stmt = statements.find(
        (s: any) => s.Sid === "GlueOwnershipTagRead",
      );
      expect(stmt).toBeDefined();
      // GetDatabase is REQUIRED, not incidental: Glue authorizes GetTags on a
      // database ARN against glue:GetDatabase on the catalog, so GetTags alone
      // yields AccessDenied and the fail-closed check then refuses every
      // legitimate Glue source. An earlier revision asserted `["glue:GetTags"]`
      // exactly and shipped that 403 to a live account — this assertion exists to
      // stop the narrower policy coming back.
      expect(stmt.Action).toEqual(["glue:GetTags", "glue:GetDatabase"]);
      // Still metadata only: no GetTable(s), no Lake Formation, no data path.
      expect(stmt.Action).not.toContain("glue:GetTables");
    });
  });

  describe("credential-secret namespace binding (secret-read conditions)", () => {
    /** Every IAM policy statement in the stack, flattened. */
    function allStatements(): any[] {
      return Object.values(template.findResources("AWS::IAM::Policy")).flatMap(
        (p: any) => p.Properties.PolicyDocument.Statement,
      );
    }
    const bySid = (sid: string) =>
      allStatements().find((s: any) => s.Sid === sid);

    it("grants nested-catalog Glue access to the discovery and enrichment roles", () => {
      interface PolicyStmt {
        Sid?: string;
        Action: string | string[];
        Resource: string | string[];
      }
      const toArr = (x: string | string[]): string[] =>
        Array.isArray(x) ? x : [x];
      const glue = (suffix: string) =>
        `arn:aws:glue:us-east-1:123456789012:${suffix}`;

      // Both roles' Glue metadata-read statements, targeted by Sid rather than by
      // filtering on catalog/* (which would pass even if one role lost the grant,
      // as long as some other role kept it).
      const discovery: PolicyStmt = bySid("GlueCatalogAccess");
      const enrichment: PolicyStmt = bySid("EnrichmentGlueCatalogAccess");

      // Federated catalogs (catalogId "account:catalogName") authorize
      // GetDatabase/GetTables against the nested-catalog resource itself, so the
      // root `:catalog` alone yields AccessDenied on `catalog/<name>`. Both roles
      // need GetCatalog(s) AND the full resource set (a refactor dropping any one
      // resource must fail here, not just a missing catalog/*).
      for (const stmt of [discovery, enrichment]) {
        const actions = toArr(stmt.Action);
        const resources = toArr(stmt.Resource);
        expect(actions).toEqual(
          expect.arrayContaining(["glue:GetCatalog", "glue:GetCatalogs"]),
        );
        expect(resources).toEqual(
          expect.arrayContaining([
            glue("catalog"),
            glue("catalog/*"),
            glue("database/*"),
            glue("table/*/*"),
            glue("connection/*"),
          ]),
        );
      }
    });

    // Discovery role: an in-account customer secret must carry a
    // `{prefix}:namespace` tag (Null:false = key must be present), so a bypassed write path can't
    // read an arbitrary untagged account secret. Still ANDs the account guard.
    it("conditions the discovery role's in-account secret read on the namespace tag", () => {
      const s = bySid("SecretsManagerCustomerProvided");
      expect(s.Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });

    // Federated-catalog role: in-account read is tag-gated; cross-account read
    // is split into its own statement (customer secret, gated by the customer's
    // resource policy, no tag we control).
    it("splits the federated-catalog secret read into tag-gated in-account and unconditioned cross-account", () => {
      expect(bySid("ReadCredentialSecretInAccount").Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
      // The cross-account statement also requires aws:ResourceAccount to be
      // PRESENT. A negated condition is satisfied when its key is absent, so
      // StringNotEquals on its own would leave this statement unconditioned in
      // any request context that does not populate the key.
      expect(bySid("ReadCredentialSecretCrossAccount").Condition).toEqual({
        StringNotEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "aws:ResourceAccount": "false" },
      });
    });

    // The provisioner's PutResourcePolicy write primitive is scoped to
    // onboarded (tagged) in-account secrets, not every account secret.
    it("scopes the federation provisioner's resource-policy write to tagged in-account secrets", () => {
      const s = bySid("SecretResourcePolicyForConsumer");
      expect(s.Action).toEqual([
        "secretsmanager:GetResourcePolicy",
        "secretsmanager:PutResourcePolicy",
      ]);
      expect(s.Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });

    /** IAM statements attached to the role of the Lambda whose name ends `suffix`. */
    function statementsForFunction(suffix: string): any[] {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f: any) =>
        String(f.Properties?.FunctionName ?? "").endsWith(suffix),
      );
      expect(fn).toBeDefined();
      const roleId = (fn as any).Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);
    }

    // IAM statements are additive: an unconditioned statement covering
    // `{prefix}datasource-*` would exempt the platform's own credential secrets
    // from the tag requirement above.
    it("leaves the discovery role no untagged in-account read path", () => {
      const reads = statementsForFunction("sources-db-connector").filter(
        (s: any) => {
          const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
          return actions.includes("secretsmanager:GetSecretValue");
        },
      );
      expect(reads).toHaveLength(1);
      expect(reads[0].Sid).toBe("SecretsManagerCustomerProvided");
      expect(
        allStatements().some((s: any) => s.Sid === "SecretsManagerCoaManaged"),
      ).toBe(false);
    });

    // Both scan-pipeline handlers re-verify the binding against the STORED row
    // before reading the secret, which needs DescribeSecret (tags), never
    // GetSecretValue.
    it.each([["sources-db-connector"], ["sources-federation-provisioner"]])(
      "grants %s in-account DescribeSecret for the scan-time re-check",
      (suffix: string) => {
        expect(
          statementsForFunction(suffix).find(
            (s: any) => s.Sid === "DescribeSecretForNamespaceBinding",
          ),
        ).toEqual({
          Sid: "DescribeSecretForNamespaceBinding",
          Effect: "Allow",
          Action: "secretsmanager:DescribeSecret",
          Resource: "arn:aws:secretsmanager:*:123456789012:secret:*",
        });
      },
    );

    // The discovery Lambda derives the tag key at runtime, so it needs the same
    // BARE prefix the IAM conditions were written against. Without it the key
    // falls back to the brand default and a non-`coa` deployment's re-check would
    // read a tag nobody writes.
    it("gives the discovery Lambda the RESOURCE_TAG_PREFIX its re-check derives the key from", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({ RESOURCE_TAG_PREFIX: "coa" }),
        },
      });
    });

    // The enrichment task reaches source credentials through the same JDBC
    // connector code, so its read carries the same tag requirement. Its grant was
    // the other untagged in-account read path.
    it("conditions the enrichment task role's credential-secret read on the namespace tag", () => {
      const s = bySid("ReadNamespaceBoundCredentialSecret");
      expect(s.Action).toBe("secretsmanager:GetSecretValue");
      expect(s.Condition).toEqual({
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });
  });

  // The tag KEY carries the deployment prefix, so two deployments co-located in
  // one AWS account bind independently — a secret onboarded to `scl` is not
  // readable by a `coa` deployment. The assertions above run under the default
  // prefix (`coa`), where a hardcoded key is indistinguishable from a derived
  // one; this block synthesizes under a different prefix so a regression to a
  // literal `coa:namespace` fails here.
  describe("credential-secret namespace binding (prefix-derived tag key)", () => {
    let scl: Template;

    beforeAll(() => {
      const app = new cdk.App({
        context: { ...TEST_CONTEXT, resource_prefix: "scl", env: "dev" },
      });
      const network = new NetworkStack(app, "SclNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "SclStorage", {
        network,
        env: TEST_ENV,
      });
      scl = Template.fromStack(
        new SourcesStack(app, "SclSources", {
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
        }),
      );
    });

    const sclBySid = (sid: string) =>
      Object.values(scl.findResources("AWS::IAM::Policy"))
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
        .find((st: any) => st.Sid === sid);

    it.each([
      "SecretsManagerCustomerProvided",
      "ReadCredentialSecretInAccount",
      "SecretResourcePolicyForConsumer",
    ])("keys %s's tag condition on the deployment prefix", (sid) => {
      expect(sclBySid(sid).Condition.Null).toEqual({
        "secretsmanager:ResourceTag/scl:namespace": "false",
      });
    });

    // The runtime derives the same key from RESOURCE_TAG_PREFIX. If this var is
    // missing or carries the `{prefix}-{env}-` form, registration writes/checks a
    // key the IAM conditions above cannot match and every JDBC source breaks.
    it.each(["sources-api", "sources-federation-provisioner"])(
      "passes the BARE prefix to %s as RESOURCE_TAG_PREFIX",
      (fnSuffix) => {
        const fn = Object.values(
          scl.findResources("AWS::Lambda::Function"),
        ).find((f: any) =>
          String(f.Properties?.FunctionName ?? "").endsWith(fnSuffix),
        );
        expect(fn).toBeDefined();
        expect(
          (fn as any).Properties.Environment.Variables.RESOURCE_TAG_PREFIX,
        ).toBe("scl");
      },
    );

    it("grants the sources-api role s3:ListBucket on the sources bucket", () => {
      // S3 returns NoSuchKey for a missing key only to a caller that also holds
      // ListBucket; otherwise GetObject on an absent key answers AccessDenied.
      // A re-scan that finds no drift writes no backup blob yet still leaves the
      // source in RESCAN_REVIEW, so the tables API reads a key that is legitimately
      // absent. Without this grant the read helper's absent-key branch cannot fire
      // and every no-drift re-scan 500s the tables page. Unit tests mock S3 and
      // cannot catch a missing grant — only this template assertion does.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      // Bucket-level resource, not a /*/rescan-backup/* prefix: the 403-vs-404
      // choice on GetObject is not governed by an s3:prefix condition, so a
      // narrower grant would leave the 500 in place.
      const listStatements = statements.filter((s: any) =>
        [s.Action].flat().includes("s3:ListBucket"),
      );
      expect(listStatements.length).toBeGreaterThan(0);
    });
  });

  describe("Discovery role — custom Athena federation connectors", () => {
    /** IAM statements attached to the db-connector (discovery) Lambda's role. */
    function discoveryStatements(): any[] {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f: any) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );
      expect(fn).toBeDefined();
      const roleId = (fn as any).Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);
    }

    // Discovery runs SHOW/DESCRIBE against the Lambda-backed catalog, and Athena
    // resolves catalog name → connector ARN via GetDataCatalog. The existing
    // AthenaEnumSampling statement is workgroup-scoped only, so without this the
    // very first SHOW DATABASES fails AccessDenied.
    it("grants prefix-scoped athena:GetDataCatalog", () => {
      expect(
        discoveryStatements().find(
          (s: any) => s.Sid === "CustomConnectorCatalogRead",
        ),
      ).toEqual({
        Sid: "CustomConnectorCatalogRead",
        Effect: "Allow",
        Action: "athena:GetDataCatalog",
        Resource:
          "arn:aws:athena:us-east-1:123456789012:datacatalog/coadevds_*",
      });
    });

    // The discovery role reads Glue across the whole account (`database/*`,
    // `table/*/*`), which would otherwise allow cross-namespace access.
    // The tag is the authorization that read is now checked against, so it has to
    // be readable on the same resources.
    it("grants the discovery role Glue GetTags alongside its account-wide reads", () => {
      const stmt = discoveryStatements().find(
        (s: any) => s.Sid === "GlueCatalogAccess",
      );
      expect(stmt.Action).toContain("glue:GetTags");
      expect(stmt.Resource).toEqual(
        expect.arrayContaining([
          "arn:aws:glue:us-east-1:123456789012:database/*",
        ]),
      );
    });

    // The check recognises this deployment's own federated catalogs by the
    // `{sanitizedPrefix}ds_` shape derived from RESOURCE_PREFIX. Unset, the runtime
    // default (`coa-dev-`) disagrees with `fedResourcePrefix` and our own catalogs
    // read as third-party databases.
    it("gives the discovery Lambda RESOURCE_PREFIX for the ownership check", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({ RESOURCE_PREFIX: "coa-dev-" }),
        },
      });
    });

    // RESOURCE_TAG_PREFIX is the BARE prefix, deliberately not `prefixed("")`. The
    // `{prefix}:namespace` tag key is applied by a data owner and must not carry the
    // environment: `coa-prod:namespace` would make a database tagged in dev
    // invisible to prod. It cannot be inferred at runtime either — stripping
    // `-{env}` needs a value that is not on these Lambdas — so CDK passes it.
    it.each(["sources-db-connector$", "sources-api$"])(
      "gives %s the bare RESOURCE_TAG_PREFIX, without the environment suffix",
      (fnName) => {
        template.hasResourceProperties("AWS::Lambda::Function", {
          FunctionName: Match.stringLikeRegexp(fnName),
          Environment: {
            Variables: Match.objectLike({ RESOURCE_TAG_PREFIX: "coa" }),
          },
        });
      },
    );

    // Two controls covering different things. `aws:CalledVia` keeps this from being an
    // invoke primitive usable directly from discovery code; the resource TAG scopes
    // WHICH functions, since the account must stay a wildcard (the connector lives in
    // the customer's) and Athena exposes no condition key naming the catalog a
    // forward-access-session invoke serves. The account is still not excluded — a
    // connector may be deployed alongside this stack — so the same-account escalation
    // is closed by the Deny below.
    it("grants connector invoke only when Athena is the caller, and only for tagged functions", () => {
      expect(
        discoveryStatements().find(
          (s: any) => s.Sid === "AthenaFederationConnectorInvoke",
        ),
      ).toEqual({
        Sid: "AthenaFederationConnectorInvoke",
        Effect: "Allow",
        Action: "lambda:InvokeFunction",
        Resource: "arn:aws:lambda:us-east-1:*:function:*",
        Condition: {
          "ForAnyValue:StringEquals": {
            "aws:CalledVia": "athena.amazonaws.com",
          },
          StringEquals: { "aws:ResourceTag/coa:connector": "true" },
        },
      });
    });

    // Without this, an Athena UDF — which needs only StartQueryExecution,
    // granted above, plus InvokeFunction — reaches every Lambda in OUR account,
    // including the Lake-Formation-admin federation provisioner.
    //
    // Account-wide and region-wide, not scoped to our name prefix: the prefix
    // form made a naming convention load-bearing for security and silently
    // refused any connector deployed into this account under the prefix, which
    // is what scripts/deploy-example-connector.sh does. Breadth is the safe
    // direction for a Deny.
    it("denies Athena-mediated invoke of every untagged function in this account", () => {
      expect(
        discoveryStatements().find(
          (s: any) => s.Sid === "DenyAthenaInvokeOfUntaggedFunctions",
        ),
      ).toEqual({
        Sid: "DenyAthenaInvokeOfUntaggedFunctions",
        Effect: "Deny",
        Action: "lambda:InvokeFunction",
        Resource: "arn:aws:lambda:*:123456789012:function:*",
        Condition: {
          "ForAnyValue:StringEquals": {
            "aws:CalledVia": "athena.amazonaws.com",
          },
          StringNotEquals: { "aws:ResourceTag/coa:connector": "true" },
        },
      });
    });

    // StringNotEquals matches an ABSENT key, which is what makes the exemption
    // fail closed. Discovery is the role that runs DESCRIBE, so losing this
    // exemption presents as a source that scans with no keys rather than as a
    // permissions error.
    it("exempts the connector tag by its absence, not by an equality match", () => {
      const condition = discoveryStatements().find(
        (s: any) => s.Sid === "DenyAthenaInvokeOfUntaggedFunctions",
      ).Condition;
      expect(condition.StringNotEquals).toEqual({
        "aws:ResourceTag/coa:connector": "true",
      });
      expect(condition.StringEquals).toBeUndefined();
    });

    // The connector-binding re-check at scan time reads the connector Lambda's
    // `<prefix>:namespace` tag. Account stays a wildcard (the connector is in the
    // customer's account) and region is pinned, exactly like the invoke grant;
    // ListTags is read-only, so it carries no `aws:CalledVia` condition.
    it("grants the discovery role lambda:ListTags for the connector-binding re-check", () => {
      expect(
        discoveryStatements().find(
          (s: any) => s.Sid === "CustomConnectorBindingTagRead",
        ),
      ).toEqual({
        Sid: "CustomConnectorBindingTagRead",
        Effect: "Allow",
        Action: "lambda:ListTags",
        Resource: "arn:aws:lambda:us-east-1:*:function:*",
      });
    });

    // Spill is a record-path mechanism; discovery's entire Athena surface
    // (SHOW/DESCRIBE) is metadata-handler traffic that never spills. Granting it
    // here would widen a second role for no functional gain.
    it("does not grant the discovery role the cross-account spill read", () => {
      const sids = discoveryStatements().map((s: any) => s.Sid);
      expect(sids).not.toContain("AthenaFederationSpillRead");
      expect(sids).not.toContain("AthenaFederationSpillDecryptViaS3");
    });
  });

  describe("Federation Provisioner (dedicated Lambda)", () => {
    it("creates a dedicated JDBC federation provisioner Lambda in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-federation-provisioner$",
        ),
        Handler: "coa_sources.database.pipeline.federation_handler.handler",
        VpcConfig: Match.objectLike({ SubnetIds: Match.anyValue() }),
        Environment: {
          Variables: Match.objectLike({
            FEDERATED_CATALOG_ROLE_ARN: Match.anyValue(),
            ATHENA_SPILL_BUCKET: Match.anyValue(),
          }),
        },
      });
    });

    it("publishes the federation provisioner role ARN for central LF-admin registration", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: Match.stringLikeRegexp(
          ".*Lake Formation data-lake admin.*",
        ),
      });
    });

    it("passes the consumer query role SSM param to the federation provisioner", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-federation-provisioner$",
        ),
        Environment: {
          Variables: Match.objectLike({
            // The env segment is part of the path: the runtime read, the policy naming
            // the parameter ARN and the deploy-time reference all have to resolve the
            // same parameter, and only this environment's.
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              ".*/dev/serve/runtime-role-arn$",
            ),
          }),
        },
      });
    });

    it("grants the federation provisioner Glue read on federated databases/tables (for GrantPermissions)", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "GlueFederatedCatalogRead",
              Action: [
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetTable",
                "glue:GetTables",
              ],
              Resource: Match.arrayWith([
                Match.stringLikeRegexp(".*:database/.*"),
                Match.stringLikeRegexp(".*:table/.*"),
              ]),
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner Glue read on ALL native databases (for native LF grant)", () => {
      // Required so lakeformation:GrantPermissions can validate the grantor has
      // access to the target native Glue database (GLUE_DATABASE sources, strict-LF accounts).
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "GlueNativeDatabaseRead",
              Action: [
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetTable",
                "glue:GetTables",
                // Namespace-ownership tag, re-checked before this LF-admin role
                // grants the shared serve role SELECT on a native database.
                "glue:GetTags",
              ],
              // Wildcard suffixes cover ALL native databases, not just scldevds_* federated ones.
              Resource: Match.arrayWith([
                Match.stringLikeRegexp(":catalog$"),
                Match.stringLikeRegexp(":database/\\*$"),
                Match.stringLikeRegexp(":table/\\*/\\*$"),
              ]),
            }),
          ]),
        },
      });
    });

    // The federation step re-checks the connector binding before marking a
    // CUSTOM_CONNECTOR source queryable, so this role reads the connector
    // Lambda's `<prefix>:namespace` tag like discovery and the sources API do.
    it("grants the federation provisioner lambda:ListTags for the connector-binding re-check", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "CustomConnectorBindingTagRead",
              Action: "lambda:ListTags",
              Resource: "arn:aws:lambda:us-east-1:*:function:*",
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner lakeformation:GrantPermissions", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "LakeFormationFederation",
              Action: Match.arrayWith(["lakeformation:GrantPermissions"]),
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner lakeformation:RevokePermissions", () => {
      // The native LF grant on a GLUE_DATABASE source is keyed on (serve runtime
      // role, database), not on the source, so deleting the last source that
      // justified it revokes it, through this data-lake-admin role.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "LakeFormationFederation",
              Action: Match.arrayWith(["lakeformation:RevokePermissions"]),
            }),
          ]),
        },
      });
    });

    it("passes the consumer query role SSM param to the sources API for the revoke", () => {
      // The API names the principal whose grant it revokes, but holds no
      // ssm:GetParameter on that path: it reads the parameter through the
      // federation provisioner session it already assumes for teardown.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              ".*/dev/serve/runtime-role-arn$",
            ),
          }),
        },
      });
    });

    it("registers the provisioner role as an LF admin via a custom resource (non-destructive)", () => {
      // onEvent Lambda role can read/write LF settings + read the role-ARN SSM param.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: Match.arrayWith([
                "lakeformation:GetDataLakeSettings",
                "lakeformation:PutDataLakeSettings",
              ]),
            }),
          ]),
        },
      });
    });

    it("lets the federated-catalog role decrypt CMK-encrypted secrets via Secrets Manager only", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "DecryptCredentialSecret",
              Action: "kms:Decrypt",
              Condition: {
                StringLike: {
                  "kms:ViaService": "secretsmanager.*.amazonaws.com",
                },
              },
            }),
          ]),
        },
      });
    });

    it("grants the federated-catalog role ENI actions on * (Glue dry-runs them against a wildcard)", () => {
      // Regression cover for a failure that presents as a networking problem:
      // Glue's managed connector pre-flight authorizes DeleteNetworkInterface
      // against `arn:aws:ec2:<region>:<account>:*/*`, so any resource-scoped
      // statement is denied and the connection reports "Unable to access VPC
      // provided in the connection" — naming the subnet and SG, never the denied
      // action. Scoping this statement breaks every federated catalog in a fresh
      // environment. AWS's own AWSGlueServiceRole uses `*` for the same actions.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "Ec2NetworkInterfaceManagement",
              Action: Match.arrayWith([
                "ec2:CreateNetworkInterface",
                "ec2:DeleteNetworkInterface",
              ]),
              Resource: "*",
            }),
          ]),
        },
      });
    });

    it("lets the provisioner assume the federated-catalog role for the secret precheck", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "sts:AssumeRole",
              Resource: Match.anyValue(),
            }),
          ]),
        },
      });
    });
  });

  describe("Cross-account datasource assume (confused-deputy guard)", () => {
    // The role ARN assumed here comes from the CreateSource caller, so the
    // ExternalId — derived from the requesting namespace, never from the request
    // — is what binds an assume to the namespace entitled to it. Without it, a
    // caller with manageSource on any namespace could point a source at another
    // tenant's *-datasource-access-* role and read it.
    const assumeStatements = () => {
      const policies = template.findResources("AWS::IAM::Policy");
      return Object.values(policies)
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        )
        .filter((st) => {
          const resource = JSON.stringify(st.Resource ?? "");
          return (
            st.Action === "sts:AssumeRole" &&
            resource.includes("datasource-access-")
          );
        });
    };

    it("grants assume on customer datasource-access roles in all three consumers", () => {
      // The discovery Lambda, the enrichment task, and the sources API each get
      // their own grant. The sources API's is the newest: it validates the
      // customer's credential-access role at source-create, so a broken trust
      // policy is reported at submit rather than at first scan. The Databricks
      // connector holds the same shape from its own CDK app, which this template
      // does not contain (it is deployed separately, on purpose).
      expect(assumeStatements().length).toBe(3);
    });

    it("requires an ExternalId on every datasource assume grant", () => {
      const statements = assumeStatements();
      expect(statements.length).toBeGreaterThan(0);
      for (const st of statements) {
        expect(st.Condition).toEqual({
          Null: { "sts:ExternalId": "false" },
        });
      }
    });

    // All three are produced by one helper precisely so they cannot drift; this is
    // what asserts the helper did not quietly stop being one shape. Account
    // wildcard included: the customer's credential-access role may live in any
    // account, this deployment's own included, so the reserved NAME prefix plus
    // the target's trust policy is the whole bound.
    it("gives all three the identical account-agnostic reserved-prefix scope", () => {
      const resources = assumeStatements().map((st) => st.Resource);
      expect(resources).toEqual([
        "arn:aws:iam::*:role/coa-dev-datasource-access-*",
        "arn:aws:iam::*:role/coa-dev-datasource-access-*",
        "arn:aws:iam::*:role/coa-dev-datasource-access-*",
      ]);
    });

    it("keeps the Sids the deployed policies shipped with", () => {
      expect(
        assumeStatements()
          .map((st) => st.Sid)
          .sort(),
      ).toEqual([
        "AssumeRoleCoaManaged",
        "AssumeRoleCustomerProvided",
        "AssumeRoleDatasourceAccessValidation",
      ]);
    });

    it("gives the discovery Lambda the prefix it derives the ExternalId from", () => {
      // discovery_handler._external_id presents `{prefix}{namespaceId}`; an unset
      // prefix would make two deployments present the same value for a namespace.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            RESOURCE_PREFIX: "coa-dev-",
          }),
        },
      });
    });
  });

  describe("Databricks sub-type — sources-API config parameters", () => {
    /** IAM statements attached to the sources-API Lambda's role. */
    const sourcesApiStatements = (): Record<string, unknown>[] => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(fn).toBeDefined();
      const roleId: string = fn!.Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p) =>
          p.Properties.Roles?.some((r: { Ref?: string }) => r.Ref === roleId),
        )
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        );
    };

    const statementWithSid = (sid: string): Record<string, unknown> => {
      const found = sourcesApiStatements().find((st) => st.Sid === sid);
      expect(found).toBeDefined();
      return found!;
    };

    /**
     * Whether an IAM resource pattern would authorise `arn`. The assertions below are
     * NEGATIVE, and a substring check would pass for a pattern that matches by
     * wildcard rather than by literal, so expand `*`/`?` the way IAM does.
     */
    const iamResourceMatches = (pattern: string, arn: string): boolean =>
      new RegExp(
        `^${pattern
          .replace(/[.+^${}()|[\]\\]/g, "\\$&")
          .replace(/\*/g, ".*")
          .replace(/\?/g, ".")}$`,
      ).test(arn);

    const SSM_ARN = "arn:aws:ssm:us-east-1:123456789012:parameter";
    const SOURCES_PREFIX = "/coa/dev/connectors/databricks/sources";
    const DEPLOYMENT_PARAM =
      "/coa/dev/connectors/databricks/deployment/function-arn";

    // `ssmPrefix` is `/${prefix}` with NO environment segment, while physical
    // names are `{prefix}-{env}-{name}`, and environments share an account. Both
    // paths therefore have to insert `dev` explicitly. Asserted as exact strings
    // rather than a regex, because the failure mode of getting this wrong is not a
    // broken deploy — it is a dev registration creating a catalog that points at
    // prod's connector, and a dev role able to repoint a prod source's credential.
    it("passes the per-source parameter prefix, environment segment included", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            DATABRICKS_CONFIG_SSM_PREFIX: SOURCES_PREFIX,
          }),
        },
      });
    });

    it("passes the connector-ARN parameter NAME, not the ARN itself", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            DATABRICKS_CONNECTOR_ARN_SSM_PARAM: DEPLOYMENT_PARAM,
          }),
        },
      });
    });

    // Net-new: this role held no SSM write at all. Integrity is the property —
    // the parameter tells the shared connector which secret and which warehouse
    // to use, so repointing one repoints a source at another source's credential
    // with the catalog name unchanged.
    it("grants exactly the two write actions the runtime calls, and no more", () => {
      const stmt = statementWithSid("DatabricksSourceConfigWrite");
      expect(stmt.Effect).toBe("Allow");
      // An exact list rather than `arrayWith`, so a write action cannot reappear on
      // the one path where integrity is the whole point without a test saying why.
      // `ssm:DeleteParameters` (plural) is a distinct action covering the batch API
      // and nothing calls it; `ssm:AddTagsToResource` is absent because nothing tags
      // this parameter — `GetParameter` returns no tags, so the ids live in its body.
      expect(stmt.Action).toEqual(["ssm:PutParameter", "ssm:DeleteParameter"]);
      // The SSM ARN quirk, asserted literally: the resource is `parameter`
      // immediately followed by the parameter NAME, which already begins with `/`.
      // `parameter/${ssmPrefix}/...` is a different path and matches nothing.
      expect(stmt.Resource).toBe(`${SSM_ARN}${SOURCES_PREFIX}/*`);
    });

    // The two subtrees are separated so the sources API cannot overwrite the ARN it
    // later reads, which holds only if neither scope covers the other's path.
    it("cannot write the deployment subtree it reads from", () => {
      const write = String(
        statementWithSid("DatabricksSourceConfigWrite").Resource,
      );
      expect(iamResourceMatches(write, `${SSM_ARN}${DEPLOYMENT_PARAM}`)).toBe(
        false,
      );
      // Guard the guard: the same helper must match what the scope IS for, or a
      // typo in the pattern would make the negative assertion vacuous.
      expect(
        iamResourceMatches(
          write,
          `${SSM_ARN}${SOURCES_PREFIX}/coadevds_abc123`,
        ),
      ).toBe(true);
    });

    it("reads exactly one parameter, and not the per-source subtree it writes", () => {
      const stmt = statementWithSid("ReadDatabricksConnectorArnParam");
      expect(stmt.Effect).toBe("Allow");
      expect(stmt.Action).toBe("ssm:GetParameter");
      // One parameter, no trailing wildcard.
      expect(stmt.Resource).toBe(`${SSM_ARN}${DEPLOYMENT_PARAM}`);
      const read = String(stmt.Resource);
      expect(
        iamResourceMatches(read, `${SSM_ARN}${SOURCES_PREFIX}/coadevds_abc123`),
      ).toBe(false);
      expect(iamResourceMatches(read, `${SSM_ARN}${DEPLOYMENT_PARAM}`)).toBe(
        true,
      );
    });

    // `GetDataCatalog` returns no tags, and with one shared handler ARN
    // `register_lambda_catalog`'s ownership check (catalog type + handler-ARN set)
    // is trivially true for every Databricks catalog. The `coa:sourceId` tag is
    // what is left to tell two of them apart at delete, so both the write and the
    // read of it are required — and scoped to the catalogs this deployment names.
    it("grants catalog tagging and tag reads on this deployment's catalogs only", () => {
      const stmt = statementWithSid("AthenaDataCatalogTagging");
      expect(stmt.Action).toEqual([
        "athena:TagResource",
        "athena:ListTagsForResource",
      ]);
      expect(stmt.Resource).toBe(
        "arn:aws:athena:us-east-1:123456789012:datacatalog/coadevds_*",
      );
    });

    // The create-time connector-binding check reads the connector Lambda's
    // `<prefix>:namespace` tag. Account-wildcard (the connector is in the
    // customer's account) and region-pinned, read-only, matching the discovery
    // and federation roles that run the same check.
    it("grants the sources-api role lambda:ListTags for the connector-binding check", () => {
      const stmt = statementWithSid("CustomConnectorBindingTagRead");
      expect(stmt.Effect).toBe("Allow");
      expect(stmt.Action).toBe("lambda:ListTags");
      expect(stmt.Resource).toBe("arn:aws:lambda:us-east-1:*:function:*");
    });

    // Already shipped and covering what the new create-time validation needs:
    // in-account, region-wildcard, DescribeSecret only (never GetSecretValue).
    // Asserted here so a narrowing does not silently break the Databricks
    // secret-binding check, which calls DescribeSecret in the secret's own region.
    it("keeps the shipped secret-binding read, in-account and region-wildcard", () => {
      const stmt = statementWithSid("DescribeSecretForNamespaceBinding");
      expect(stmt.Action).toBe("secretsmanager:DescribeSecret");
      expect(stmt.Resource).toBe(
        "arn:aws:secretsmanager:*:123456789012:secret:*",
      );
    });

    // `infra` gains NO connector resources — the connector keeps its own CDK app and
    // its own deploy job, and the two exchange ARNs through SSM.
    it("creates no connector Lambda, spill bucket or connector-ARN parameter", () => {
      const rendered = JSON.stringify(template.toJSON());
      expect(rendered).not.toContain("databricks-connector");
      // The connector's own stack is the sole writer under `deployment/`; a
      // parameter here would mean `infra` had started writing it.
      const params = Object.values(
        template.findResources("AWS::SSM::Parameter"),
      ).map((p) => String(p.Properties?.Name ?? ""));
      expect(params).not.toContain(DEPLOYMENT_PARAM);
      for (const name of params) {
        expect(name).not.toContain("/connectors/databricks/");
      }
    });

    /**
     * The stringly-typed half of the handoff, tripwired.
     *
     * These two path suffixes are composed INDEPENDENTLY in two pnpm workspaces —
     * here, and in `connectors/databricks/cdk/lib/constants.ts`
     * (`CONFIG_SSM_PREFIX_SUFFIX`, `FUNCTION_ARN_PARAMETER_SUFFIX`) — and each
     * suite pins its own literal. So renaming one leaves the other green while
     * the sources API writes where the connector does not read, and the first
     * symptom is a real source create failing to resolve its configuration.
     *
     * A TEXT-level check on purpose: `connectors/` is a separate workspace so those
     * apps stay copyable-out and buildable on their own, and an import here would
     * reintroduce the cross-workspace coupling — including the `aws-cdk-lib`
     * version-equality invariant that measurably broke it — so do NOT "fix" this
     * into an import.
     */
    it("agrees with the connector app on both path suffixes", () => {
      // Both LEAVES, not just the `deployment/` subtree: asserting the subtree alone
      // leaves the `function-arn` leaf free to be renamed on one side and stay green.
      const SHARED_SUFFIXES = [
        "/connectors/databricks/sources",
        "/connectors/databricks/deployment/",
        "/connectors/databricks/deployment/function-arn",
      ];
      const CONNECTOR_STACK = path.join(
        "connectors",
        "databricks",
        "cdk",
        "lib",
        "constants.ts",
      );
      const source = fs.readFileSync(
        path.join(__dirname, "..", "..", "..", CONNECTOR_STACK),
        "utf8",
      );

      // The two sides, checked independently against the same literals, so a
      // failure says WHICH side moved rather than just that they disagree.
      const infraSide = [SOURCES_PREFIX, DEPLOYMENT_PARAM].join("\n");
      const drifted = SHARED_SUFFIXES.flatMap((suffix) =>
        [
          { file: CONNECTOR_STACK, present: source.includes(suffix) },
          {
            file: path.join(
              "infra",
              "lib",
              "stacks",
              "services",
              "sources-stack.ts",
            ),
            present: infraSide.includes(suffix),
          },
        ]
          .filter(({ present }) => !present)
          .map(({ file }) => ({
            suffix,
            absentFrom: file,
            mustAgreeWith: SHARED_SUFFIXES,
            why:
              "The sources API writes `sources/` and reads `deployment/`; the connector " +
              "composes the same two paths independently in a separate pnpm workspace. " +
              "Renaming one side leaves the other green and fails only at a real source create.",
          })),
      );

      expect(drifted).toEqual([]);
    });
  });

  describe("UnexpectedConnectorParameterWrite", () => {
    const PATH_PREFIX = "/coa/dev/connectors/databricks/sources/";

    const rules = () =>
      Object.values(template.findResources("AWS::Events::Rule")).filter((r) =>
        String(r.Properties?.Name ?? "").includes("databricks-parameter"),
      );

    const ruleNamed = (name: string): Record<string, unknown> => {
      const found = rules().find((r) => r.Properties.Name === name);
      expect(found).toBeDefined();
      return found!.Properties;
    };

    // The only detection for this threat: a repointed parameter resolves
    // successfully, so no runtime metric can see it.
    it("watches all three write APIs across the two rules", () => {
      const eventNames = rules().flatMap(
        (r) => r.Properties.EventPattern.detail.eventName as string[],
      );
      // `DeleteParameters` is a distinct CloudTrail event name as well as a distinct
      // IAM action; omitting it would let the batch form escape the detection.
      expect(eventNames.sort()).toEqual([
        "DeleteParameter",
        "DeleteParameters",
        "PutParameter",
      ]);
    });

    it("prefix-matches the singular request shape on the env-scoped path", () => {
      const pattern = ruleNamed("coa-dev-databricks-parameter-writes");
      expect(pattern).toMatchObject({
        EventPattern: {
          source: ["aws.ssm"],
          "detail-type": ["AWS API Call via CloudTrail"],
          detail: {
            eventSource: ["ssm.amazonaws.com"],
            eventName: ["PutParameter", "DeleteParameter"],
            requestParameters: { name: [{ prefix: PATH_PREFIX }] },
          },
        },
      });
    });

    // The batch form carries `names` (a LIST), not `name`. A single pattern naming
    // both keys under `requestParameters` would require both and so match nothing,
    // which is why this is a second rule rather than one with `$or`.
    it("covers the batch shape, which uses names as a list", () => {
      const pattern = ruleNamed("coa-dev-databricks-parameter-batch-deletes");
      expect(pattern).toMatchObject({
        EventPattern: {
          detail: {
            eventName: ["DeleteParameters"],
            requestParameters: { names: [{ prefix: PATH_PREFIX }] },
          },
        },
      });
      // And emphatically NOT the singular key, which would never match a batch call.
      const detail = pattern.EventPattern as {
        detail: { requestParameters: Record<string, unknown> };
      };
      expect(detail.detail.requestParameters.name).toBeUndefined();
    });

    it("sends both rules to one audit log group", () => {
      const logGroup = Object.entries(
        template.findResources("AWS::Logs::LogGroup"),
      ).find(([, g]) =>
        String(g.Properties?.LogGroupName ?? "").includes(
          "databricks-parameter-writes",
        ),
      );
      expect(logGroup).toBeDefined();
      // A year, not a month: the record an investigation reads to decide whether a
      // write was a repoint has to outlive the incident.
      expect(logGroup![1].Properties.RetentionInDays).toBe(365);

      const targets = rules().flatMap(
        (r) => r.Properties.Targets as Array<{ Arn: unknown }>,
      );
      expect(targets).toHaveLength(2);
      for (const target of targets) {
        expect(JSON.stringify(target.Arn)).toContain(logGroup![0]);
      }
    });

    // The allowlist lives in the metric filter, not the event pattern, and this is
    // the reason: `anything-but` in an EventBridge pattern does NOT match an ABSENT
    // key, so a writer with no sessionContext (an IAM user, a root call) would have
    // been silently exempted — the most suspicious principal of the set.
    const filterPattern = (): string => {
      const filter = Object.values(
        template.findResources("AWS::Logs::MetricFilter"),
      ).find((f) =>
        JSON.stringify(f.Properties?.FilterPattern ?? "").includes(
          "sessionIssuer",
        ),
      );
      expect(filter).toBeDefined();
      return JSON.stringify(filter!.Properties.FilterPattern);
    };

    it("exempts the sources-API role by token, not by a hard-coded name", () => {
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      const apiRoleId: string = apiFn!.Properties.Role["Fn::GetAtt"][0];
      // A Ref to the role resolves to its NAME at deploy time. A literal would be
      // wrong the first time the role is replaced.
      expect(filterPattern()).toContain(apiRoleId);
    });

    it("exempts the CDK CloudFormation execution role", () => {
      expect(filterPattern()).toContain("cdk-hnb659fds-cfn-exec-role-");
    });

    it("treats an absent sessionIssuer as unexpected, not as exempt", () => {
      // Load-bearing: a comparison against a missing field is false, so without the
      // NOT EXISTS clause the `!=` terms alone would exempt every principal that has
      // no assumed-role session.
      const pattern = filterPattern();
      expect(pattern).toContain(
        "$.detail.userIdentity.sessionContext.sessionIssuer.userName NOT EXISTS",
      );
      // Disjunctive with the allowlist, so either condition alarms.
      expect(pattern).toContain("||");
    });

    it("alarms on the metric the filter emits", () => {
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        AlarmName: "coa-dev-databricks-unexpected-parameter-write",
        Namespace: "COA/Sources",
        MetricName: "UnexpectedConnectorParameterWrite",
        Threshold: 1,
        ComparisonOperator: "GreaterThanOrEqualToThreshold",
        // A write is a discrete event, so "no data" is the normal state.
        TreatMissingData: "notBreaching",
      });
    });

    // So an operator reading the alarm knows what its silence means.
    it("says in its own description that no trail means no detection", () => {
      const alarm = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).find(
        (a) =>
          a.Properties?.AlarmName ===
          "coa-dev-databricks-unexpected-parameter-write",
      );
      const description = String(alarm!.Properties.AlarmDescription);
      expect(description).toContain("CloudTrail trail");
      expect(description).toContain("this stack does not create");
      expect(description).toContain("only");
      // The runbook action, so the alarm is actionable without a second lookup.
      expect(description).toContain("credentialSecretArn");
    });

    // No alarm action is wired, so the alarm notifies nobody; it must also be on the
    // dashboard so it is visible to whoever opens the CloudWatch console.
    it("shows the alarm on the stack's OE dashboard, since it notifies nobody", () => {
      const [alarmId] = Object.entries(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).find(
        ([, a]) =>
          a.Properties?.AlarmName ===
          "coa-dev-databricks-unexpected-parameter-write",
      )!;
      const dashboard = Object.values(
        template.findResources("AWS::CloudWatch::Dashboard", {
          Properties: { DashboardName: "coa-dev-sources" },
        }),
      );
      expect(dashboard).toHaveLength(1);
      // The widget carries the alarm's ARN, so the body names its logical id.
      expect(JSON.stringify(dashboard[0].Properties.DashboardBody)).toContain(
        alarmId,
      );
    });

    it("carries no alarm action when the deployment supplies none", () => {
      // `alarmAction` is not passed in bin/app.ts. The detection must record and alarm
      // anyway rather than being blocked on a notification channel.
      const alarm = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).find(
        (a) =>
          a.Properties?.AlarmName ===
          "coa-dev-databricks-unexpected-parameter-write",
      );
      expect(alarm!.Properties.AlarmActions).toBeUndefined();
    });

    it("wires the action through the moment one is supplied", () => {
      const app = new cdk.App({ context: TEST_CONTEXT });
      const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "TestStorage", {
        network,
        env: TEST_ENV,
      });
      const actioned = Template.fromStack(
        new SourcesStack(app, "TestSources", {
          network,
          storage,
          env: TEST_ENV,
          alarmAction: {
            addAlarmActions: ({ alarm }) => {
              alarm.addAlarmAction({
                bind: () => ({
                  alarmActionArn:
                    "arn:aws:sns:us-east-1:123456789012:stub-topic",
                }),
              });
            },
          },
        }),
      );
      const alarm = Object.values(
        actioned.findResources("AWS::CloudWatch::Alarm"),
      ).find(
        (a) =>
          a.Properties?.AlarmName ===
          "coa-dev-databricks-unexpected-parameter-write",
      );
      expect(alarm!.Properties.AlarmActions).toEqual([
        "arn:aws:sns:us-east-1:123456789012:stub-topic",
      ]);
    });
  });

  describe("Discovery Athena workgroup", () => {
    // Both Athena clients omit `WorkGroup` when the variable is empty, which lands
    // every SHOW/DESCRIBE in the account's `primary` workgroup — shared, so
    // neither attributable nor independently limitable. The Databricks sub-type
    // makes discovery a per-table fan-out against a COA-operated connector, so the
    // cost and the concurrency become COA's.
    it("creates one deployment-scoped workgroup, not one per namespace", () => {
      const workgroups = Object.values(
        template.findResources("AWS::Athena::WorkGroup"),
      );
      expect(workgroups).toHaveLength(1);
      expect(workgroups[0].Properties.Name).toBe("coa-dev-sources-discovery");
      expect(
        workgroups[0].Properties.WorkGroupConfiguration
          .PublishCloudWatchMetricsEnabled,
      ).toBe(true);
      // Not enforced: both clients pass `ResultConfiguration` explicitly, and
      // enforcing would override a location the caller chose per statement.
      expect(
        workgroups[0].Properties.WorkGroupConfiguration
          .EnforceWorkGroupConfiguration,
      ).toBe(false);
    });

    it("encrypts the workgroup's query results with SSE-S3", () => {
      template.hasResourceProperties("AWS::Athena::WorkGroup", {
        WorkGroupConfiguration: {
          ResultConfiguration: {
            EncryptionConfiguration: { EncryptionOption: "SSE_S3" },
          },
        },
      });
    });

    it("pins the discovery Lambda to it", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            ATHENA_WORKGROUP: "coa-dev-sources-discovery",
          }),
        },
      });
    });

    // ATHENA_WORKGROUP is the workgroup's NAME, not a CloudFormation reference, so
    // nothing orders the two without this.
    it("orders the workgroup before the function that names it", () => {
      const fnId = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      )![0];
      const wgId = Object.keys(
        template.findResources("AWS::Athena::WorkGroup"),
      )[0];
      expect(template.toJSON().Resources[fnId].DependsOn as string[]).toContain(
        wgId,
      );
    });

    // The discovery role's shipped Athena statement is already `workgroup/*`, so
    // pinning a workgroup needs no policy change. Asserted so a later narrowing to
    // a named workgroup does not silently lose enum sampling.
    it("needs no policy change — the Athena scope is already workgroup/*", () => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );
      const roleId: string = fn!.Properties.Role["Fn::GetAtt"][0];
      const stmt = Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p) =>
          p.Properties.Roles?.some((r: { Ref?: string }) => r.Ref === roleId),
        )
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        )
        .find((st) => st.Sid === "AthenaEnumSampling");
      expect(stmt!.Resource).toBe(
        "arn:aws:athena:us-east-1:123456789012:workgroup/*",
      );
    });
  });

  it("has the graph-verify function and queue", () => {
    const names = JSON.stringify([
      ...Object.values(template.findResources("AWS::Lambda::Function")).map(
        (f: any) => f.Properties.FunctionName,
      ),
      ...Object.values(template.findResources("AWS::SQS::Queue")).map(
        (q: any) => q.Properties.QueueName,
      ),
    ]);
    expect(names).toMatch(/sources-graph-verify"/);
    expect(names).toMatch(/sources-graph-verify-queue"/);
  });

  describe("Graph-verify pipeline (RDF_SPARQL reachability)", () => {
    let template: Template;
    beforeAll(() => {
      template = synthSources();
    });

    const resourceNamed = (type: string, prop: string, pattern: RegExp) => {
      const found = Object.entries(template.findResources(type)).find(
        ([, r]: [string, any]) => pattern.test(r.Properties[prop] ?? ""),
      );
      expect(found).toBeDefined();
      return found! as [string, any];
    };
    const verifyFn = () =>
      resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /sources-graph-verify$/,
      );
    const verifyQueue = () =>
      resourceNamed(
        "AWS::SQS::Queue",
        "QueueName",
        /sources-graph-verify-queue$/,
      );
    const verifyDlq = () =>
      resourceNamed(
        "AWS::SQS::Queue",
        "QueueName",
        /sources-graph-verify-dlq$/,
      );
    const statementsOfRole = (roleId: string) =>
      Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

    it("has an encrypted queue redriving to a 14-day DLQ after 3 receives", () => {
      const [, queue] = verifyQueue();
      const [dlqId, dlq] = verifyDlq();
      expect(queue.Properties.SqsManagedSseEnabled).toBe(true);
      expect(queue.Properties.RedrivePolicy.maxReceiveCount).toBe(3);
      expect(JSON.stringify(queue.Properties.RedrivePolicy)).toContain(dlqId);
      expect(dlq.Properties.MessageRetentionPeriod).toBe(14 * 24 * 60 * 60);
    });

    it("rejects non-TLS access to both queues", () => {
      const [queueId] = verifyQueue();
      const [dlqId] = verifyDlq();
      for (const id of [queueId, dlqId]) {
        const policy = Object.values(
          template.findResources("AWS::SQS::QueuePolicy"),
        ).find((p: any) =>
          JSON.stringify(p.Properties.Queues).includes(id),
        ) as any;
        expect(policy).toBeDefined();
        expect(JSON.stringify(policy.Properties.PolicyDocument)).toContain(
          "aws:SecureTransport",
        );
      }
    });

    it("runs the packaged handler in the VPC with the SPARQL egress SG", () => {
      const [, fn] = verifyFn();
      expect(fn.Properties.Handler).toBe(
        "coa_sources.database.graph_verify.handler.handler",
      );
      expect(fn.Properties.Architectures).toEqual(["arm64"]);
      expect(fn.Properties.Timeout).toBe(30);
      expect(fn.Properties.VpcConfig.SecurityGroupIds).toHaveLength(2);
      expect(
        JSON.stringify(fn.Properties.VpcConfig.SecurityGroupIds),
      ).toContain("SparqlSourceEgressSG");
      expect(Object.keys(fn.Properties.Environment.Variables)).toEqual(
        expect.arrayContaining(["SOURCES_TABLE", "SOURCE_SCAN_JOBS_TABLE"]),
      );
    });

    it("consumes its own queue one message at a time", () => {
      const [queueId] = verifyQueue();
      const [fnId] = verifyFn();
      const mapping = Object.values(
        template.findResources("AWS::Lambda::EventSourceMapping"),
      ).find((m: any) =>
        JSON.stringify(m.Properties.EventSourceArn).includes(queueId),
      ) as any;
      expect(mapping).toBeDefined();
      expect(mapping.Properties.BatchSize).toBe(1);
      expect(JSON.stringify(mapping.Properties.FunctionName)).toContain(fnId);
    });

    /** The clusters the verify may probe: its neptune-db statement's resources, each as JSON (none without one). */
    const probedClusters = (t: Template): string[] => {
      const [, fn] = Object.entries(
        t.findResources("AWS::Lambda::Function"),
      ).find(([, f]: [string, any]) =>
        /sources-graph-verify$/.test(f.Properties.FunctionName ?? ""),
      )! as [string, any];
      const neptune = Object.values(t.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some(
            (r: any) => r.Ref === fn.Properties.Role["Fn::GetAtt"][0],
          ),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
        .filter((s: any) => JSON.stringify(s.Action).includes("neptune-db:"));
      expect(neptune.length).toBeLessThanOrEqual(1);
      if (neptune.length === 0) return [];
      expect(neptune[0].Action).toBe("neptune-db:GetEngineStatus");
      return [neptune[0].Resource]
        .flat()
        .map((r: unknown) => JSON.stringify(r));
    };
    const sourcesWith = (context: Record<string, string>): Template => {
      const app = new cdk.App({
        context: { ...TEST_CONTEXT, ...context },
      });
      const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "TestStorage", {
        network,
        env: TEST_ENV,
      });
      return Template.fromStack(
        new SourcesStack(app, "TestSources", {
          network,
          storage,
          env: TEST_ENV,
        }),
      );
    };

    it("may probe no cluster without a demo graph or a listed one: the platform cluster is always refused", () => {
      expect(probedClusters(template)).toEqual([]);
    });

    it("also probes each cluster graph_source_neptune_clusters names, in this account and region only", () => {
      const clusters = probedClusters(
        sourcesWith({
          graph_source_neptune_clusters: "cluster-AAAAAAAAAAAAAAAAAAAAAAAAAA",
        }),
      );
      expect(clusters).toHaveLength(1);
      expect(clusters.join()).not.toContain("TestStorage");
      // The verify refuses a source that signs for another region, so the grant does not reach one.
      expect(clusters[0]).toContain("cluster-AAAAAAAAAAAAAAAAAAAAAAAAAA/*");
      expect(clusters[0]).toContain("AWS::Region");
      expect(clusters[0]).toContain("AWS::AccountId");
      expect(clusters.join()).not.toContain(":*/*");
    });

    it("may list this account's Neptune clusters and their endpoints in its own region, to confine the probe", () => {
      const [, fn] = verifyFn();
      const describe = statementsOfRole(
        fn.Properties.Role["Fn::GetAtt"][0],
      ).filter((s: any) => JSON.stringify(s.Action).includes("rds:"));
      expect(describe).toHaveLength(1);
      expect(describe[0].Action).toEqual([
        "rds:DescribeDBClusterEndpoints",
        "rds:DescribeDBClusters",
      ]);
      const resource = JSON.stringify(describe[0].Resource);
      expect(resource).toContain(":rds:");
      expect(resource).toContain("AWS::Region");
      expect(resource).toContain("AWS::AccountId");
      expect(resource).toContain(":cluster:*");
      // Custom endpoints are listed by DescribeDBClusterEndpoints, whose resource is the endpoint.
      expect(resource).toContain(":cluster-endpoint:*");
    });

    it("tells verify the queue's receive limit, so its last attempt records a failure", () => {
      const [, fn] = verifyFn();
      const [, queue] = verifyQueue();
      expect(
        fn.Properties.Environment.Variables.GRAPH_VERIFY_MAX_RECEIVES,
      ).toBe(String(queue.Properties.RedrivePolicy.maxReceiveCount));
    });

    it("names the platform catalog cluster, so verify refuses its endpoints", () => {
      const [, fn] = verifyFn();
      const id =
        fn.Properties.Environment.Variables.PLATFORM_NEPTUNE_CLUSTER_ID;
      // The storage stack's fixed dbClusterIdentifier, not an import (see
      // graph-source-egress-exports.test.ts).
      expect(id).toBe("coa-dev-neptune");
    });

    it("lets the Sources API enqueue verifies (env + SendMessage)", () => {
      const [queueId] = verifyQueue();
      const [, api] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /sources-api$/,
      );
      expect(
        api.Properties.Environment.Variables.GRAPH_VERIFY_QUEUE_URL,
      ).toEqual({ Ref: queueId });
      const canSend = statementsOfRole(
        api.Properties.Role["Fn::GetAtt"][0],
      ).some(
        (s: any) =>
          [s.Action].flat().includes("sqs:SendMessage") &&
          JSON.stringify(s.Resource).includes(queueId),
      );
      expect(canSend).toBe(true);
    });

    it("alarms on the DLQ and on the Lambda", () => {
      const [dlqId] = verifyDlq();
      const [fnId] = verifyFn();
      const alarms = JSON.stringify(
        template.findResources("AWS::CloudWatch::Alarm"),
      );
      expect(alarms).toContain(dlqId);
      expect(alarms).toContain(fnId);
    });

    it("alarms on a failed cluster claim release from verify or delete", () => {
      const filters = Object.values(
        template.findResources("AWS::Logs::MetricFilter"),
      ).filter((f: any) =>
        JSON.stringify(f.Properties.FilterPattern).includes(
          "graph_cluster_claim_release_failed",
        ),
      ) as any[];
      // Each filter reads the log group CDK pre-creates for the function (a LogRetention resource naming it).
      const resources = template.toJSON().Resources;
      const groups = JSON.stringify(
        filters.map((f) => {
          const name = f.Properties.LogGroupName;
          const owner = name["Fn::GetAtt"]?.[0];
          return owner ? resources[owner].Properties.LogGroupName : name;
        }),
      );
      const [verifyId] = verifyFn();
      const [apiId] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /-sources-api$/,
      );
      // A deployed stack runs source deletes in the delete worker, which releases the claim too.
      const [deleteWorkerId] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /-sources-delete-worker$/,
      );
      expect(groups).toContain(verifyId);
      expect(groups).toContain(apiId);
      expect(groups).toContain(deleteWorkerId);
      const metricNames = new Set(
        filters.map((f) => f.Properties.MetricTransformations[0].MetricName),
      );
      expect(metricNames).toEqual(new Set(["GraphClusterClaimReleaseFailed"]));
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        MetricName: "GraphClusterClaimReleaseFailed",
        Threshold: 1,
        TreatMissingData: "notBreaching",
      });
    });
  });

  describe("Bulk Review Pipeline", () => {
    it("creates a SQS queue with SQS-managed encryption and 6-minute visibility timeout", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-queue$"),
        VisibilityTimeout: 360,
        SqsManagedSseEnabled: true,
      });
    });

    it("creates a DLQ with SQS-managed encryption and 14-day retention", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-dlq$"),
        MessageRetentionPeriod: 14 * 24 * 60 * 60,
        SqsManagedSseEnabled: true,
      });
    });

    it("queue has a redrive policy pointing to the DLQ with maxReceiveCount=3", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-queue$"),
        RedrivePolicy: Match.objectLike({
          maxReceiveCount: 3,
        }),
      });
    });

    it("tells the worker the queue's receive limit, so its last delivery records a failure", () => {
      const [, queue] = Object.entries(
        template.findResources("AWS::SQS::Queue"),
      ).find(([, q]) =>
        /sources-bulk-review-queue$/.test(q.Properties.QueueName),
      )!;
      const [, fn] = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        /sources-bulk-review-worker$/.test(f.Properties.FunctionName),
      )!;
      expect(
        fn.Properties.Environment.Variables.BULK_REVIEW_MAX_RECEIVE_COUNT,
      ).toBe(String(queue.Properties.RedrivePolicy.maxReceiveCount));
    });

    it("creates a worker Lambda with 5-minute timeout, ARM64, in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-bulk-review-worker$"),
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 300,
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("worker has a SQS event source mapping to the bulk review queue", () => {
      // batchSize=1 means SQS feeds one message per worker invocation,
      // matching the worker's per-message idempotency check.
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        BatchSize: 1,
        EventSourceArn: Match.anyValue(),
        FunctionName: Match.anyValue(),
      });
    });

    it("worker can re-enqueue to its own queue: REVIEW_QUEUE_URL env + sqs:SendMessage grant", () => {
      // Self-continuation: a source too large for one invocation pages
      // itself by re-enqueuing with a nextToken, so the worker needs both the
      // queue URL and SendMessage on it. The grant is checked against the
      // worker's own role — the API Lambda also holds SendMessage on this
      // queue, so an unscoped assertion would still pass with the worker's
      // grant removed.
      const queue = Object.entries(
        template.findResources("AWS::SQS::Queue"),
      ).find(([, q]) =>
        /sources-bulk-review-queue$/.test(q.Properties.QueueName),
      );
      const worker = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        /sources-bulk-review-worker$/.test(f.Properties.FunctionName),
      );
      expect(queue).toBeDefined();
      expect(worker).toBeDefined();
      const [queueId] = queue!;
      const [, workerFn] = worker!;

      // Ref on an AWS::SQS::Queue resolves to the queue URL.
      expect(
        workerFn.Properties.Environment.Variables.REVIEW_QUEUE_URL,
      ).toEqual({ Ref: queueId });

      const workerRoleId = workerFn.Properties.Role["Fn::GetAtt"][0];
      const workerCanSend = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).some(
        (p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === workerRoleId) &&
          p.Properties.PolicyDocument.Statement.some(
            (s: any) =>
              [s.Action].flat().includes("sqs:SendMessage") &&
              JSON.stringify(s.Resource).includes(queueId),
          ),
      );
      expect(workerCanSend).toBe(true);
    });

    it("worker can write the scan-history store: SOURCE_SCAN_JOBS_TABLE env + DynamoDB write grant", () => {
      // The worker appends a REVIEW audit row to the scan-jobs table on each
      // terminal approve/reject so the console's Scan History tab shows real
      // events. It therefore needs the table name in env AND write access.
      const worker = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        /sources-bulk-review-worker$/.test(f.Properties.FunctionName),
      );
      expect(worker).toBeDefined();
      const [, workerFn] = worker!;

      expect(
        workerFn.Properties.Environment.Variables.SOURCE_SCAN_JOBS_TABLE,
      ).toBeDefined();

      const workerRoleId = workerFn.Properties.Role["Fn::GetAtt"][0];
      const workerCanWriteDdb = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).some(
        (p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === workerRoleId) &&
          p.Properties.PolicyDocument.Statement.some((s: any) =>
            [s.Action].flat().includes("dynamodb:PutItem"),
          ),
      );
      expect(workerCanWriteDdb).toBe(true);
    });
  });

  describe("Federated Catalog Role — Glue VPC connection", () => {
    // Regression guard: Glue managed/VPC federated connections require
    // ec2:CreateNetworkInterfacePermission (in addition to CreateNetworkInterface)
    // to attach the ENI to the managed service account. Without it MySQL/SQLServer
    // (Athena-federation) sources FAILED at query time with Athena
    // HIVE_METASTORE_ERROR / Glue "Unable to access VPC ... check the policies on
    // the IAM role" — confirmed live 2026-07-29 with valid networking + SG.
    it("grants the federated catalog role ec2:CreateNetworkInterfacePermission scoped to Glue", () => {
      // The grant lives in its own statement, scoped to network-interface/* AND
      // conditioned on ec2:AuthorizedService=glue.amazonaws.com so the role cannot
      // hand ENI-attach permission to an arbitrary service/account (least-privilege).
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "Ec2CreateNetworkInterfacePermissionForGlue",
              Action: "ec2:CreateNetworkInterfacePermission",
              Condition: {
                StringEquals: { "ec2:AuthorizedService": "glue.amazonaws.com" },
              },
            }),
          ]),
        },
      });
    });
  });

  describe("SSM Parameters", () => {
    it("publishes Lambda ARN to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Sources API Lambda ARN",
      });
    });

    it("publishes sources table name to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Sources DynamoDB table name",
      });
    });

    it("publishes source scan jobs table name to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Source scan jobs DynamoDB table name",
      });
    });

    // A Databricks source's credential-access role must trust TWO platform principals:
    // the connector's execution role, which reads the credential on every request, and
    // this one, which assumes the role once at registration to `DescribeSecret`. A
    // trust policy naming only the first deploys fine and then refuses the source
    // create with an `AccessDenied` naming no principal.
    it("publishes the sources-API execution ROLE arn, not just the function arn", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Name: "/coa/sources/api-role-arn",
        // GetAtt, never an ARN assembled by hand from the pinned name: the account
        // and partition come from the deployment.
        Value: { "Fn::GetAtt": [Match.anyValue(), "Arn"] },
      });
    });

    it("resolves that ARN from the sources-API function's own role", () => {
      // Guards against the parameter existing but pointing at some other role — the
      // failure mode a shape-only assertion would miss, and the one that produces a
      // trust policy naming a principal that never calls.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      const apiRoleId: string = apiFn!.Properties.Role["Fn::GetAtt"][0];
      const param = Object.values(
        template.findResources("AWS::SSM::Parameter"),
      ).find((p) => p.Properties?.Name === "/coa/sources/api-role-arn");
      expect(param).toBeDefined();
      expect(param!.Properties.Value["Fn::GetAtt"][0]).toBe(apiRoleId);
    });

    /** The sources-API function's own execution role, as the template renders it. */
    const apiRole = (): Record<string, unknown> => {
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      const apiRoleId: string = apiFn!.Properties.Role["Fn::GetAtt"][0];
      const role = template.findResources("AWS::IAM::Role")[apiRoleId];
      expect(role).toBeDefined();
      return role.Properties;
    };

    // The ARN above is copied by hand into every Databricks source's credential-access
    // role, and CloudFormation replaces a role on a RoleName or Path change — so a
    // generated name would move the ARN under every customer at once.
    it("pins the sources-API role's NAME, so the published ARN cannot move", () => {
      expect(apiRole().RoleName).toBe("coa-dev-sources-api-role");
    });

    it("keeps that name inside IAM's 64 and outside the reserved datasource-access prefix", () => {
      // A pinned name is a name that can be chosen wrongly: inside
      // `coa-dev-datasource-access-` the reserved-prefix aspect refuses the synth, and
      // over 64 IAM refuses the deploy. `{prefix}-{env}` is capped at 27 by this
      // stack's longest prefixed role name, so 16 more characters has ample room.
      const name = String(apiRole().RoleName);
      expect(name.length).toBeLessThanOrEqual(64);
      expect(name.startsWith("coa-dev-datasource-access-")).toBe(false);
    });

    // Env-LESS, matching `db-enrichment-role-arn` and `federation-provisioner-role-arn`,
    // its two remaining siblings — pinned here so the choice is a decision on record
    // rather than an accident. See the comment at the parameter for why the shared-name
    // debt is fail-closed for these three.
    //
    // `db-connector-role-arn` left this set: it and serve's runtime role are read by a
    // connector stack deployed from a separate CDK app, where they become IAM grants, so
    // there the shared name fails OPEN. A future change env-scoping the rest of the
    // platform's parameters starts by moving the env-less names below.
    //
    // `doc-preprocessing-role-arn` (vision PDF hardening) joined the env-less set as the
    // preprocessing task's sibling of `db-enrichment-role-arn`. The fail-closed argument
    // above has not been re-made for it: its own assume grant is the bare `{prefix}-*`.
    it("keeps the remaining role parameters on one env-less convention", () => {
      const names = Object.values(template.findResources("AWS::SSM::Parameter"))
        .map((p) => String(p.Properties?.Name ?? ""))
        .filter((name) => name.endsWith("-role-arn"))
        .sort();
      expect(names).toEqual([
        "/coa/dev/sources/db-connector-role-arn",
        "/coa/sources/api-role-arn",
        "/coa/sources/db-enrichment-role-arn",
        "/coa/sources/doc-preprocessing-role-arn",
        "/coa/sources/federation-provisioner-role-arn",
      ]);
      for (const name of names) {
        if (name.endsWith("/db-connector-role-arn")) continue;
        expect(name).not.toContain("/dev/");
      }
    });

    it("publishes the document preprocessing task role for cross-account trust", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Name: "/coa/sources/doc-preprocessing-role-arn",
        Type: "String",
        Description: "Sources document preprocessing ECS task role ARN",
      });
    });
  });

  describe("CfnOutputs", () => {
    it("exports SourcesTableName", () => {
      expect(Object.keys(template.findOutputs("SourcesTableName")).length).toBe(
        1,
      );
    });

    it("exports SourceScanJobsTableName", () => {
      expect(
        Object.keys(template.findOutputs("SourceScanJobsTableName")).length,
      ).toBe(1);
    });

    it("exports SourcesApiFnArn", () => {
      expect(Object.keys(template.findOutputs("SourcesApiFnArn")).length).toBe(
        1,
      );
    });
  });

  describe("Telemetry — CloudWatch Dashboard and Alarms", () => {
    it("emits the facade OE dashboard plus the structured-scan dashboard, and no legacy SourcesScanDashboard", () => {
      // One facade dashboard + the structured-scan dashboard.
      template.resourceCountIs("AWS::CloudWatch::Dashboard", 2);
      // Legacy dashboard name must be gone.
      const dashboards = template.findResources("AWS::CloudWatch::Dashboard", {
        Properties: { DashboardName: Match.stringLikeRegexp("sources-scan$") },
      });
      expect(Object.keys(dashboards)).toHaveLength(0);
    });

    it("still emits alarms for the sources pipeline (migrated to facade)", () => {
      // At least the pre-migration alarm count (8) survives the migration.
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(8);
    });
  });

  describe("Structured Scan Dashboard", () => {
    // The dashboard body is a JSON string, so charted metric names are asserted
    // by substring. Each name is emitted by packages/sources — a rename on
    // either side silently darkens a widget, which is what this guards.
    const scanDashboardBody = (): string => {
      const dashboards = template.findResources("AWS::CloudWatch::Dashboard", {
        Properties: {
          DashboardName: Match.stringLikeRegexp("sources-structured-scan$"),
        },
      });
      const found = Object.values(dashboards);
      expect(found).toHaveLength(1);
      return JSON.stringify(found[0].Properties.DashboardBody);
    };

    it("SEARCHes the COA/Sources namespace the Python emitter publishes to", () => {
      // The namespace is a contract between coa_sources.database.metrics
      // NAMESPACE and every SEARCH() here. Renaming one side darkens every
      // custom-metric widget silently, so pin the exact string.
      expect(scanDashboardBody()).toContain("COA/Sources");
    });

    it.each([
      "ScanDuration",
      "TablesDiscovered",
      "ConnectionValidation",
      "CatalogAssetWrites",
      "TablesApprovedByReview",
      "TablesRejectedByReview",
      "GlueApiThrottles",
    ])("charts the %s custom metric", (metricName) => {
      expect(scanDashboardBody()).toContain(metricName);
    });

    it("charts the acceptance-rate formula, not just the metric names", () => {
      // A typo in the MathExpression (e.g. dropped parens) would still pass the
      // metric-name substring checks above but render a broken widget. Pin the
      // exact formula and its label.
      const body = scanDashboardBody();
      expect(body).toContain("approved / (approved + rejected)");
      expect(body).toContain("Acceptance rate");
    });

    it("charts AWS/Bedrock latency and token metrics for the enrichment model", () => {
      const body = scanDashboardBody();
      expect(body).toContain("AWS/Bedrock");
      expect(body).toContain("InvocationLatency");
      expect(body).toContain("InputTokenCount");
      expect(body).toContain("OutputTokenCount");
    });

    it("charts Step Functions execution outcomes", () => {
      const body = scanDashboardBody();
      expect(body).toContain("AWS/States");
      expect(body).toContain("ExecutionsFailed");
      expect(body).toContain("ExecutionTime");
    });

    describe("vision model telemetry", () => {
      interface Widget {
        type: string;
        properties: {
          title?: string;
          markdown?: string;
          metrics?: unknown[][];
        };
      }

      /** Dashboard widgets, with every CloudFormation token rendered as "TOKEN". */
      const widgetsOf = (t: Template): Widget[] => {
        const dashboards = t.findResources("AWS::CloudWatch::Dashboard", {
          Properties: {
            DashboardName: Match.stringLikeRegexp("sources-structured-scan$"),
          },
        });
        const [dashboard] = Object.values(dashboards);
        const body = dashboard.Properties.DashboardBody;
        const parts: unknown[] = body["Fn::Join"]
          ? body["Fn::Join"][1]
          : [body];
        const rendered = parts
          .map((p) => (typeof p === "string" ? p : "TOKEN"))
          .join("");
        return JSON.parse(rendered).widgets;
      };

      const withTitle = (widgets: Widget[], pattern: RegExp): Widget => {
        const found = widgets.filter((w) =>
          pattern.test(w.properties.title ?? ""),
        );
        expect(found).toHaveLength(1);
        return found[0];
      };

      /** [namespace, metric, dimension, value] of each plain metric in a widget. */
      const plainMetrics = (widget: Widget): string[][] =>
        (widget.properties.metrics ?? [])
          .filter((m) => typeof m[0] === "string" && m[0] !== "...")
          .map((m) => m.slice(0, 4) as string[]);

      const expressions = (widget: Widget): string[] =>
        (widget.properties.metrics ?? []).flatMap((m) =>
          m.flatMap((part) =>
            part !== null &&
            typeof part === "object" &&
            "expression" in part &&
            typeof part.expression === "string"
              ? [part.expression]
              : [],
          ),
        );

      const renderWithVisionModel = (visionModelId: string): Template => {
        const app = new cdk.App({ context: TEST_CONTEXT });
        const network = new NetworkStack(app, "VisNetwork", { env: TEST_ENV });
        const storage = new StorageStack(app, "VisStorage", {
          network,
          env: TEST_ENV,
        });
        return Template.fromStack(
          new SourcesStack(app, "VisSources", {
            network,
            storage,
            env: TEST_ENV,
            visionModelId,
          }),
        );
      };

      const visionModel = "global.anthropic.claude-sonnet-5-5";

      it("charts invocations and every error class for the vision model", () => {
        const widget = withTitle(
          widgetsOf(template),
          /^Vision model invocations/,
        );
        expect(plainMetrics(widget)).toEqual(
          expect.arrayContaining(
            [
              "Invocations",
              "InvocationThrottles",
              "InvocationClientErrors",
              "InvocationServerErrors",
            ].map((name) => ["AWS/Bedrock", name, "ModelId", visionModel]),
          ),
        );
      });

      it("charts the vision model's input and output tokens", () => {
        const widget = withTitle(widgetsOf(template), /^Vision model tokens/);
        expect(plainMetrics(widget)).toEqual([
          ["AWS/Bedrock", "InputTokenCount", "ModelId", visionModel],
          ["AWS/Bedrock", "OutputTokenCount", "ModelId", visionModel],
        ]);
      });

      it("prices the default vision model from its tokens", () => {
        // Global on-demand list price of Claude Sonnet 5.5: $2.00 per 1M input
        // and $10.00 per 1M output tokens.
        const widget = withTitle(
          widgetsOf(template),
          /^Estimated vision model cost/,
        );
        expect(expressions(widget)).toEqual(["vi*0.002/1000 + vo*0.01/1000"]);
        expect(plainMetrics(widget)).toEqual([
          ["AWS/Bedrock", "InputTokenCount", "ModelId", visionModel],
          ["AWS/Bedrock", "OutputTokenCount", "ModelId", visionModel],
        ]);
      });

      it("sums the preprocessing task's own vision metrics across sources", () => {
        const widget = withTitle(
          widgetsOf(template),
          /^Vision page reads by the preprocessing task/,
        );
        expect(expressions(widget).sort()).toEqual(
          ["VisionInputTokens", "VisionInvocations", "VisionOutputTokens"].map(
            (name) =>
              `SUM(SEARCH('{COA/Sources,NamespaceId,SourceId} MetricName="${name}"', 'Sum', 300))`,
          ),
        );
      });

      it("follows a configured vision model and estimates no cost without a list price", () => {
        const widgets = widgetsOf(
          renderWithVisionModel("us.anthropic.claude-sonnet-4-6"),
        );
        expect(
          plainMetrics(withTitle(widgets, /^Vision model tokens/)),
        ).toEqual([
          [
            "AWS/Bedrock",
            "InputTokenCount",
            "ModelId",
            "us.anthropic.claude-sonnet-4-6",
          ],
          [
            "AWS/Bedrock",
            "OutputTokenCount",
            "ModelId",
            "us.anthropic.claude-sonnet-4-6",
          ],
        ]);
        expect(
          widgets.filter((w) =>
            /^Estimated vision model cost/.test(w.properties.title ?? ""),
          ),
        ).toHaveLength(0);
        const notes = widgets
          .map((w) => w.properties.markdown ?? "")
          .filter((m) => m.includes("us.anthropic.claude-sonnet-4-6"));
        expect(notes.join("\n")).toContain("No list price");
      });
    });

    it("declares overlay match rate as pending #114 instead of charting a metric", () => {
      // Honest placeholder: no overlay code exists yet, so there is nothing to
      // chart. If this ever becomes a real metric, this assertion should fail.
      const body = scanDashboardBody();
      expect(body).toContain("pending #114");
      expect(body).not.toContain("OverlayMatch");
    });
  });

  describe("Database Connector Lambda (DbConnectorFn)", () => {
    it("attaches the shared Lambda SG and the dedicated Snowflake OCSP SG", () => {
      const functions = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ) as any[];
      const fn = functions.find((candidate: any) =>
        String(candidate.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );

      expect(fn).toBeDefined();
      expect(fn.Properties.VpcConfig.SecurityGroupIds).toHaveLength(2);
      expect(
        JSON.stringify(fn.Properties.VpcConfig.SecurityGroupIds),
      ).toContain("DiscoveryOcspSG");
      for (const candidate of functions.filter(
        (item) => item !== fn && item.Properties?.VpcConfig,
      )) {
        expect(
          JSON.stringify(candidate.Properties.VpcConfig.SecurityGroupIds),
        ).not.toContain("DiscoveryOcspSG");
      }
    });

    it("resolves the serve runtime role ARN from SSM at runtime, not deploy time", () => {
      // A deploy-time SSM read would make SourcesStack wait for ServeStack.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              "/serve/runtime-role-arn$",
            ),
            CONSUMER_QUERY_ROLE_ARN: Match.absent(),
          }),
        },
      });
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ReadConsumerQueryRoleArn",
              Action: "ssm:GetParameter",
              Resource: Match.stringLikeRegexp(
                ":parameter/.*/serve/runtime-role-arn$",
              ),
            }),
          ]),
        },
      });
    });

    it("has LF_GRANTOR_ROLE_ARN environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            LF_GRANTOR_ROLE_ARN: Match.anyValue(),
          }),
        },
      });
    });
  });

  describe("Database Scan State Machine — SCAN_FAILED source update", () => {
    // The scan-failed branch writes three fields (status, updatedAt,
    // lastScanJobId) to the sources table instead of two. These assertions
    // pin the UpdateItem expression and the scanJobSK → lastScanJobId mapping
    // so a regression in the state machine definition fails the build.
    const stateMachineDefinition = (): string => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      // Serialize every state machine definition (incl. Fn::Join fragments)
      // so we can assert on the rendered Amazon States Language.
      return JSON.stringify(Object.values(machines));
    };

    it("writes lastScanJobId in the SCAN_FAILED source UpdateItem expression", () => {
      const definition = stateMachineDefinition();
      // The update expression sets status (#s), updatedAt (#u) and the new
      // lastScanJobId (#l) attribute.
      expect(definition).toContain("SET #s = :s, #u = :u, #l = :l");
      expect(definition).toContain("lastScanJobId");
      expect(definition).toContain("SCAN_FAILED");
    });

    it("maps scanJobSK from the state input into lastScanJobId", () => {
      const definition = stateMachineDefinition();
      // The lastScanJobId value (:l) is sourced from $.scanJobSK in the
      // execution input, not a literal.
      expect(definition).toContain("$.scanJobSK");
    });

    // The rendered States Language of the db-scan state machine. Its
    // DefinitionString is a Fn::Join of JSON fragments and tokens that sit inside
    // JSON strings, so a placeholder per token leaves parseable JSON.
    interface DbScanState {
      readonly Parameters?: Record<string, unknown>;
      readonly Catch?: { ErrorEquals: string[]; Next: string }[];
    }
    const dbScanStates = (): Record<string, DbScanState> => {
      const machine = Object.values(
        template.findResources("AWS::StepFunctions::StateMachine"),
      ).find((m) =>
        String(m.Properties?.StateMachineName ?? "").endsWith(
          "sources-db-scan-pipeline",
        ),
      );
      expect(machine).toBeDefined();
      const parts: unknown[] =
        machine!.Properties.DefinitionString["Fn::Join"][1];
      const json = parts
        .map((part) => (typeof part === "string" ? part : "TOKEN"))
        .join("");
      const parsed: { States: Record<string, DbScanState> } = JSON.parse(json);
      return parsed.States;
    };

    it("writes SCAN_FAILED only while the source exists and no newer run has taken it", () => {
      const params = dbScanStates().DbUpdateSourceStatusScanFailed.Parameters;
      // Same expression as SCAN_RUN_FENCE in coa_sources/database/scan_run.py.
      expect(params?.ConditionExpression).toBe(
        "attribute_exists(PK) AND (attribute_not_exists(#run) OR #run <= :run)",
      );
      expect(params?.ExpressionAttributeNames).toMatchObject({
        "#run": "currentScanJobId",
      });
      expect(params?.ExpressionAttributeValues).toMatchObject({
        ":run": { "S.$": "$.scanJobSK" },
      });
    });

    it("ends a run whose source is gone or taken in DbScanFailed, without writing it", () => {
      expect(dbScanStates().DbUpdateSourceStatusScanFailed.Catch).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          ResultPath: "$.sourceStatusSkipped",
          Next: "DbScanFailed",
        },
      ]);
    });

    it("keeps the unbounded issues array out of the state payload entirely", () => {
      const definition = stateMachineDefinition();
      // The task writes the bounded issues fields to DynamoDB itself
      // (test_handler.py::TestEcsMain), so the definition references none.
      expect(definition).not.toContain(
        "States.JsonToString($.preprocessResult.issues)",
      );
      expect(definition).not.toContain("$.preprocessResult.issues");
      // The preprocess step passes nothing back into the state: an ECS RUN_JOB
      // task with a null ResultPath cannot re-introduce an unbounded payload.
      const flat = definition.replace(/\\+"/g, '"');
      expect(flat).toContain('"SourcesPreProcessing":{');
      // Lazy match: the first "ResultPath" after the state's own Retry/Catch
      // blocks is the state-level one, and it must be null.
      expect(flat).toMatch(/"SourcesPreProcessing":\{.*?"ResultPath":null/);
    });

    it("gives preprocessing a catchable timeout below the ingestion execution ceiling", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );

      expect(definition).toContain('"SourcesPreProcessing":{');
      expect(definition).toContain('"TimeoutSeconds":28800');
      expect(definition).toContain('"TimeoutSeconds":86400');
    });
  });

  describe("Document Ingestion State Machine — failure reason", () => {
    // The rendered States Language of the document-ingestion state machine. Its
    // DefinitionString is a Fn::Join of JSON fragments and tokens that sit inside
    // JSON strings, so a placeholder per token leaves parseable JSON.
    interface DocIngestionState {
      readonly Type?: string;
      readonly Next?: string;
      readonly Parameters?: Record<string, unknown>;
      readonly Retry?: Record<string, unknown>[];
      readonly Catch?: {
        ErrorEquals: string[];
        ResultPath?: string;
        Next: string;
      }[];
    }
    const docIngestionStates = (): Record<string, DocIngestionState> => {
      const machine = Object.values(
        template.findResources("AWS::StepFunctions::StateMachine"),
      ).find((m) =>
        String(m.Properties?.StateMachineName ?? "").endsWith(
          "sources-doc-ingestion-pipeline",
        ),
      );
      expect(machine).toBeDefined();
      const parts: unknown[] =
        machine!.Properties.DefinitionString["Fn::Join"][1];
      const json = parts
        .map((part) => (typeof part === "string" ? part : "TOKEN"))
        .join("");
      const parsed: { States: Record<string, DocIngestionState> } =
        JSON.parse(json);
      return parsed.States;
    };

    it("routes every task failure to DocUpdateStatusFailed", () => {
      const states = docIngestionStates();
      for (const name of ["SourcesPreProcessing", "SourcesKGBuild"]) {
        expect(states[name].Catch).toEqual([
          {
            ErrorEquals: ["States.ALL"],
            ResultPath: "$.error",
            Next: "DocUpdateStatusFailed",
          },
        ]);
      }
    });

    it("writes the generic failure only while the source exists and is not SCAN_FAILED yet", () => {
      const params = docIngestionStates().DocUpdateStatusFailed.Parameters;
      // The run fence comes first; see "Document ingestion run fence".
      expect(params?.ConditionExpression).toBe(
        "#r = :r AND #g = :g AND #c = :none AND (attribute_not_exists(#committed) OR #committed <> :r) AND (attribute_exists(PK) AND #s <> :s)",
      );
      expect(params?.UpdateExpression).toBe("SET #s = :s, #u = :u, #e = :e");
      expect(params?.ExpressionAttributeNames).toEqual({
        "#s": "status",
        "#u": "updatedAt",
        "#e": "errorMessage",
        "#r": "currentRunId",
        "#g": "ingestionGeneration",
        "#c": "cancellationState",
        "#committed": "committedRunId",
      });
      expect(params?.ExpressionAttributeValues).toMatchObject({
        ":s": { S: "SCAN_FAILED" },
        ":e": { "S.$": "$.error.Cause" },
      });
    });

    it("ends in DocIngestionFailed whether or not the generic failure was written", () => {
      const states = docIngestionStates();
      const failed = states.DocUpdateStatusFailed;
      expect(failed.Next).toBe("DocIngestionFailed");
      expect(failed.Catch).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          ResultPath: "$.failureReasonKept",
          Next: "DocIngestionFailed",
        },
      ]);
      expect(states.DocIngestionFailed.Type).toBe("Fail");
    });

    it("retries every failed write except a refused condition", () => {
      expect(docIngestionStates().DocUpdateStatusFailed.Retry).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          MaxAttempts: 0,
        },
        {
          ErrorEquals: ["States.ALL"],
          IntervalSeconds: 2,
          MaxAttempts: 3,
          BackoffRate: 2,
        },
      ]);
    });
  });

  describe("Database Scan State Machine — re-scan marker", () => {
    it("passes IS_RESCAN from the execution input to the enrichment task", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definition = JSON.stringify(Object.values(machines));
      // The enrichment ECS container override reads the re-scan marker from the
      // execution input ($.isRescan) as the IS_RESCAN env var; on a re-scan of
      // an approved source this routes the terminal status to RESCAN_REVIEW.
      expect(definition).toContain("IS_RESCAN");
      expect(definition).toContain("$.isRescan");
    });
  });

  describe("Namespace-language snapshot", () => {
    // Workers take the namespace language from the job input the Sources API
    // built when it triggered the job; they never re-read the namespace.
    const flatDefinitions = (): string =>
      JSON.stringify(
        Object.values(
          template.findResources("AWS::StepFunctions::StateMachine"),
        ),
      ).replace(/\\+"/g, '"');

    it("passes NAMESPACE_LANGUAGE from $.namespaceLanguage to the enrichment task", () => {
      expect(flatDefinitions()).toMatch(
        /"Name":"NAMESPACE_LANGUAGE","Value.\$":"\$\.namespaceLanguage"/,
      );
    });

    it("lets the document trigger resolve a pre-snapshot message with GetItem only", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-doc-ingestion-trigger"),
        Environment: {
          Variables: Match.objectLike({ NAMESPACES_TABLE: Match.anyValue() }),
        },
      });
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ReadNamespaceLanguage",
              Action: "dynamodb:GetItem",
              Effect: "Allow",
            }),
          ]),
        },
      });
    });

    it("passes NAMESPACE_LANGUAGE from $.namespace_language to the KG-build task", () => {
      expect(flatDefinitions()).toMatch(
        /"Name":"NAMESPACE_LANGUAGE","Value.\$":"\$\.namespace_language"/,
      );
    });
  });

  describe("Scan timeout terminal state", () => {
    // The DbEnrichment EcsRunTask carries a CATCHABLE per-task timeout
    // (States.Timeout) so an over-long enrichment routes through the error
    // chain to SCAN_FAILED, instead of the un-catchable execution-level
    // ExecutionTimedOut that stranded the source in ENRICHING.
    it("DbEnrichment task has a catchable per-task TimeoutSeconds and the state machine caps 2 min higher", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      // The ASL is embedded as an escaped JSON string inside a Fn::Join; strip the backslash
      // escaping so the rendered States Language can be matched directly.
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );
      // DbEnrichment task timeout 7200 s (default 120 min); the state-machine execution
      // ceiling is task + 2 min = 7320 s, so the catchable States.Timeout fires first.
      expect(definition).toContain('"TimeoutSeconds":7200');
      expect(definition).toContain('"TimeoutSeconds":7320');
    });

    // The reaper is the out-of-band backstop for execution-level aborts
    // that are not catchable in-machine.
    it("creates the db-scan reaper Lambda in VPC with SOURCES_TABLE", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-scan-reaper$"),
        Handler: "coa_sources.database.pipeline.reaper_handler.handler",
        Runtime: "python3.12",
        Architectures: ["arm64"],
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("has an EventBridge rule on aws.states execution status change filtering TIMED_OUT/ABORTED/FAILED with a Lambda target", () => {
      template.hasResourceProperties("AWS::Events::Rule", {
        EventPattern: Match.objectLike({
          source: ["aws.states"],
          "detail-type": ["Step Functions Execution Status Change"],
          detail: Match.objectLike({
            status: ["TIMED_OUT", "ABORTED", "FAILED"],
          }),
        }),
        Targets: Match.arrayWith([Match.objectLike({ Arn: Match.anyValue() })]),
      });
    });

    it("scopes the reaper rule to the db-scan state machine ARN", () => {
      // The rule must fire only for the db-scan pipeline, not any state machine.
      const rules = template.findResources("AWS::Events::Rule");
      const reaperRule = Object.entries(rules).find(([id]) =>
        id.includes("DbScanReaperRule"),
      )?.[1] as any;
      expect(reaperRule).toBeDefined();
      expect(
        JSON.stringify(
          reaperRule.Properties.EventPattern.detail.stateMachineArn,
        ),
      ).toContain("DbScanStateMachine");
    });

    it("releases document admission slots on every terminal status", () => {
      const rules = template.findResources("AWS::Events::Rule");
      const docRule = Object.entries(rules).find(([id]) =>
        id.includes("DocIngestionReaperRule"),
      )?.[1] as any;

      expect(docRule).toBeDefined();
      expect(docRule.Properties.EventPattern.detail.status).toEqual([
        "SUCCEEDED",
        "TIMED_OUT",
        "ABORTED",
        "FAILED",
      ]);
      expect(
        JSON.stringify(docRule.Properties.EventPattern.detail.stateMachineArn),
      ).toContain("SourcesDocIngestionStateMachine");
      expect(docRule.Properties.Targets).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ Arn: expect.anything() }),
        ]),
      );
    });

    it("passes the document state machine ARN to the shared reaper", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-scan-reaper$"),
        Environment: {
          Variables: Match.objectLike({
            DOC_INGESTION_STATE_MACHINE_ARN: Match.anyValue(),
          }),
        },
      });
    });

    // Build a fresh SourcesStack with an extra context override, so the
    // configurable enrichment timeout can be exercised without disturbing the
    // shared `template` from beforeAll.
    const synthWithContext = (extra: Record<string, unknown>): Template => {
      const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extra } });
      const network = new NetworkStack(app, "CtxNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "CtxStorage", {
        network,
        env: TEST_ENV,
      });
      return Template.fromStack(
        new SourcesStack(app, "CtxSources", {
          network,
          storage,
          env: TEST_ENV,
        }),
      );
    };

    it("honors a custom dbScanEnrichmentTimeoutMinutes (task value + 2 min ceiling)", () => {
      const t = synthWithContext({ dbScanEnrichmentTimeoutMinutes: 30 });
      const machines = t.findResources("AWS::StepFunctions::StateMachine");
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );
      // 30 min → task 1800 s, state-machine ceiling 32 min → 1920 s.
      expect(definition).toContain('"TimeoutSeconds":1800');
      expect(definition).toContain('"TimeoutSeconds":1920');
    });

    it("rejects a non-positive / non-numeric dbScanEnrichmentTimeoutMinutes at synth", () => {
      expect(() =>
        synthWithContext({ dbScanEnrichmentTimeoutMinutes: 0 }),
      ).toThrow(/dbScanEnrichmentTimeoutMinutes must be a positive number/);
      expect(() =>
        synthWithContext({ dbScanEnrichmentTimeoutMinutes: "abc" }),
      ).toThrow(/dbScanEnrichmentTimeoutMinutes must be a positive number/);
    });
  });

  describe("VPC Configuration — All Lambdas in VPC (security baseline)", () => {
    it("DbScanTriggerFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-scan-trigger$"),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("SourcesDocDeletionCleanupFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-doc-deletion-cleanup$"),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("SourcesDocIngestionTriggerFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-doc-ingestion-trigger$",
        ),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });
  });

  describe("Document task observability", () => {
    it("enables Container Insights on preprocessing so render memory is measurable", () => {
      const clusters = template.findResources("AWS::ECS::Cluster");
      const preprocessingCluster = Object.values(clusters).find((c: any) =>
        String(c.Properties?.ClusterName ?? "").includes(
          "sources-doc-preprocessing-cluster",
        ),
      ) as any;

      expect(preprocessingCluster).toBeDefined();
      expect(preprocessingCluster.Properties.ClusterSettings).toEqual(
        expect.arrayContaining([
          { Name: "containerInsights", Value: "enabled" },
        ]),
      );
    });

    it("enables Container Insights on the kg-build cluster so task memory is measurable", () => {
      // Without this, a task killed with no exit code leaves no memory data and
      // an OOM cannot be confirmed or ruled out.
      const clusters = template.findResources("AWS::ECS::Cluster");
      const kgBuildCluster = Object.values(clusters).find((c: any) =>
        String(c.Properties?.ClusterName ?? "").includes(
          "sources-doc-kg-build-cluster",
        ),
      ) as any;

      expect(kgBuildCluster).toBeDefined();
      expect(kgBuildCluster.Properties.ClusterSettings).toEqual(
        expect.arrayContaining([
          { Name: "containerInsights", Value: "enabled" },
        ]),
      );
    });

    it("sets DEPENDENCY_LOG_LEVEL on the kg-build container so graphrag INFO logs are retained", () => {
      // graphrag-toolkit logs via stdlib logging; its per-batch pipeline line
      // (num_workers, job_sizes) is INFO and is the only report of effective
      // write parallelism.
      const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
      const kgBuildTaskDef = Object.values(taskDefs).find((t: any) =>
        t.Properties?.ContainerDefinitions?.some((c: any) =>
          String(c.Name ?? "").includes("sources-doc-kg-build"),
        ),
      ) as any;

      expect(kgBuildTaskDef).toBeDefined();
      const container = kgBuildTaskDef.Properties.ContainerDefinitions.find(
        (c: any) => String(c.Name ?? "").includes("sources-doc-kg-build"),
      );
      expect(container.Environment).toEqual(
        expect.arrayContaining([
          { Name: "DEPENDENCY_LOG_LEVEL", Value: "INFO" },
        ]),
      );
    });
  });

  describe("Document ingestion — preprocessing task, trigger IAM, reaper delivery", () => {
    /**
     * The doc-ingestion definition as parsed ASL. CloudFormation tokens inside
     * the Fn::Join become "__TOKEN_<n>__" strings; ``resolve`` maps one back.
     */
    const docIngestion = () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const machine = Object.values(machines).find((m: any) =>
        String(m.Properties?.StateMachineName ?? "").includes(
          "sources-doc-ingestion-pipeline",
        ),
      ) as any;
      expect(machine).toBeDefined();
      const body = machine.Properties.DefinitionString;
      const parts: unknown[] = body["Fn::Join"] ? body["Fn::Join"][1] : [body];
      const tokens: unknown[] = [];
      const rendered = parts
        .map((p) =>
          typeof p === "string" ? p : `__TOKEN_${tokens.push(p) - 1}__`,
        )
        .join("");
      const resolve = (value: string): unknown => {
        const match = /^__TOKEN_(\d+)__$/.exec(value);
        return match ? tokens[Number(match[1])] : value;
      };
      return { states: JSON.parse(rendered).States, resolve };
    };

    it("passes the cross-account bucket and role to the preprocessing task", () => {
      // Without them the task lists the platform bucket in its entirety and
      // reports every namespace's staging output as the customer's documents.
      const { states } = docIngestion();
      const env =
        states.SourcesPreProcessing.Parameters.Overrides.ContainerOverrides[0]
          .Environment;
      expect(env).toEqual(
        expect.arrayContaining([
          { Name: "SOURCE_BUCKET_ARN", "Value.$": "$.source_bucket_arn_str" },
          { Name: "ROLE_ARN", "Value.$": "$.role_arn_str" },
        ]),
      );
    });

    it("runs preprocessing in private subnets, with no public IP, in the task security group", () => {
      const { states, resolve } = docIngestion();
      const network =
        states.SourcesPreProcessing.Parameters.NetworkConfiguration
          .AwsvpcConfiguration;
      const kgNetwork =
        states.SourcesKGBuild.Parameters.NetworkConfiguration
          .AwsvpcConfiguration;
      // CDK writes AssignPublicIp only as ENABLED (assignPublicIp: true); an
      // absent field is RunTask's default, DISABLED.
      expect(network.AssignPublicIp).not.toBe("ENABLED");
      const subnets = network.Subnets.map(resolve);
      expect(subnets.length).toBeGreaterThan(0);
      for (const subnet of subnets) {
        expect(JSON.stringify(subnet)).toMatch(/PrivateSubnet/);
      }
      expect(network.SecurityGroups.map(resolve)).toEqual(
        kgNetwork.SecurityGroups.map(resolve),
      );
    });

    it("retries preprocessing only on ECS launch errors, with the timeout on that state", () => {
      const { states } = docIngestion();
      const preprocessing = states.SourcesPreProcessing;
      expect(preprocessing.Retry).toEqual([
        expect.objectContaining({
          ErrorEquals: ["ECS.ServiceException", "ECS.AmazonECSException"],
        }),
      ]);
      expect(preprocessing.TimeoutSeconds).toBe(28800);
    });

    it("pins every ECS image built from source to linux/amd64", () => {
      // The template cannot show this: tests use the ECR images. An arm64 build
      // host otherwise produces an image the x86_64 task cannot exec.
      const source = fs.readFileSync(
        path.join(__dirname, "../../lib/stacks/services/sources-stack.ts"),
        "utf8",
      );
      const calls = source.split("ContainerImage.fromAsset(").slice(1);
      expect(calls.length).toBeGreaterThanOrEqual(3);
      for (const call of calls) {
        const options = call.slice(0, call.indexOf("})"));
        expect(options).toContain("platform: Platform.LINUX_AMD64");
      }
    });

    it("lets the preprocessing task publish custom metrics to COA/Sources only", () => {
      const taskDef = Object.values(
        template.findResources("AWS::ECS::TaskDefinition"),
      ).find((d) =>
        JSON.stringify(d.Properties?.Family ?? "").includes(
          "sources-doc-preprocessing",
        ),
      );
      expect(taskDef).toBeDefined();
      const roleId = taskDef!.Properties.TaskRoleArn["Fn::GetAtt"][0];
      const putMetricData = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p) => JSON.stringify(p.Properties.Roles).includes(roleId))
        .flatMap((p) => p.Properties.PolicyDocument.Statement)
        .filter((s: { Action: unknown }) =>
          [s.Action].flat().includes("cloudwatch:PutMetricData"),
        );
      expect(putMetricData).toEqual([
        expect.objectContaining({
          Effect: "Allow",
          Action: "cloudwatch:PutMetricData",
          Resource: "*",
          Condition: {
            StringEquals: { "cloudwatch:namespace": "COA/Sources" },
          },
        }),
      ]);
    });

    it("lets the trigger touch only the admission semaphore item of the sources table", () => {
      const functions = template.findResources("AWS::Lambda::Function");
      const trigger = Object.values(functions).find((f: any) =>
        /sources-doc-ingestion-trigger$/.test(
          String(f.Properties?.FunctionName ?? ""),
        ),
      ) as any;
      expect(trigger).toBeDefined();
      const roleId = trigger.Properties.Role["Fn::GetAtt"][0];
      const sourcesTableId = Object.keys(
        template.findResources("AWS::DynamoDB::Table"),
      ).find((id) => id.startsWith("SourcesTable"));
      expect(sourcesTableId).toBeDefined();

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) => JSON.stringify(p.Properties.Roles).includes(roleId))
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);
      const onSourcesTable = statements.filter((s: any) =>
        JSON.stringify(s.Resource).includes(sourcesTableId!),
      );

      // The semaphore grant, and the run-fenced source-item update (NS#
      // partitions only), pinned in "Document ingestion trigger IAM".
      expect(onSourcesTable).toHaveLength(2);
      const [grant] = onSourcesTable.filter((s: any) =>
        JSON.stringify(s.Condition ?? {}).includes("SYSTEM#DOC_INGESTION"),
      );
      expect([grant.Action].flat().sort()).toEqual([
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
      ]);
      expect(grant.Condition).toEqual({
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": ["SYSTEM#DOC_INGESTION"],
        },
      });
    });

    it("scopes the trigger to the semaphore key the Python code writes", () => {
      const constants = fs.readFileSync(
        path.join(
          __dirname,
          "../../../libs/common/src/coa_common/constants.py",
        ),
        "utf8",
      );
      const match = /DOC_INGESTION_SEMAPHORE_PK: str = "([^"]+)"/.exec(
        constants,
      );
      expect(match).not.toBeNull();
      expect(
        JSON.stringify(template.findResources("AWS::IAM::Policy")),
      ).toContain(`"dynamodb:LeadingKeys":["${match![1]}"]`);
    });

    it("routes reaper events it fails to handle to the failure queue", () => {
      // EventBridge invokes the reaper asynchronously. The target's DLQ only
      // catches failures to invoke it; an error the reaper raises is Lambda's
      // to retry and then route, through the function's on-failure destination.
      const queues = template.findResources("AWS::SQS::Queue");
      const failureQueueId = Object.entries(queues).find(([, q]: any) =>
        String(q.Properties?.QueueName ?? "").endsWith(
          "sources-reaper-failures",
        ),
      )?.[0];
      expect(failureQueueId).toBeDefined();

      const functions = template.findResources("AWS::Lambda::Function");
      const reaperId = Object.entries(functions).find(([, f]: any) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-scan-reaper",
        ),
      )?.[0];
      expect(reaperId).toBeDefined();

      template.hasResourceProperties("AWS::Lambda::EventInvokeConfig", {
        FunctionName: { Ref: reaperId },
        MaximumRetryAttempts: 2,
        MaximumEventAgeInSeconds: 21600,
        DestinationConfig: {
          OnFailure: {
            Destination: { "Fn::GetAtt": [failureQueueId, "Arn"] },
          },
        },
      });

      const rules = template.findResources("AWS::Events::Rule");
      const queuePolicy = Object.values(
        template.findResources("AWS::SQS::QueuePolicy"),
      ).find((p: any) =>
        JSON.stringify(p.Properties.Queues).includes(failureQueueId!),
      ) as any;
      expect(queuePolicy).toBeDefined();
      const policyText = JSON.stringify(
        queuePolicy.Properties.PolicyDocument.Statement,
      );
      for (const ruleId of ["DbScanReaperRule", "DocIngestionReaperRule"]) {
        const [logicalId, rule] = (Object.entries(rules).find(([id]) =>
          id.startsWith(ruleId),
        ) ?? []) as [string, any];
        expect(rule).toBeDefined();
        const [target] = rule.Properties.Targets;
        expect(target.DeadLetterConfig).toEqual({
          Arn: { "Fn::GetAtt": [failureQueueId, "Arn"] },
        });
        // No RetryPolicy: EventBridge's default (up to 24 hours of retries)
        // applies before an event goes to the dead-letter queue.
        expect(target.RetryPolicy).toBeUndefined();
        // EventBridge can write to the queue only for a rule its policy names.
        expect(policyText).toContain(`"Fn::GetAtt":["${logicalId}","Arn"]`);
      }

      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        AlarmName: Match.stringLikeRegexp("sources-reaper-failures$"),
        MetricName: "ApproximateNumberOfMessagesVisible",
        Threshold: 1,
      });
    });
  });

  describe("KG Build Task Role IAM Permissions", () => {
    it("Bedrock batch job actions are scoped to specific model ARNs, not wildcard", () => {
      const policies = template.findResources("AWS::IAM::Policy");
      const kgBuildPolicy = Object.values(policies).find((p: any) =>
        p.Properties?.PolicyDocument?.Statement?.some(
          (stmt: any) =>
            Array.isArray(stmt.Action) &&
            stmt.Action.includes("bedrock:CreateModelInvocationJob"),
        ),
      ) as any;

      expect(kgBuildPolicy).toBeDefined();
      const batchJobStatement =
        kgBuildPolicy.Properties.PolicyDocument.Statement.find(
          (stmt: any) =>
            Array.isArray(stmt.Action) &&
            stmt.Action.includes("bedrock:CreateModelInvocationJob"),
        );

      expect(batchJobStatement).toBeDefined();
      expect(batchJobStatement.Resource).not.toEqual(["*"]);
      const resourceStr = JSON.stringify(batchJobStatement.Resource);
      expect(resourceStr).toContain("foundation-model/*");
      expect(resourceStr).toContain("inference-profile/*");
      // CreateModelInvocationJob authorizes against the job resource it creates
      // too; omitting it fails every batch submit with AccessDenied. Batch
      // inference is the default ingestion path, so this ARN must stay.
      expect(resourceStr).toContain("model-invocation-job/*");
      // The job resource is account-scoped (the account segment is an
      // AWS::AccountId Ref), never the cross-account wildcard
      // `arn:aws:bedrock:*::model-invocation-job/*`.
      expect(resourceStr).not.toContain("*::model-invocation-job");
    });

    it("Bedrock InvokeModel is scoped to specific model ARNs", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "bedrock:InvokeModel",
              Resource: Match.arrayWith([
                Match.stringLikeRegexp("arn:aws:bedrock:.*:foundation-model/"),
              ]),
            }),
          ]),
        },
      });
    });

    it("Bedrock batch job actions include all required management operations", () => {
      const policies = template.findResources("AWS::IAM::Policy");
      const kgBuildPolicy = Object.values(policies).find((p: any) =>
        p.Properties?.PolicyDocument?.Statement?.some(
          (stmt: any) =>
            Array.isArray(stmt.Action) &&
            stmt.Action.includes("bedrock:CreateModelInvocationJob"),
        ),
      ) as any;

      expect(kgBuildPolicy).toBeDefined();
      const batchJobStatement =
        kgBuildPolicy.Properties.PolicyDocument.Statement.find(
          (stmt: any) =>
            Array.isArray(stmt.Action) &&
            stmt.Action.includes("bedrock:CreateModelInvocationJob"),
        );

      expect(batchJobStatement.Action).toEqual(
        expect.arrayContaining([
          "bedrock:CreateModelInvocationJob",
          "bedrock:GetModelInvocationJob",
          "bedrock:ListModelInvocationJobs",
          "bedrock:StopModelInvocationJob",
        ]),
      );
    });

    it("kg-build task role can publish guardrail metrics to COA/Guardrails", () => {
      // The screener emits decisions via PutMetricData (matching the task's
      // other custom metrics), so the task role needs this grant.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "cloudwatch:PutMetricData",
              Effect: "Allow",
              Resource: "*",
              Condition: {
                StringEquals: { "cloudwatch:namespace": "COA/Guardrails" },
              },
            }),
          ]),
        }),
      });
    });
  });

  describe("DB Enrichment Guardrail Wiring", () => {
    // Regression guard: the enrichment task ran UNGUARDED because
    // GUARDRAIL_SSM_PARAM was never set, so _resolve_guardrail_id() always
    // returned None and every Converse call went out without a guardrail.
    const enrichmentContainer = (): any => {
      const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
      const taskDef = Object.values(taskDefs).find((t: any) =>
        JSON.stringify(t.Properties?.Family ?? "").includes(
          "sources-db-enrichment-agent",
        ),
      ) as any;
      expect(taskDef).toBeDefined();
      return taskDef.Properties.ContainerDefinitions[0];
    };

    it("sets GUARDRAIL_SSM_PARAM on the enrichment container", () => {
      const env = enrichmentContainer().Environment as Array<{
        Name: string;
        Value: unknown;
      }>;
      const param = env.find((e) => e.Name === "GUARDRAIL_SSM_PARAM");
      expect(param).toBeDefined();
      expect(JSON.stringify(param!.Value)).toContain(
        "/bedrock/retrieval-guardrail-id",
      );
    });

    it("grants the enrichment task role bedrock:ApplyGuardrail", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: Match.objectLike({
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "bedrock:ApplyGuardrail",
              Resource: Match.stringLikeRegexp("arn:aws:bedrock:.*guardrail/"),
            }),
          ]),
        }),
      });
    });

    it("grants the enrichment task role ssm:GetParameter on that exact param", () => {
      // Scoped to the one param, not the whole prefix — ApplyGuardrail is
      // useless without the id, and a wildcard here would leak every param.
      const policies = template.findResources("AWS::IAM::Policy");
      const statements = Object.values(policies).flatMap(
        (p: any) => p.Properties?.PolicyDocument?.Statement ?? [],
      );
      const ssmReads = statements.filter(
        (s: any) => s.Action === "ssm:GetParameter",
      );
      const guardrailRead = ssmReads.find((s: any) =>
        JSON.stringify(s.Resource).includes("/bedrock/retrieval-guardrail-id"),
      );
      expect(guardrailRead).toBeDefined();
      expect(JSON.stringify(guardrailRead.Resource)).not.toContain("*");
    });
  });

  describe("Guarded ECS task defs carry the deployment region", () => {
    // Regression guard: both task defs shipped with GUARDRAIL_SSM_PARAM /
    // RETRIEVAL_GUARDRAIL_ID but no region env var. ECS injects none, so
    // resolve_region() fell back to us-east-1 and ApplyGuardrail was DENIED
    // by the region-scoped IAM policy in every non-us-east-1 deployment —
    // graph_build screening then failed OPEN.
    const containerFor = (family: string): { Environment?: unknown[] } => {
      const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
      const taskDef = Object.values(taskDefs).find((t) =>
        JSON.stringify(
          (t as { Properties?: { Family?: unknown } }).Properties?.Family ?? "",
        ).includes(family),
      ) as {
        Properties: { ContainerDefinitions: { Environment?: unknown[] }[] };
      };
      expect(taskDef).toBeDefined();
      return taskDef.Properties.ContainerDefinitions[0];
    };

    for (const family of [
      "sources-db-enrichment-agent",
      "sources-doc-preprocessing",
      "sources-doc-kg-build",
    ]) {
      it(`${family} sets AWS_DEFAULT_REGION and BEDROCK_REGION to the stack region`, () => {
        const env = (containerFor(family).Environment ?? []) as {
          Name: string;
          Value: unknown;
        }[];
        for (const name of ["AWS_DEFAULT_REGION", "BEDROCK_REGION"]) {
          const entry = env.find((e) => e.Name === name);
          expect(entry).toBeDefined();
          expect(entry!.Value).toEqual({ Ref: "AWS::Region" });
        }
      });
    }

    it("retries preprocessing only when ECS cannot launch or monitor the task", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );
      const preprocessing = definition.match(
        /"SourcesPreProcessing":\{.*?"Retry":\[(.*?)\],"Catch"/,
      );
      expect(preprocessing).not.toBeNull();
      expect(preprocessing![1]).toContain("ECS.ServiceException");
      expect(preprocessing![1]).toContain("ECS.AmazonECSException");
      expect(preprocessing![1]).not.toContain("States.ALL");
    });
  });

  describe("Bedrock model IDs from deploy config", () => {
    const renderWithModels = (models: {
      bedrockChatModelId?: string;
      visionModelId?: string;
      bedrockEmbedModelId?: string;
      bedrockEmbedDimensions?: number;
    }) => {
      const app = new cdk.App({ context: TEST_CONTEXT });
      const network = new NetworkStack(app, "MdlNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "MdlStorage", {
        network,
        env: TEST_ENV,
      });
      return Template.fromStack(
        new SourcesStack(app, "MdlSources", {
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
          ...models,
        }),
      );
    };

    const envOf = (t: Template, fnNamePattern: RegExp) => {
      const fn = Object.values(t.findResources("AWS::Lambda::Function")).find(
        (f) => fnNamePattern.test(String(f.Properties?.FunctionName ?? "")),
      );
      return (fn?.Properties?.Environment?.Variables ?? {}) as Record<
        string,
        string
      >;
    };

    it("builds the doc-ingestion inference-profile ARN from the configured chat model", () => {
      // An inlined `us.` profile assembled an ARN that does not exist outside
      // the US, and the trigger passes this string on to the KG-build container.
      const t = renderWithModels({
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      });
      const env = envOf(
        t,
        /sources-doc-trigger|documents-trigger|doc.*trigger/i,
      );
      expect(JSON.stringify(env.BEDROCK_MODEL_ARN)).toContain(
        "inference-profile/jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      );
    });

    it("sets the PDF vision model from deployment config", () => {
      const t = renderWithModels({
        visionModelId: "jp.anthropic.claude-sonnet-4-6",
      });
      const taskDefs = Object.values(
        t.findResources("AWS::ECS::TaskDefinition"),
      );
      const preprocessing = taskDefs
        .flatMap((d) => d.Properties?.ContainerDefinitions ?? [])
        .find((container: { Environment?: Array<{ Name: string }> }) =>
          (container.Environment ?? []).some(
            (entry) => entry.Name === "VISION_MODEL_ID",
          ),
        ) as
        | { Environment?: Array<{ Name: string; Value: unknown }> }
        | undefined;
      const visionModel = (preprocessing?.Environment ?? []).find(
        (entry) => entry.Name === "VISION_MODEL_ID",
      );
      expect(visionModel?.Value).toBe("jp.anthropic.claude-sonnet-4-6");
    });

    /** Resources of every bedrock:InvokeModel statement on the preprocessing task role. */
    const preprocessingInvokeResources = (t: Template): unknown[][] => {
      const taskDefs = t.findResources("AWS::ECS::TaskDefinition");
      const taskDef = Object.values(taskDefs).find((d) =>
        JSON.stringify(d.Properties?.Family ?? "").includes(
          "sources-doc-preprocessing",
        ),
      );
      expect(taskDef).toBeDefined();
      const roleId = taskDef!.Properties.TaskRoleArn["Fn::GetAtt"][0];
      return Object.values(t.findResources("AWS::IAM::Policy"))
        .filter((p) => JSON.stringify(p.Properties.Roles).includes(roleId))
        .flatMap((p) => p.Properties.PolicyDocument.Statement)
        .filter((s: { Action: unknown }) =>
          [s.Action].flat().includes("bedrock:InvokeModel"),
        )
        .map((s: { Resource: unknown }) => [s.Resource].flat());
    };

    it("scopes the preprocessing InvokeModel grant to the default vision model", () => {
      expect(DEFAULT_VISION_MODEL_ID).toBe(
        "global.anthropic.claude-sonnet-5-5",
      );
      expect(preprocessingInvokeResources(renderWithModels({}))).toEqual([
        [
          "arn:aws:bedrock:us-east-1:123456789012:inference-profile/global.anthropic.claude-sonnet-5-5",
          "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5-5",
        ],
      ]);
    });

    it("scopes the preprocessing InvokeModel grant to a configured vision profile", () => {
      // A us. profile, because the test stacks deploy to us-east-1 and synth
      // rejects a profile that region cannot invoke.
      const t = renderWithModels({
        visionModelId: "us.anthropic.claude-sonnet-4-6",
      });
      expect(preprocessingInvokeResources(t)).toEqual([
        [
          "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-6",
          "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6",
        ],
      ]);
    });

    it("scopes the preprocessing InvokeModel grant to a configured bare model id", () => {
      const t = renderWithModels({
        visionModelId: "anthropic.claude-sonnet-5-5",
      });
      expect(preprocessingInvokeResources(t)).toEqual([
        [
          "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
        ],
      ]);
    });

    it("grants the preprocessing task no Bedrock model wildcard", () => {
      for (const resources of preprocessingInvokeResources(template)) {
        for (const arn of resources) {
          expect(JSON.stringify(arn)).not.toMatch(/\/\*"$/);
        }
      }
    });

    it("sets the embedding model on the KG-build container so it stops using the Python default", () => {
      const t = renderWithModels({
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockEmbedDimensions: 512,
      });
      const taskDefs = Object.values(
        t.findResources("AWS::ECS::TaskDefinition"),
      );
      const envs = taskDefs.flatMap((d) =>
        (d.Properties?.ContainerDefinitions ?? []).map(
          (c: { Environment?: Array<{ Name: string; Value: unknown }> }) =>
            c.Environment ?? [],
        ),
      );
      const kgEnv = envs.find((e) =>
        e.some((v: { Name: string }) => v.Name === "BEDROCK_EMBED_MODEL_ID"),
      );
      expect(kgEnv).toBeDefined();
      const byName = Object.fromEntries(
        kgEnv!.map((v: { Name: string; Value: unknown }) => [v.Name, v.Value]),
      );
      expect(byName.BEDROCK_EMBED_MODEL_ID).toBe("cohere.embed-v4:0");
      expect(byName.BEDROCK_EMBED_DIMENSIONS).toBe("512");
    });

    it("uses a foundation-model ARN (empty account) for a bare in-region model id", () => {
      // Bare ids are explicitly supported (some models publish geo profiles for
      // only a subset of regions). A foundation model is AWS-owned, so its ARN
      // has NO account field — building an inference-profile ARN for it yields a
      // resource that does not exist and fails at extraction time.
      const t = renderWithModels({
        bedrockChatModelId: "anthropic.claude-haiku-4-5-20251001-v1:0",
      });
      const env = envOf(
        t,
        /sources-doc-trigger|documents-trigger|doc.*trigger/i,
      );
      const arn = JSON.stringify(env.BEDROCK_MODEL_ARN);
      expect(arn).toContain(
        "foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0",
      );
      expect(arn).not.toContain("inference-profile");
      // Empty account segment: ...:bedrock:<region>::foundation-model/...
      expect(arn).toContain("::foundation-model/");
    });

    it("defaults to the shared us. profile when no config is supplied", () => {
      const t = renderWithModels({});
      const env = envOf(
        t,
        /sources-doc-trigger|documents-trigger|doc.*trigger/i,
      );
      expect(JSON.stringify(env.BEDROCK_MODEL_ARN)).toContain(
        "inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0",
      );
    });
  });

  describe("Ingestion concurrency — the settings that actually bind", () => {
    /** Reads the env of one container by a marker variable only it defines. */
    const envOf = (marker: string): Record<string, string> => {
      const defs = template.findResources("AWS::ECS::TaskDefinition");
      for (const def of Object.values(defs)) {
        const container = (def as any).Properties.ContainerDefinitions[0];
        const env: Array<{ Name: string; Value: string }> =
          container.Environment ?? [];
        if (env.some((e) => e.Name === marker)) {
          return Object.fromEntries(env.map((e) => [e.Name, e.Value]));
        }
      }
      throw new Error(`no task definition defines ${marker}`);
    };

    it("defaults vision page reads to 25 at once", () => {
      // One ingestion at 60 could exceed a default tokens-per-minute quota, and
      // doc_ingestion_max_concurrency lets two run at once.
      const env = envOf("VISION_CONCURRENCY");
      expect(env.VISION_CONCURRENCY).toBe("25");
    });

    it("sets extraction threads-per-worker, not just workers", () => {
      // Extraction concurrency is workers x threads-per-worker; unset threads
      // fall back to the toolkit default of 4.
      const env = envOf("EXTRACTION_NUM_WORKERS");
      expect(env.EXTRACTION_NUM_THREADS_PER_WORKER).toBeDefined();
      const concurrency =
        Number(env.EXTRACTION_NUM_WORKERS) *
        Number(env.EXTRACTION_NUM_THREADS_PER_WORKER);
      expect(concurrency).toBeGreaterThanOrEqual(64);
    });

    it("keeps AOSS bulk writes small enough to stay under the circuit breaker", () => {
      // Faster extraction pushes proportionally harder on these writes; the
      // toolkit default of 25 tripped a 429 circuit_breaking_exception at low OCU.
      const env = envOf("EXTRACTION_NUM_WORKERS");
      expect(Number(env.BUILD_BATCH_WRITE_SIZE)).toBeLessThanOrEqual(10);
    });

    it("sets the vision model on the task definition, not per execution", () => {
      // A caller-supplied model id would bypass the deployment's configuration.
      const env = envOf("VISION_CONCURRENCY");
      expect(env.VISION_MODEL_ID).toBeDefined();
      // A literal, not a Step Functions placeholder resolved per execution.
      expect(env.VISION_MODEL_ID).not.toMatch(/States\.|\$\./);
    });

    it("does not let the state machine override the vision model", () => {
      // PDF_TEXT_EXTRACTION is a per-source choice and does come from the input.
      const states = JSON.stringify(
        template.findResources("AWS::StepFunctions::StateMachine"),
      );
      expect(states).not.toContain("extraction_config.vision_model_id");
      expect(states).toContain("extraction_config.pdf_text_extraction");
    });

    it("leaves the per-page output ceiling unset so the code's default applies", () => {
      // The default lives with _VISION_MAX_TOKENS; a copy here would drift.
      const env = envOf("VISION_CONCURRENCY");
      expect(env.VISION_MAX_TOKENS).toBeUndefined();
    });

    it("bounds cumulative vision output retained for one PDF", () => {
      const env = envOf("VISION_CONCURRENCY");
      expect(env.VISION_MAX_OUTPUT_BYTES_PER_PDF).toBe(
        String(128 * 1024 * 1024),
      );
    });

    it("bounds active document workflows before ECS tasks are launched", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-doc-ingestion-trigger$",
        ),
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
            INGESTION_QUEUE_URL: Match.anyValue(),
            MAX_ACTIVE_EXECUTIONS: "2",
            ADMISSION_RETRY_DELAY_SECONDS: "60",
          }),
        },
      });
    });

    const triggerStatements = (): any[] =>
      Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((res: any) =>
          JSON.stringify(res.Properties.Roles).includes(
            "SourcesDocIngestionTriggerFn",
          ),
        )
        .flatMap((res: any) => res.Properties.PolicyDocument.Statement);

    it("can reconcile leaked admission slots against execution state", () => {
      const describes = triggerStatements().some(
        (st) =>
          st.Effect === "Allow" &&
          [st.Action].flat().includes("states:DescribeExecution"),
      );
      expect(describes).toBe(true);
    });

    it("lets the trigger re-send a deferred message to the ingestion queue", () => {
      // Without it every deferral fails with AccessDenied and the message
      // goes to the DLQ instead of waiting for capacity.
      const [queueId] = Object.keys(
        template.findResources("AWS::SQS::Queue"),
      ).filter((id) => id.startsWith("SourcesDocIngestionQueue"));
      expect(queueId).toBeDefined();
      const sendsToQueue = triggerStatements().some(
        (st) =>
          st.Effect === "Allow" &&
          [st.Action].flat().includes("sqs:SendMessage") &&
          JSON.stringify(st.Resource).includes(queueId),
      );
      expect(sendsToQueue).toBe(true);
    });

    it("alarms when slot reconciliation keeps failing", () => {
      // Each deferral is a fresh message, so neither queue age nor the DLQ
      // shows ingestion stalled behind slots it cannot check.
      template.hasResourceProperties("AWS::Logs::MetricFilter", {
        FilterPattern: Match.stringLikeRegexp(
          "ingestion_slot_reconciliation_failed",
        ),
        MetricTransformations: [
          Match.objectLike({
            MetricName: "DocIngestionSlotReconciliationFailed",
          }),
        ],
      });
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        MetricName: "DocIngestionSlotReconciliationFailed",
        EvaluationPeriods: 3,
        DatapointsToAlarm: 3,
        TreatMissingData: "notBreaching",
      });
    });
  });

  describe("vision_max_tokens context override", () => {
    // Only ever set to go LOWER: Bedrock rejects a maxTokens above the model's own
    // limit, so a visionModelId with a smaller output ceiling needs this lowered to
    // match.
    const envWithContext = (
      context: Record<string, unknown>,
      marker = "VISION_CONCURRENCY",
    ): Record<string, string> => {
      const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
      const network = new NetworkStack(app, "CtxNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "CtxStorage", {
        network,
        env: TEST_ENV,
      });
      const ctxTemplate = Template.fromStack(
        new SourcesStack(app, "CtxSources", {
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
        }),
      );
      const defs = ctxTemplate.findResources("AWS::ECS::TaskDefinition");
      for (const def of Object.values(defs)) {
        const container = (def as any).Properties.ContainerDefinitions[0];
        const env: Array<{ Name: string; Value: string }> =
          container.Environment ?? [];
        if (env.some((e) => e.Name === marker)) {
          return Object.fromEntries(env.map((e) => [e.Name, e.Value]));
        }
      }
      throw new Error(`no task definition defines ${marker}`);
    };

    it("reaches the preprocessing task when set", () => {
      const env = envWithContext({ vision_max_tokens: 8192 });
      expect(env.VISION_MAX_TOKENS).toBe("8192");
    });

    it("is stringified, since a number would fail the ECS env contract", () => {
      const env = envWithContext({ vision_max_tokens: 8192 });
      expect(typeof env.VISION_MAX_TOKENS).toBe("string");
    });

    it("stringifies numeric concurrency context values", () => {
      const context = {
        vision_concurrency: 20,
        extraction_num_threads_per_worker: 8,
      };
      const env = envWithContext(context);
      const kgEnv = envWithContext(context, "EXTRACTION_NUM_WORKERS");
      expect(env.VISION_CONCURRENCY).toBe("20");
      expect(kgEnv.EXTRACTION_NUM_THREADS_PER_WORKER).toBe("8");
    });

    it("lets vision_concurrency raise the default", () => {
      const env = envWithContext({ vision_concurrency: 60 });
      expect(env.VISION_CONCURRENCY).toBe("60");
    });

    it("supports an operator override for the cumulative PDF output budget", () => {
      const env = envWithContext({ vision_max_output_mb_per_pdf: 32 });
      expect(env.VISION_MAX_OUTPUT_BYTES_PER_PDF).toBe(
        String(32 * 1024 * 1024),
      );
    });

    it.each([
      ["vision_concurrency", 0],
      ["vision_max_tokens", -1],
      ["vision_page_limit", 0],
      ["vision_max_output_mb_per_pdf", 0],
      ["doc_ingestion_max_concurrency", 0],
      ["extraction_num_threads_per_worker", "many"],
    ])(
      "rejects invalid %s at synth instead of changing its meaning",
      (key, value) => {
        expect(() => envWithContext({ [key]: value })).toThrow(
          `${key} must be a positive integer`,
        );
      },
    );

    it.each([
      ["vision_max_tokens", 128000],
      ["vision_concurrency", 256],
    ])(
      "rejects %s above the %d the preprocessing task accepts",
      (key, maximum) => {
        // The task validates these when it imports, before it can report an
        // error on the source, so a larger value would fail every run.
        expect(() => envWithContext({ [key]: maximum + 1 })).toThrow(
          `${key} must be at most ${maximum}`,
        );
        expect(() => envWithContext({ [key]: maximum })).not.toThrow();
      },
    );
  });

  describe("Preprocessing bucket authorization IAM", () => {
    // A caller-named bucket is authorized by its owner-set `{prefix}.namespace`
    // tag, checked in application code. IAM carries the part code cannot: an
    // explicit Deny on the platform's own buckets, which are knowable at synth.
    const preprocessingStatements = (): any[] => {
      const policies = template.findResources("AWS::IAM::Policy");
      const out: any[] = [];
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("PreProcessing")) continue;
        out.push(...((res as any).Properties?.PolicyDocument?.Statement ?? []));
      }
      return out;
    };

    it("grants s3:GetBucketTagging so the authorizing tag can be read", () => {
      const acts = preprocessingStatements()
        .filter((st) => st.Effect === "Allow")
        .flatMap((st) => (Array.isArray(st.Action) ? st.Action : [st.Action]));
      expect(acts).toContain("s3:GetBucketTagging");
    });

    it("grants deletion of prior staging snapshots", () => {
      const acts = preprocessingStatements()
        .filter((st) => st.Effect === "Allow")
        .flatMap((st) => (Array.isArray(st.Action) ? st.Action : [st.Action]));
      expect(acts).toContain("s3:DeleteObject*");
    });

    it("denies the platform's own buckets outright", () => {
      const deny = preprocessingStatements().find(
        (st) => st.Effect === "Deny" && st.Sid === "DenyPlatformOwnedBuckets",
      );
      expect(deny).toBeDefined();
      const acts = Array.isArray(deny.Action) ? deny.Action : [deny.Action];
      expect(acts).toContain("s3:GetObject");
      expect(acts).toContain("s3:ListBucket");
      // Three buckets, each as bucket ARN plus /* for its objects.
      expect(deny.Resource).toHaveLength(6);
    });

    it("grants sources-api s3:GetBucketTagging for the registration check", () => {
      // Registration verifies the tag up front so the customer is told at create
      // time rather than by a failed scan. sources-api reads no customer object
      // data: its only s3:GetObject is the narrowly-scoped re-scan backup metadata
      // read (`rescan-backup/*`, system-written table/column forms) that the
      // tables API needs for the diff panel. Any GetObject NOT scoped to
      // rescan-backup, such as a broad grant or one over `raw/*`, must fail.
      const policies = template.findResources("AWS::IAM::Policy");
      let sawTagRead = false;
      let sawCustomerObjectRead = false;
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("SourcesApi")) continue;
        for (const st of (res as any).Properties?.PolicyDocument?.Statement ??
          []) {
          if (st.Effect !== "Allow") continue;
          const acts = Array.isArray(st.Action) ? st.Action : [st.Action];
          if (acts.includes("s3:GetBucketTagging")) sawTagRead = true;
          if (acts.includes("s3:GetObject")) {
            // Allow only the system-written re-scan backup blob; anything else is
            // a customer-object read this role must not have.
            const resStr = JSON.stringify(st.Resource ?? "");
            if (!resStr.includes("rescan-backup")) sawCustomerObjectRead = true;
          }
        }
      }
      expect(sawTagRead).toBe(true);
      expect(sawCustomerObjectRead).toBe(false);
    });

    it("denies the same actions it allows, GetBucketTagging included", () => {
      const policies = template.findResources("AWS::IAM::Policy");
      let deny: any;
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("PreProcessing")) continue;
        for (const st of (res as any).Properties?.PolicyDocument?.Statement ??
          []) {
          if (st.Sid === "DenyPlatformOwnedBuckets") deny = st;
        }
      }
      expect(deny).toBeDefined();
      const acts = Array.isArray(deny.Action) ? deny.Action : [deny.Action];
      // A Deny narrower than the Allow it guards lets a future action escape it.
      expect(acts).toEqual(
        expect.arrayContaining([
          "s3:GetObject",
          "s3:GetObjectTagging",
          "s3:ListBucket",
          "s3:GetBucketTagging",
        ]),
      );
    });

    it("does NOT deny the sources data bucket, which uploads depend on", () => {
      const deny = preprocessingStatements().find(
        (st) => st.Effect === "Deny" && st.Sid === "DenyPlatformOwnedBuckets",
      );
      const rendered = JSON.stringify(deny.Resource);
      expect(rendered).not.toContain("SourcesDataBucket");
    });
  });

  describe("Preprocessing Textract IAM", () => {
    // The table-extraction path (enable_table_extraction) calls
    // textract:AnalyzeDocument; the scanned-PDF path calls DetectDocumentText.
    // The preprocessing role must grant BOTH or the tables path fails at runtime
    // with AccessDeniedException (unit tests mock the Textract client and cannot
    // catch a missing IAM grant — only this template assertion does).
    it("grants the preprocessing role textract:AnalyzeDocument and DetectDocumentText", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Effect: "Allow",
              Action: Match.arrayWith([
                "textract:DetectDocumentText",
                "textract:AnalyzeDocument",
              ]),
            }),
          ]),
        },
      });
    });
  });

  describe("Recurring rescan scheduling", () => {
    it("creates a dedicated EventBridge schedule group", () => {
      template.hasResourceProperties("AWS::Scheduler::ScheduleGroup", {
        Name: Match.stringLikeRegexp("sources-rescan"),
      });
    });

    it("creates a scheduler execution role assumed by scheduler.amazonaws.com", () => {
      template.hasResourceProperties("AWS::IAM::Role", {
        AssumeRolePolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "sts:AssumeRole",
              Principal: { Service: "scheduler.amazonaws.com" },
            }),
          ]),
        },
      });
    });
  });

  describe("Scan pipeline (Step Functions)", () => {
    it("passes the no-drift reviewNeeded signal into the enrichment task env", () => {
      // The enrichment ECS task reads RESCAN_REVIEW_NEEDED to choose the terminal
      // status: a re-scan with no drift (and no carried-forward orphaned tables)
      // returns to APPROVED instead of RESCAN_REVIEW. It is wired from discovery's
      // result. DbDiscovery is a LambdaInvoke without payloadResponseOnly, so the
      // signal is under the Lambda envelope at $.discoveryResult.Payload.reviewNeeded;
      // reading it off $.discoveryResult directly fails the scan at runtime. The
      // container override lives inside the state machine DefinitionString, so
      // assert against that.
      const stateMachines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definitions = JSON.stringify(stateMachines);
      expect(definitions).toContain("RESCAN_REVIEW_NEEDED");
      expect(definitions).toContain("$.discoveryResult.Payload.reviewNeeded");
    });
  });

  describe("Recurring rescan scheduling IAM", () => {
    it("grants the API Lambda scoped schedule-management + PassRole permissions", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ManageRescanSchedules",
              Action: Match.arrayWith([
                "scheduler:CreateSchedule",
                "scheduler:UpdateSchedule",
                "scheduler:DeleteSchedule",
                "scheduler:GetSchedule",
              ]),
            }),
            Match.objectLike({
              Sid: "PassRescanSchedulerRole",
              Action: "iam:PassRole",
              Condition: {
                StringEquals: {
                  "iam:PassedToService": "scheduler.amazonaws.com",
                },
              },
            }),
          ]),
        },
      });
    });

    it("wires the schedule env vars onto the Sources API Lambda", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            RESCAN_SCHEDULE_GROUP: Match.anyValue(),
            RESCAN_TARGET_ARN: Match.anyValue(),
            RESCAN_SCHEDULE_ROLE_ARN: Match.anyValue(),
          }),
        },
      });
    });
  });

  describe("Event-driven rescan (Glue changes)", () => {
    it("creates the Glue-event queue and DLQ, both encrypted at rest", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-queue"),
        SqsManagedSseEnabled: true,
      });
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-dlq"),
        SqsManagedSseEnabled: true,
      });
    });

    it("allows EventBridge to send to the queue, scoped to this account", () => {
      template.hasResourceProperties("AWS::SQS::QueuePolicy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "AllowEventBridgeSend",
              Action: "sqs:SendMessage",
              Principal: { Service: "events.amazonaws.com" },
              Condition: {
                StringEquals: { "aws:SourceAccount": Match.anyValue() },
              },
            }),
          ]),
        },
      });
    });

    // The account check alone admitted any EventBridge rule anyone in the
    // account created, and the consumer takes the source ids from the message.
    // Bound to this deployment's re-scan rules on the default bus, the same
    // pattern the API Lambda is allowed to create rules under.
    it("accepts sends only from this deployment's Glue re-scan rules", () => {
      const statements = Object.values(
        template.findResources("AWS::SQS::QueuePolicy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const send = statements.filter((s) => s.Sid === "AllowEventBridgeSend");
      expect(send).toHaveLength(1);
      const condition = send[0].Condition;
      expect(condition.StringEquals).toEqual({
        "aws:SourceAccount": "123456789012",
      });
      const sourceArn = JSON.stringify(condition.ArnLike?.["aws:SourceArn"]);
      expect(sourceArn).toContain(":events:us-east-1:123456789012:rule/");
      expect(sourceArn).toMatch(/glue-rescan-\*/);
      // Default bus: `rule/<name>`, never `rule/<bus>/<name>`.
      expect(sourceArn).not.toMatch(/rule\/[^"]*\/[^"]*glue-rescan/);
    });

    it("binds the queue policy to the same rule ARNs the API Lambda may create", () => {
      const queueStatements = Object.values(
        template.findResources("AWS::SQS::QueuePolicy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const iamStatements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const send = queueStatements.find(
        (s) => s.Sid === "AllowEventBridgeSend",
      );
      const manage = iamStatements.find(
        (s) => s.Sid === "ManageGlueEventRules",
      );
      expect(send.Condition.ArnLike["aws:SourceArn"]).toEqual(manage.Resource);
    });

    it("creates the consumer Lambda with an SQS event source", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        Handler: "coa_sources.database.glue_event_rescan_handler.handler",
      });
    });

    // The handler returns per-message failures. Without this the whole batch is
    // treated as succeeded, so one bad message is deleted along with the nine
    // good ones and the DLQ never sees it.
    it("reports partial batch failures so a single bad message is retried alone", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        BatchSize: 10,
      });
    });

    // Each message can start a scan, so unbounded fan-out races the status lock.
    it("caps consumer concurrency like the other scan-triggering queues", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        ScalingConfig: { MaximumConcurrency: 5 },
      });
    });

    // Every other queue and Lambda in the stack is monitored; these were not.
    it("alarms on the consumer and its DLQ", () => {
      const names = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).map((a) =>
        String(
          (a as { Properties?: { AlarmName?: string } }).Properties
            ?.AlarmName ?? "",
        ),
      );
      for (const needle of [
        "glue-event-rescan-Fault-Count",
        "glue-event-rescan-Throttled-Count",
        "glue-event-dlq-DLQ-Queue-Message-Count",
      ]) {
        expect(names.some((n) => n.includes(needle))).toBe(true);
      }
    });

    // 6x the consumer's 30s timeout, so a redrive cannot race a still-running
    // invocation.
    it("sets the queue visibility timeout to 6x the consumer timeout", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-queue"),
        VisibilityTimeout: 180,
      });
    });

    // Without it the scan ran and then api_response raised, so every event
    // re-scan logged a failure while having succeeded. Found on a live deploy.
    it("gives the consumer Lambda ALLOWED_ORIGIN so api_response can build a response", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        Environment: {
          Variables: Match.objectLike({ ALLOWED_ORIGIN: Match.anyValue() }),
        },
      });
    });

    // The shared re-scan path snapshots the namespace language before taking
    // the lock. Without the table name and a read grant every EVENT re-scan
    // fails before it starts.
    it("lets the consumer Lambda read the namespace language with GetItem only", () => {
      const fns = template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        },
      });
      const [fn] = Object.values(fns) as Array<{
        Properties: {
          Role: { "Fn::GetAtt": [string, string] };
          Environment: { Variables: Record<string, unknown> };
        };
      }>;
      expect(
        fn.Properties.Environment.Variables.NAMESPACES_TABLE,
      ).toBeDefined();
      const roleId = fn.Properties.Role["Fn::GetAtt"][0];
      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p) =>
          JSON.stringify(
            (p as { Properties: { Roles: unknown } }).Properties.Roles,
          ).includes(roleId),
        )
        .flatMap(
          (p) =>
            (
              p as {
                Properties: {
                  PolicyDocument: { Statement: Array<Record<string, unknown>> };
                };
              }
            ).Properties.PolicyDocument.Statement,
        );
      const read = statements.find((st) => st.Sid === "ReadNamespaceLanguage");
      expect(read).toBeDefined();
      expect(read?.Action).toBe("dynamodb:GetItem");
    });

    it("grants the API Lambda scoped Glue-event rule management", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ManageGlueEventRules",
              Action: Match.arrayWith([
                "events:PutRule",
                "events:PutTargets",
                "events:DeleteRule",
                "events:RemoveTargets",
                "events:DescribeRule",
              ]),
            }),
          ]),
        },
      });
    });

    it("wires the Glue-event env vars onto the Sources API Lambda", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            GLUE_EVENT_QUEUE_ARN: Match.anyValue(),
            GLUE_EVENT_RULE_PREFIX: Match.anyValue(),
          }),
        },
      });
    });

    it("lets the consumer and the delete worker remove an orphaned trigger", () => {
      const policies = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ) as any[];
      const fnNamed = (suffix: string): any => {
        const fn = Object.values(
          template.findResources("AWS::Lambda::Function"),
        ).find((f: any) =>
          String(f.Properties?.FunctionName ?? "").endsWith(suffix),
        );
        expect(fn).toBeDefined();
        return fn;
      };
      const statementsOf = (fn: any): any[] => {
        const roleId = fn.Properties.Role["Fn::GetAtt"][0];
        return policies
          .filter((p) => p.Properties.Roles?.some((r: any) => r.Ref === roleId))
          .flatMap((p) => p.Properties.PolicyDocument.Statement);
      };
      const manage = policies
        .flatMap((p) => p.Properties.PolicyDocument.Statement)
        .find((st: any) => st.Sid === "ManageGlueEventRules");
      expect(manage).toBeDefined();

      for (const suffix of [
        "sources-glue-event-rescan",
        "sources-delete-worker",
      ]) {
        const fn = fnNamed(suffix);
        expect(
          fn.Properties.Environment.Variables.GLUE_EVENT_RULE_PREFIX,
        ).toBeDefined();
        const remove = statementsOf(fn).find(
          (st) => st.Sid === "RemoveGlueEventRules",
        );
        expect(remove?.Action).toEqual([
          "events:DeleteRule",
          "events:RemoveTargets",
        ]);
        expect(remove?.Resource).toEqual(manage.Resource);
      }

      const worker = fnNamed("sources-delete-worker");
      expect(
        worker.Properties.Environment.Variables.RESCAN_SCHEDULE_GROUP,
      ).toBeDefined();
      const del = statementsOf(worker).find(
        (st) => st.Sid === "DeleteRescanSchedules",
      );
      expect(del?.Action).toBe("scheduler:DeleteSchedule");
      expect(JSON.stringify(del?.Resource)).toContain("sources-rescan/*");
    });
  });

  describe("Source Deletion Worker (async database-source delete)", () => {
    it("gives the delete queue a visibility timeout above the worker timeout", () => {
      // 16 min > the worker's 15 min. Lower would let SQS redeliver a message
      // whose cleanup is still running, duplicating the teardown mid-flight.
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-queue$"),
        VisibilityTimeout: 960,
        SqsManagedSseEnabled: true,
      });
    });

    it("creates a DLQ with 14-day retention and a 3-attempt redrive policy", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-dlq$"),
        MessageRetentionPeriod: 14 * 24 * 60 * 60,
        SqsManagedSseEnabled: true,
      });
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-queue$"),
        RedrivePolicy: Match.objectLike({ maxReceiveCount: 3 }),
      });
    });

    it("creates the worker with the 15-minute timeout the API cannot give it, ARM64, in VPC", () => {
      // The reason the worker exists: sources-api is capped at 30s and DataZone
      // asset teardown scales with table count.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 900,
        Handler: "coa_sources.api.source_deletion_worker.handler",
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("reports partial batch failures so one stuck source does not redrive its siblings", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        BatchSize: 1,
      });
    });

    it("gives the API the queue URL so it hands off instead of deleting inline", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-api$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({
            SOURCE_DELETE_QUEUE_URL: Match.anyValue(),
          }),
        }),
      });
    });

    it("gives the worker every table its cleanup touches", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
            SOURCE_SCAN_JOBS_TABLE: Match.anyValue(),
            NAMESPACES_TABLE: Match.anyValue(),
            PROJECT_ACCESS_ROLE_ARN: Match.anyValue(),
          }),
        }),
      });
    });

    it("gives the worker RESOURCE_PREFIX so it derives catalog names itself instead of trusting the message", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({ RESOURCE_PREFIX: "coa-dev-" }),
        }),
      });
    });

    it("alarms the delete queue + DLQ so an orphaned teardown pages, not accumulates silently", () => {
      // monitorQueueWithDlq adds a DLQ max-size alarm dimensioned by the DLQ
      // QueueName. Assert at least one CloudWatch alarm references the
      // sources-delete-dlq — without it a failed async delete piles into the DLQ
      // for 14 days with no signal.
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      const referencesDeleteDlq = Object.values(alarms).some((alarm) =>
        JSON.stringify(alarm).includes("sources-delete-dlq"),
      );
      expect(referencesDeleteDlq).toBe(true);
    });
  });
  /**
   * The reserved `{prefix}-{env}-datasource-access-*` name is the WHOLE bound on
   * which roles COA will assume — the three grants above carry no account
   * restriction on purpose — so a COA-internal role named under it would be
   * assumable by the discovery role, the enrichment task, the sources API and the
   * Databricks connector alike.
   *
   * The mechanism that enforces it app-wide lives in
   * `infra/test/aspects/reserved-role-prefix.test.ts`; this is the same property
   * read off the real synthesised template, which is where a regression appears.
   */
  describe("No COA-internal role falls under the reserved prefix", () => {
    it("names no role in this template under coa-dev-datasource-access-", () => {
      const roles = Object.values(template.findResources("AWS::IAM::Role")).map(
        (r) =>
          `${String(r.Properties?.Path ?? "/")}${String(r.Properties?.RoleName ?? "")}`.replace(
            /^\//,
            "",
          ),
      );
      expect(roles.length).toBeGreaterThan(0);
      for (const role of roles) {
        expect(role.startsWith("coa-dev-datasource-access-")).toBe(false);
      }
    });
  });

  /**
   * The rendered Amazon States Language of one state machine, by name.
   * DefinitionString renders as Fn::Join of literal JSON fragments and tokens
   * (table names, ARNs) that sit inside JSON strings, so replacing each token
   * with a placeholder leaves parseable JSON. Tests check named states rather
   * than substrings, which would pass while one state lost its condition.
   */
  interface AslState {
    readonly Type?: string;
    readonly Parameters?: Record<string, unknown>;
    readonly Next?: string;
    readonly End?: boolean;
    readonly Default?: string;
    readonly Choices?: Record<string, unknown>[];
    readonly Catch?: { ErrorEquals: string[]; Next: string }[];
    readonly Retry?: {
      ErrorEquals: string[];
      IntervalSeconds?: number;
      MaxAttempts?: number;
      BackoffRate?: number;
    }[];
    readonly Error?: string;
    readonly Cause?: string;
  }
  interface AslDefinition {
    readonly StartAt: string;
    readonly States: Record<string, AslState>;
  }
  const aslOf = (machineName: string): AslDefinition => {
    const machines = template.findResources("AWS::StepFunctions::StateMachine");
    const match = Object.values(machines).find((m) =>
      String(m.Properties?.StateMachineName ?? "").endsWith(machineName),
    );
    expect(match).toBeDefined();
    const definition = match!.Properties.DefinitionString;
    const json =
      typeof definition === "string"
        ? definition
        : (definition["Fn::Join"][1] as unknown[])
            .map((part) => (typeof part === "string" ? part : "TOKEN"))
            .join("");
    return JSON.parse(json);
  };
  const aslStatesOf = (machineName: string): Record<string, AslState> =>
    aslOf(machineName).States;
  /** Names of the DynamoDB tasks of one state machine. */
  const dynamoStatesOf = (machineName: string): string[] =>
    Object.entries(aslStatesOf(machineName))
      // The partition in the task ARN is a token, so match after it.
      .filter(([, s]) => JSON.stringify(s).includes(":states:::dynamodb:"))
      .map(([name]) => name)
      .sort();

  describe("Document ingestion trigger IAM", () => {
    interface PolicyStatement {
      readonly Action: string | string[];
      readonly Resource: unknown;
      readonly Condition?: unknown;
    }
    const triggerStatements = (): PolicyStatement[] => {
      const policies = template.findResources("AWS::IAM::Policy");
      const policy = Object.entries(policies).find(([id]) =>
        id.startsWith("SourcesDocIngestionTriggerFnServiceRoleDefaultPolicy"),
      );
      expect(policy).toBeDefined();
      return policy![1].Properties.PolicyDocument.Statement;
    };
    const actionsOf = (s: PolicyStatement): string[] =>
      Array.isArray(s.Action) ? s.Action : [s.Action];
    const sourcesTableLogicalId = (): string => {
      const tables = template.findResources("AWS::DynamoDB::Table");
      const id = Object.keys(tables).find((k) => k.startsWith("SourcesTable"));
      expect(id).toBeDefined();
      return id!;
    };

    it("may update only the sources table item, not its indexes", () => {
      // The trigger also reads the namespace item (ReadNamespaceLanguage,
      // GetItem only); this test pins the sources-table write.
      // The admission semaphore grant (SYSTEM#DOC_INGESTION) is pinned in
      // "Document ingestion — preprocessing task, trigger IAM, reaper delivery".
      const updates = triggerStatements().filter(
        (s) =>
          actionsOf(s).some(
            (a) => a.startsWith("dynamodb:") && a !== "dynamodb:GetItem",
          ) &&
          !JSON.stringify(s.Condition ?? {}).includes("SYSTEM#DOC_INGESTION"),
      );
      expect(updates).toHaveLength(1);
      expect(actionsOf(updates[0])).toEqual(["dynamodb:UpdateItem"]);
      expect(updates[0].Resource).toEqual({
        "Fn::GetAtt": [sourcesTableLogicalId(), "Arn"],
      });
      expect(updates[0].Condition).toEqual({
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["NS#*"] },
      });
    });

    it("may stop only executions of the ingestion state machine", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const machineId = (name: string): string => {
        const id = Object.keys(machines).find((k) =>
          String(machines[k].Properties?.StateMachineName ?? "").endsWith(name),
        );
        expect(id).toBeDefined();
        return id!;
      };
      const stops = triggerStatements().filter((s) =>
        actionsOf(s).includes("states:StopExecution"),
      );
      expect(stops).toHaveLength(1);
      expect(actionsOf(stops[0])).toEqual(["states:StopExecution"]);
      // Rendered as arn:<partition>:states:<region>:<account>:execution:<machine name>:*,
      // the machine name split out of the ingestion machine's own ARN.
      const resource = JSON.stringify(stops[0].Resource);
      expect(resource).toContain(":execution:");
      expect(resource).toContain(
        `{"Ref":"${machineId("sources-doc-ingestion-pipeline")}"}`,
      );
      expect(resource).not.toContain(
        machineId("sources-doc-deletion-pipeline"),
      );
    });

    it("keeps StartExecution on the ingestion state machine and adds nothing broader", () => {
      const all = triggerStatements().flatMap(actionsOf);
      expect(all).toContain("states:StartExecution");
      for (const action of all) {
        expect(action).not.toMatch(/\*$/);
      }
    });

    it("tells the trigger which table holds the source item", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-doc-ingestion-trigger$",
        ),
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: { Ref: sourcesTableLogicalId() },
          }),
        },
      });
    });
  });

  describe("Document ingestion dead-letter recovery", () => {
    const logicalId = (type: string, prefix: string): string => {
      const id = Object.keys(template.findResources(type)).find((k) =>
        k.startsWith(prefix),
      );
      expect(id).toBeDefined();
      return id!;
    };
    const recoveryStatements = (): any[] =>
      Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((res: any) =>
          JSON.stringify(res.Properties.Roles).includes(
            "DocIngestionDlqRecoveryFn",
          ),
        )
        .flatMap((res: any) => res.Properties.PolicyDocument.Statement);

    it("gives a message the poller missed back within minutes, several times", () => {
      // Each poller miss counts as a receive and hides the message for the
      // whole visibility timeout; 3 misses 15 minutes apart stranded sources.
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-doc-ingestion-queue$"),
        VisibilityTimeout: 180,
        RedrivePolicy: Match.objectLike({ maxReceiveCount: 10 }),
      });
    });

    it("runs outside the VPC within the DLQ's visibility timeout", () => {
      const fns = template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: Match.stringLikeRegexp(
            ".*sources-doc-ingestion-dlq-recovery$",
          ),
        },
      });
      const [fn] = Object.values(fns);
      expect(fn).toBeDefined();
      expect(fn.Properties.VpcConfig).toBeUndefined();
      expect(fn.Properties).toMatchObject({
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Handler: "index.handler",
        Timeout: 25,
        Environment: {
          Variables: {
            DOC_INGESTION_QUEUE_URL: {
              Ref: logicalId("AWS::SQS::Queue", "SourcesDocIngestionQueue"),
            },
            SOURCES_TABLE: {
              Ref: logicalId("AWS::DynamoDB::Table", "SourcesTable"),
            },
          },
        },
      });
    });

    it("reads the ingestion DLQ one message at a time", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        EventSourceArn: {
          "Fn::GetAtt": [
            logicalId("AWS::SQS::Queue", "SourcesDocIngestionDLQ"),
            "Arn",
          ],
        },
        FunctionName: {
          Ref: logicalId("AWS::Lambda::Function", "DocIngestionDlqRecoveryFn"),
        },
        BatchSize: 1,
      });
    });

    it("may redrive to the ingestion queue and update only source items", () => {
      const queueId = logicalId("AWS::SQS::Queue", "SourcesDocIngestionQueue");
      const statements = recoveryStatements();
      expect(
        statements.some(
          (st) =>
            [st.Action].flat().includes("sqs:SendMessage") &&
            JSON.stringify(st.Resource).includes(queueId),
        ),
      ).toBe(true);
      const ddb = statements.filter((st) =>
        [st.Action].flat().some((a: string) => a.startsWith("dynamodb:")),
      );
      expect(ddb).toHaveLength(1);
      expect(ddb[0]).toMatchObject({
        Action: "dynamodb:UpdateItem",
        Resource: {
          "Fn::GetAtt": [
            logicalId("AWS::DynamoDB::Table", "SourcesTable"),
            "Arn",
          ],
        },
        Condition: {
          "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["NS#*"] },
        },
      });
    });

    it("alarms on the function's faults", () => {
      const fnRef = JSON.stringify({
        Ref: logicalId("AWS::Lambda::Function", "DocIngestionDlqRecoveryFn"),
      });
      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).filter((a: any) => JSON.stringify(a.Properties).includes(fnRef));
      expect(
        alarms.some((a: any) =>
          JSON.stringify(a.Properties).includes('"Errors"'),
        ),
      ).toBe(true);
    });
  });

  /**
   * Deletion writes carry their own fence: each DELETE attempt owns a
   * deletionRunId, and the workflow's
   * writes land only for that attempt.
   */
  describe("Document deletion fence", () => {
    const deletion = () => aslStatesOf("sources-doc-deletion-pipeline");

    it.each(["DocUpdateStatusDeleteFailed", "SourcesDocDeleteDdbRecord"])(
      "%s writes only for the same deletion attempt",
      (stateName) => {
        const params = deletion()[stateName].Parameters!;
        expect(params.ConditionExpression).toBe(
          "#s = :deleting AND #dr = :delete_run",
        );
        expect(params.ExpressionAttributeNames).toMatchObject({
          "#s": "status",
          "#dr": "deletionRunId",
        });
        expect(params.ExpressionAttributeValues).toMatchObject({
          ":deleting": { S: "DELETING" },
          ":delete_run": { "S.$": "$.deletion_run_id" },
        });
      },
    );

    it("does not apply the ingestion run fence to deletion writes", () => {
      // DELETING removes currentRunId, so a run-fenced DELETE_FAILED write
      // could never land and a failed deletion would stay DELETING.
      const failed = deletion().DocUpdateStatusDeleteFailed.Parameters!;
      expect(String(failed.ConditionExpression)).not.toContain("#r = :r");
    });
  });

  /**
   * Run identity and write fences. Every write the ingestion workflow makes
   * to the source item is
   * conditional on the run, so a superseded, cancelled or deleted run changes
   * nothing.
   */
  describe("Document ingestion run fence", () => {
    const RUN_FENCE = "#r = :r AND #g = :g AND #c = :none";
    const RUN_FENCE_NAMES = {
      "#r": "currentRunId",
      "#g": "ingestionGeneration",
      "#c": "cancellationState",
    };
    const ingestion = () => aslStatesOf("sources-doc-ingestion-pipeline");

    it.each(["DocUpdateStatusIngesting", "DocUpdateStatusFailed"])(
      "%s writes only under the run fence",
      (stateName) => {
        const params = ingestion()[stateName].Parameters!;
        expect(String(params.ConditionExpression)).toContain(RUN_FENCE);
        expect(params.ExpressionAttributeNames).toMatchObject(RUN_FENCE_NAMES);
        expect(params.ExpressionAttributeValues).toMatchObject({
          ":r": { "S.$": "$.run_id" },
          ":g": { "N.$": "States.Format('{}', $.ingestion_generation)" },
          ":none": { S: "NONE" },
        });
      },
    );

    it("lets only a run that has not started enter SCANNING", () => {
      const params = ingestion().DocUpdateStatusIngesting.Parameters!;
      expect(params.ConditionExpression).toBe(
        `${RUN_FENCE} AND #s = :expected`,
      );
      expect(params.ExpressionAttributeValues).toMatchObject({
        ":expected": { S: "REGISTERED" },
      });
    });

    it("does not overwrite a successful commit when the task acknowledgement is lost", () => {
      const params = ingestion().DocUpdateStatusFailed.Parameters!;
      expect(params.ConditionExpression).toBe(
        `${RUN_FENCE} AND (attribute_not_exists(#committed) OR #committed <> :r) AND (attribute_exists(PK) AND #s <> :s)`,
      );
      expect(params.ExpressionAttributeNames).toMatchObject({
        "#committed": "committedRunId",
      });
      expect(params.ExpressionAttributeValues).toMatchObject({
        ":r": { "S.$": "$.run_id" },
      });
    });

    it("never retries a refused condition when recording SCAN_FAILED", () => {
      // The full retry policy is pinned under "Document Ingestion State
      // Machine — failure reason"; a refused run fence is not retried either.
      const retry = ingestion().DocUpdateStatusFailed.Retry;
      expect(retry?.[0]).toEqual({
        ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
        MaxAttempts: 0,
      });
      expect(ingestion().DocUpdateStatusIngesting.Retry).toBeUndefined();
    });

    it("fences every DynamoDB write in the ingestion workflow", () => {
      // A DynamoDB task added later without the fence fails here. The
      // partition in the task ARN is a token, so match after it.
      const writes = Object.entries(ingestion()).filter(([, s]) =>
        JSON.stringify(s).includes(":states:::dynamodb:"),
      );
      // COMPLETED is the KG task's commit and the preprocessing task writes
      // its own summary under the fence (preprocessing/handler.py), so the
      // workflow has two writes.
      expect(writes.length).toBe(2);
      for (const [, state] of writes) {
        expect(String(state.Parameters!.ConditionExpression)).toContain(
          RUN_FENCE,
        );
      }
    });

    it("leaves COMPLETED to the KG build task's commit", () => {
      // The task commits the run itself: COMPLETED is set in the same fenced
      // update as committedRunId, so the workflow writes no COMPLETED and
      // ends with the task.
      const states = ingestion();
      expect(states.DocUpdateStatusCompleted).toBeUndefined();
      expect(states.SourcesKGBuild.End).toBe(true);
      expect(states.SourcesKGBuild.Next).toBeUndefined();
      expect(JSON.stringify(states)).not.toContain('"COMPLETED"');
      // A failed task still reaches the fenced SCAN_FAILED write.
      expect(states.SourcesKGBuild.Catch).toEqual([
        expect.objectContaining({
          ErrorEquals: ["States.ALL"],
          Next: "DocUpdateStatusFailed",
        }),
      ]);
    });

    it("hands the run identity to the preprocessing task", () => {
      const params = ingestion().SourcesPreProcessing.Parameters as {
        Overrides: {
          ContainerOverrides: { Environment: { Name: string }[] }[];
        };
      };
      const env = params.Overrides.ContainerOverrides[0].Environment;
      expect(env).toEqual(
        expect.arrayContaining([
          { Name: "RUN_ID", "Value.$": "$.run_id" },
          {
            Name: "INGESTION_GENERATION",
            "Value.$": "States.Format('{}', $.ingestion_generation)",
          },
        ]),
      );
    });

    it("hands the KG build task the run's own staging prefix", () => {
      const pass = ingestion().SourcesStagingPrefix as {
        Parameters?: Record<string, unknown>;
      };
      expect(pass.Parameters).toEqual({
        "staging_prefix.$":
          "States.Format('{}/staging/{}/{}/', $.namespace_id, $.doc_source_id, $.run_id)",
      });
    });

    it("hands the run identity to the KG build task", () => {
      const params = ingestion().SourcesKGBuild.Parameters as {
        Overrides: {
          ContainerOverrides: { Environment: { Name: string }[] }[];
        };
      };
      const env = params.Overrides.ContainerOverrides[0].Environment;
      expect(env).toEqual(
        expect.arrayContaining([
          { Name: "RUN_ID", "Value.$": "$.run_id" },
          {
            Name: "INGESTION_GENERATION",
            "Value.$": "States.Format('{}', $.ingestion_generation)",
          },
        ]),
      );
    });
  });

  /**
   * Run cleanup workflow for a stop:
   * wait, delete the run's graph rows and verify, delete the run's staging,
   * then SCAN_STOPPED. Every source write goes through the fenced cleanup
   * Lambda, and every way the workflow can end without success ends the
   * source STOP_FAILED.
   */
  describe("Document run cleanup workflow", () => {
    const CLEANUP = "sources-doc-run-cleanup";
    interface PolicyStatement {
      readonly Action: string | string[];
      readonly Resource: unknown;
      readonly Effect?: string;
    }
    const statementsOf = (policyPrefix: string): PolicyStatement[] => {
      const policies = template.findResources("AWS::IAM::Policy");
      return Object.entries(policies)
        .filter(([id]) => id.startsWith(policyPrefix))
        .flatMap(([, p]) => p.Properties.PolicyDocument.Statement);
    };
    const actionsOf = (s: PolicyStatement): string[] =>
      Array.isArray(s.Action) ? s.Action : [s.Action];
    const logicalIdOf = (type: string, predicate: (r: any) => boolean) => {
      const resources = template.findResources(type);
      const id = Object.keys(resources).find((k) => predicate(resources[k]));
      expect(id).toBeDefined();
      return id!;
    };
    const machineId = (name: string) =>
      logicalIdOf("AWS::StepFunctions::StateMachine", (m) =>
        String(m.Properties?.StateMachineName ?? "").endsWith(name),
      );

    it("waits, cleans the graph, deletes staging, then finalizes, in that order", () => {
      const asl = aslOf(CLEANUP);
      expect(asl.StartAt).toBe("DocRunCleanupQuiescence");
      const states = asl.States;
      expect(states.DocRunCleanupQuiescence).toMatchObject({
        Type: "Wait",
        Seconds: 300,
        Next: "SourcesDocRunGraphCleanup",
      });
      expect(states.SourcesDocRunGraphCleanup.Next).toBe(
        "SourcesDocRunDeleteStaging",
      );
      expect(states.SourcesDocRunDeleteStaging.Next).toBe(
        "SourcesDocRunFinalizeStop",
      );
      expect(states.SourcesDocRunFinalizeStop.End).toBe(true);
    });

    it("runs the run-scoped graph cleanup module for the stopped run only", () => {
      const params = aslStatesOf(CLEANUP).SourcesDocRunGraphCleanup
        .Parameters as unknown as {
        Overrides: {
          ContainerOverrides: {
            Command: string[];
            Environment: Record<string, string>[];
          }[];
        };
      };
      const override = params.Overrides.ContainerOverrides[0];
      expect(override.Command).toEqual([
        "python",
        "-m",
        "coa_sources.documents.kg_build.run_graph_cleanup",
      ]);
      expect(override.Environment).toEqual(
        expect.arrayContaining([
          { Name: "CLEANUP_RUN_ID", "Value.$": "$.run_id" },
          { Name: "DOC_SOURCE_ID", "Value.$": "$.doc_source_id" },
        ]),
      );
      // RUN_JOB: the workflow waits for the task, so a failed verification fails the step.
      expect(
        JSON.stringify(aslStatesOf(CLEANUP).SourcesDocRunGraphCleanup),
      ).toContain("ecs:runTask.sync");
    });

    it("sends each cleanup step the run, generation and attempt it is fenced on", () => {
      for (const [state, action] of [
        ["SourcesDocRunDeleteStaging", "delete_staging"],
        ["SourcesDocRunFinalizeStop", "finalize_stop"],
        ["SourcesDocRunRecordStopFailed", "fail_stop"],
      ]) {
        const payload = (
          aslStatesOf(CLEANUP)[state].Parameters as Record<string, any>
        ).Payload;
        expect(payload).toMatchObject({
          action,
          "run_id.$": "$.run_id",
          "ingestion_generation.$": "$.ingestion_generation",
          "cleanup_attempt.$": "$.cleanup_attempt",
        });
      }
    });

    it("retries a staging prefix that refills for longer than a preprocessing invocation", () => {
      const retry = aslStatesOf(CLEANUP).SourcesDocRunDeleteStaging.Retry!;
      const staging = retry.findIndex((r) =>
        r.ErrorEquals.includes("StagingNotEmptyError"),
      );
      const catchAll = retry.findIndex((r) =>
        r.ErrorEquals.includes("States.ALL"),
      );
      // Step Functions uses the first matching retrier.
      expect(staging).toBeGreaterThanOrEqual(0);
      expect(staging).toBeLessThan(catchAll);
      expect(retry[staging]).toMatchObject({
        ErrorEquals: ["StagingNotEmptyError"],
        IntervalSeconds: 60,
        BackoffRate: 2,
        MaxAttempts: 5,
      });
      // 60 + 120 + 240 + 480 + 960 s between the attempts: past the
      // preprocessing Lambda's 15-minute timeout.
      expect(retry[retry.length - 1].ErrorEquals).toEqual(["States.ALL"]);
    });

    it("records STOP_FAILED from every step that can fail", () => {
      const states = aslStatesOf(CLEANUP);
      for (const state of [
        "SourcesDocRunGraphCleanup",
        "SourcesDocRunDeleteStaging",
        "SourcesDocRunFinalizeStop",
      ]) {
        expect(states[state].Catch).toEqual([
          expect.objectContaining({
            ErrorEquals: ["States.ALL"],
            Next: "SourcesDocRunRecordStopFailed",
          }),
        ]);
      }
      expect(states.SourcesDocRunRecordStopFailed.Next).toBe(
        "DocRunCleanupFailed",
      );
      expect(states.DocRunCleanupFailed.Type).toBe("Fail");
    });

    it("writes the source only through the fenced cleanup Lambda", () => {
      expect(dynamoStatesOf(CLEANUP)).toEqual([]);
    });

    it("reaps every cleanup that closes without success", () => {
      template.hasResourceProperties("AWS::Events::Rule", {
        EventPattern: {
          source: ["aws.states"],
          "detail-type": ["Step Functions Execution Status Change"],
          detail: {
            stateMachineArn: [{ Ref: machineId(CLEANUP) }],
            status: ["TIMED_OUT", "ABORTED", "FAILED"],
          },
        },
        Targets: [
          Match.objectLike({
            Arn: {
              "Fn::GetAtt": [
                logicalIdOf("AWS::Lambda::Function", (f) =>
                  String(f.Properties?.FunctionName ?? "").endsWith(
                    "sources-doc-run-cleanup",
                  ),
                ),
                "Arn",
              ],
            },
          }),
        ],
      });
    });

    it("keeps reaper events it could not process in a dead-letter queue", () => {
      const dlq = logicalIdOf("AWS::SQS::Queue", (q) =>
        String(q.Properties?.QueueName ?? "").endsWith(
          "sources-doc-run-cleanup-reaper-dlq",
        ),
      );
      template.hasResourceProperties("AWS::Events::Rule", {
        Targets: [
          Match.objectLike({
            DeadLetterConfig: { Arn: { "Fn::GetAtt": [dlq, "Arn"] } },
            RetryPolicy: Match.objectLike({ MaximumRetryAttempts: 4 }),
          }),
        ],
      });
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-doc-run-cleanup$"),
        DeadLetterConfig: { TargetArn: { "Fn::GetAtt": [dlq, "Arn"] } },
      });
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        MetricName: "ApproximateNumberOfMessagesVisible",
        Dimensions: [
          { Name: "QueueName", Value: { "Fn::GetAtt": [dlq, "QueueName"] } },
        ],
        Threshold: 1,
      });
    });

    it("lets the cleanup Lambda read and update only the source item and delete only staging", () => {
      const statements = statementsOf(
        "SourcesDocRunCleanupFnServiceRoleDefaultPolicy",
      );
      const ddb = statements.filter((s) =>
        actionsOf(s).some((a) => a.startsWith("dynamodb:")),
      );
      expect(ddb).toHaveLength(1);
      expect(actionsOf(ddb[0]).sort()).toEqual([
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
      ]);
      expect(JSON.stringify(ddb[0].Resource)).not.toContain("/index/");
      const deletes = statements.filter((s) =>
        actionsOf(s).some((a) => a.startsWith("s3:DeleteObject")),
      );
      expect(deletes).toHaveLength(1);
      // The sources-data bucket is versioned and the cleanup removes every
      // version and delete marker under the run's staging prefix, so it needs
      // DeleteObjectVersion as well as DeleteObject.
      expect(actionsOf(deletes[0]).sort()).toEqual([
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
      ]);
      // Exactly one object ARN, pinned to UUID namespace and run segments, not
      // any key with a "staging" segment, nor a source's pre-run flat staging.
      // Asserting the single resource and its exact suffix catches a second,
      // broader resource (e.g. bucketArn/*) added to the same statement.
      const uuid = "????????-????-????-????-????????????";
      const deleteResources = Array.isArray(deletes[0].Resource)
        ? deletes[0].Resource
        : [deletes[0].Resource];
      expect(deleteResources).toHaveLength(1);
      // arnForObjects renders as Fn::Join ["", [<bucket ARN>, "/<suffix>"]];
      // assert the suffix tail exactly, so a broader object pattern would fail.
      const deleteJoinParts = (deleteResources[0] as any)["Fn::Join"][1];
      expect(deleteJoinParts[deleteJoinParts.length - 1]).toBe(
        `/${uuid}/staging/*/${uuid}/*`,
      );
      // No object reads; listing only under staging prefixes. Version listing
      // (ListBucketVersions) is needed because the bucket is versioned and the
      // cleanup enumerates versions to delete them.
      expect(statements.flatMap(actionsOf)).not.toContain("s3:GetObject*");
      const lists = statements.filter((s) =>
        actionsOf(s).some((a) => a.startsWith("s3:ListBucket")),
      );
      expect(lists).toHaveLength(1);
      expect(actionsOf(lists[0]).sort()).toEqual([
        "s3:ListBucket",
        "s3:ListBucketVersions",
      ]);
      expect((lists[0] as any).Condition).toEqual({
        StringLike: {
          "s3:prefix": ["????????-????-????-????-????????????/staging/*"],
        },
      });
    });

    it("lets the sources API stop only ingestion executions and start only the cleanup", () => {
      const statements = statementsOf("SourcesApiFnServiceRoleDefaultPolicy");
      const stops = statements.filter((s) =>
        actionsOf(s).includes("states:StopExecution"),
      );
      expect(stops).toHaveLength(1);
      expect(actionsOf(stops[0])).toEqual(["states:StopExecution"]);
      const stopResource = JSON.stringify(stops[0].Resource);
      expect(stopResource).toContain(":execution:");
      expect(stopResource).toContain(
        `{"Ref":"${machineId("sources-doc-ingestion-pipeline")}"}`,
      );
      const starts = statements.filter((s) =>
        actionsOf(s).includes("states:StartExecution"),
      );
      const startTargets = JSON.stringify(starts.map((s) => s.Resource));
      expect(startTargets).toContain(`"Ref":"${machineId(CLEANUP)}"`);
      expect(
        statements.flatMap(actionsOf).filter((a) => a.startsWith("states:")),
      ).not.toContain("states:ListExecutions");
      const describes = statements.filter((s) =>
        actionsOf(s).includes("states:DescribeExecution"),
      );
      expect(describes).toHaveLength(1);
      const describeResource = JSON.stringify(describes[0].Resource);
      expect(describeResource).toContain(":execution:");
      expect(describeResource).toContain(`{"Ref":"${machineId(CLEANUP)}"}`);
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            RUN_CLEANUP_STATE_MACHINE_ARN: { Ref: machineId(CLEANUP) },
          }),
        },
      });
    });

    it.each([
      ["RunCleanupFailed", "Sum", 1],
      ["StopFailed", "Sum", 1],
      ["StopToQuiescentSeconds", "p95", 1800],
      ["RunCleanupStartFailed", "Sum", 1],
      ["StopFinalizeFailed", "Sum", 1],
    ])("alarms on %s", (metricName, statistic, threshold) => {
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        MetricName: metricName,
        Namespace: "COA/Sources",
        ExtendedStatistic: statistic === "p95" ? "p95" : Match.absent(),
        Threshold: threshold,
        TreatMissingData: "notBreaching",
      });
    });

    it("bounds the graph step below the state machine timeout", () => {
      expect(
        (aslStatesOf(CLEANUP).SourcesDocRunGraphCleanup as Record<string, any>)
          .TimeoutSeconds,
      ).toBe(90 * 60);
    });

    it("times the execution out only after every state's own worst case", () => {
      // A state that times out is caught and records STOP_FAILED. An execution
      // that timed out first would leave the ECS delete running while a
      // retried stop starts another one.
      const asl = aslOf(CLEANUP) as unknown as {
        TimeoutSeconds: number;
        States: Record<
          string,
          AslState & { TimeoutSeconds?: number; Seconds?: number }
        >;
      };
      const functions = template.findResources("AWS::Lambda::Function");
      const fn = Object.values(functions).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith(CLEANUP),
      );
      const fnTimeout = Number(fn!.Properties.Timeout);
      // Service errors of the call that starts the work: only their waits count.
      const startOnly = (errors: string[]) =>
        errors.every((e) => e.startsWith("ECS.") || e.startsWith("Lambda."));
      const worstCase = (state: AslState, attempt: number) =>
        (state.Retry ?? []).reduce((total, r) => {
          let wait = r.IntervalSeconds ?? 1;
          for (let i = 0; i < (r.MaxAttempts ?? 3); i++) {
            total += wait + (startOnly(r.ErrorEquals) ? 0 : attempt);
            wait *= r.BackoffRate ?? 2;
          }
          return total;
        }, attempt);
      const s = asl.States;
      const total =
        s.DocRunCleanupQuiescence.Seconds! +
        worstCase(
          s.SourcesDocRunGraphCleanup,
          s.SourcesDocRunGraphCleanup.TimeoutSeconds!,
        ) +
        worstCase(s.SourcesDocRunDeleteStaging, fnTimeout) +
        worstCase(s.SourcesDocRunFinalizeStop, fnTimeout) +
        worstCase(s.SourcesDocRunRecordStopFailed, fnTimeout);
      // 2 x 90 min for the graph task alone is past the old 2 h bound.
      expect(total).toBeGreaterThan(3 * 3600);
      expect(asl.TimeoutSeconds).toBeGreaterThan(total);
    });

    it("alarms on cleanups that time out or are aborted, which no catch sees", () => {
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      const alarm = Object.values(alarms).find((a) =>
        String(a.Properties?.AlarmName ?? "").endsWith(
          "sources-run-cleanup-timed-out-or-aborted",
        ),
      );
      expect(alarm).toBeDefined();
      const metricNames = (alarm!.Properties.Metrics as any[])
        .filter((m) => m.MetricStat)
        .map((m) => m.MetricStat.Metric.MetricName)
        .sort();
      expect(metricNames).toEqual(["ExecutionsAborted", "ExecutionsTimedOut"]);
    });

    it("alarms on fenced write rejections summed over the writers", () => {
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      const fenced = Object.values(alarms).find((a) =>
        String(a.Properties?.AlarmName ?? "").endsWith(
          "sources-fenced-write-rejected",
        ),
      );
      expect(fenced).toBeDefined();
      const writers = (fenced!.Properties.Metrics as any[])
        .filter((m) => m.MetricStat)
        .map((m) => m.MetricStat.Metric.Dimensions[0].Value)
        .sort();
      expect(writers).toEqual(["RunCleanup", "StopApi", "kg_build"]);
    });

    it("counts the KG build task's rejected fenced writes from its log line", () => {
      template.hasResourceProperties("AWS::Logs::MetricFilter", {
        FilterPattern: '{ $.event = "fenced_write_rejected" }',
        MetricTransformations: [
          Match.objectLike({
            MetricName: "FencedWriteRejected",
            MetricNamespace: "COA/Sources",
            Dimensions: [{ Key: "Writer", Value: "$.writer" }],
          }),
        ],
      });
    });

    it("refuses a quiescence wait that the stopped task could outlast", () => {
      const app = new cdk.App({
        context: { ...TEST_CONTEXT, docRunCleanupQuiescenceSeconds: 60 },
      });
      const network = new NetworkStack(app, "TestNetworkQ", { env: TEST_ENV });
      const storage = new StorageStack(app, "TestStorageQ", {
        network,
        env: TEST_ENV,
      });
      expect(
        () =>
          new SourcesStack(app, "TestSourcesQ", {
            network,
            storage,
            allowedOrigin: "https://test.example.com",
            env: TEST_ENV,
          }),
      ).toThrow(/docRunCleanupQuiescenceSeconds must be an integer above 90/);
    });
  });
});

/**
 * Catalog-name uniqueness is a security invariant for the Databricks sub-type: one
 * connector Lambda serves every Databricks source and resolves which warehouse and
 * which credential secret to use from the Athena catalog name it was invoked under,
 * so two sources aliasing to one name alias to one credential.
 *
 * `build_catalog_name` truncates to 41 characters AFTER concatenation, so the digest
 * is what gets cut — only 2 hex digits survive at a 36-character sanitised prefix
 * and none at 38. Its own unit tests cannot catch this, because the prefix is a
 * DEPLOYMENT parameter rather than an input, which is why the check is at synth.
 */
describe("Athena catalog-name prefix budget", () => {
  /** Synthesise the sources stack under a given prefix/env, returning its warnings. */
  const synth = (context: Record<string, unknown>): string[] => {
    const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
    const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
    const storage = new StorageStack(app, "TestStorage", {
      network,
      env: TEST_ENV,
    });
    const stack = new SourcesStack(app, "TestSources", {
      network,
      storage,
      env: TEST_ENV,
    });
    // Annotations land as construct metadata; `Annotations.fromStack` is the
    // assertion-library view of them and is what distinguishes "warned" from
    // "threw" — the whole point of the two thresholds below.
    return Annotations.fromStack(stack)
      .findWarning("*", Match.anyValue())
      .map((w) => String(w.entry.data));
  };

  const digestWarnings = (context: Record<string, unknown>): string[] =>
    synth(context).filter((message) =>
      message.includes("Sanitised resource prefix"),
    );

  it("is silent for the default prefix", () => {
    // `coa` + `dev` sanitises to `coadev` — 6 characters, whole digest intact.
    expect(digestWarnings({})).toEqual([]);
  });

  // 22, not 19. `build_catalog_name` prepends its second `ds_` only when the name would
  // not start with a letter, and `safe_prefix` is `[a-z0-9]*`, so the 6-character
  // overhead applies only to a DIGIT-leading prefix. For a letter-leading one the
  // overhead is 3 and the whole digest survives to 22.
  it("is silent at 22 sanitised characters when the prefix starts with a letter", () => {
    // 19 + len("dev") = 22 → 41 - 3 - 22 = 16.
    expect(
      digestWarnings({ resource_prefix: "abcdefghijklmnopqrs", env: "dev" }),
    ).toEqual([]);
  });

  it("warns at 23 when the prefix starts with a letter", () => {
    const warnings = digestWarnings({
      resource_prefix: "abcdefghijklmnopqrst",
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("15 of 16 characters survive");
    expect(warnings[0]).toContain("starts with a letter");
  });

  // The digit-leading branch, where the second `ds_` really is prepended. Reachable:
  // `safe_prefix` keeps digits, and S3 and IAM both accept a digit-leading name.
  it("is silent at 19 but warns at 20 when the prefix starts with a digit", () => {
    // 16 + len("dev") = 19 → 41 - 6 - 19 = 16.
    expect(
      digestWarnings({ resource_prefix: "9bcdefghijklmnop", env: "dev" }),
    ).toEqual([]);

    // 17 + len("dev") = 20 → 41 - 6 - 20 = 15.
    const warnings = digestWarnings({
      resource_prefix: "9bcdefghijklmnopq",
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain('"9bcdefghijklmnopqdev" is 20 characters');
    expect(warnings[0]).toContain(
      'starts with a digit, so build_catalog_name prepends a second "ds_"',
    );
    expect(warnings[0]).toContain(
      "at most 19 keep the whole 16-character digest",
    );
    expect(warnings[0]).toContain("15 of 16 characters survive");
    expect(warnings[0]).toContain("alias to one credential");
    expect(warnings[0]).toContain(
      'RESOURCE_PREFIX is "9bcdefghijklmnopq-dev-"',
    );
  });

  /**
   * Why there is no hard-failure case to test: the collision-prone range cannot be
   * reached. The longest prefixed name in this stack is a 35-character `iam.Role` and
   * IAM caps a role name at 64, which bounds `len(prefix) + len(env)` at 27, so the
   * digest keeps at least 8 characters even in the digit-leading branch. These cases
   * pin that ceiling from both sides: shorten that role name and the last one starts
   * passing, which is when this reasoning needs revisiting.
   */
  it("keeps 11 digest characters at the longest deployable letter-leading prefix", () => {
    // 24 + len("dev") = 27 sanitised, the maximum this stack's own names allow.
    const warnings = digestWarnings({
      resource_prefix: "a".repeat(24),
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("11 of 16 characters survive");
  });

  it("keeps 8 digest characters in the worst deployable case, digit-leading", () => {
    const warnings = digestWarnings({
      resource_prefix: `9${"a".repeat(23)}`,
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("8 of 16 characters survive");
  });

  it("fails on IAM's role-name limit, not on this check, one character longer", () => {
    // 28 sanitised would keep only 10 (letter-leading) or 7 (digit-leading) digest
    // characters — but the deployment cannot synthesise at all, and the error names the
    // role rather than the prefix budget. This is also why `mycompany-analytics` +
    // `production` (28) was never a deployment this check could have bricked.
    expect(() =>
      synth({ resource_prefix: "a".repeat(25), env: "dev" }),
    ).toThrow(/Invalid roleName/);
  });

  it("counts the sanitised length, not the raw prefix", () => {
    // `[^a-z0-9]` goes before the budget applies, exactly as `build_catalog_name`
    // does. RESOURCE_PREFIX here is `a-b-c-d-e-f-g-h-i-j-prod-`, 25 raw characters
    // but only 14 sanitised — so a check written against the raw string would warn
    // about a prefix that is entirely fine. (Case folding is not exercised: an
    // uppercase prefix never reaches this check, because S3 rejects the bucket name
    // first.)
    expect(
      digestWarnings({ resource_prefix: "a-b-c-d-e-f-g-h-i-j", env: "prod" }),
    ).toEqual([]);
  });
});

// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest`,
// the only mechanism that pulls AL2023 security updates in past the pinned snapshot.
describe("kg-build Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "documents",
      "kg-build",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

// The preprocessing image shares the AL2023 base and pip handling of the
// kg-build image above.
describe("preprocessing Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "documents",
      "preprocessing",
      "Dockerfile",
    ),
    "utf8",
  );

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

// The database enrichment image shares the AL2023 base and pip handling of the
// kg-build image above.
describe("database enrichment Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "database",
      "enrichment",
      "Dockerfile",
    ),
    "utf8",
  );

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});
